"""Opt-in, synthetic-only Redis ranking-cache experiment; never wired into the app.

Offline contract tests inject a fake cache. They are NOT real Redis evidence.
The real runner needs an already installed redis-py and an explicitly selected
dedicated local UNIX socket. It never installs software or starts a service.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import tempfile
import time
from uuid import uuid4

from rag_app.config import MAX_CITATIONS, retrieval_spec
from rag_app.documents.evidence import candidate_record, canonical_json, decode_profile, fingerprint
from rag_app.documents.records import Store, document_id
from rag_app.errors import ServiceError
from rag_app.lifecycle import DocumentBusy
from rag_app.retrieval.index import metadata, rebuild
from rag_app.retrieval.search import result as evidence_result, search as search_index


SCHEMA = "rag-redis-ranking-cache/1"
MAX_VALUE_BYTES = 16_384
MAX_QUERY_BYTES = 4_096
MAX_DOCUMENTS = 32
MAX_TOUCHED_KEYS = 128


class CacheUnavailable(Exception):
    """Only the optional cache failed; authoritative retrieval remains required."""


class CacheRejected(Exception):
    """A cache value is malformed, stale, or inconsistent with current evidence."""


class RedisCache:
    """Small adapter over redis-py; no connection is created by this class."""

    def __init__(self, client, errors, response_errors=()):
        self.client = client
        self.errors = errors
        self.response_errors = response_errors

    def get(self, key):
        try:
            # GETRANGE's end is inclusive: at most limit+1 bytes reach Python,
            # allowing oversized values to be rejected without fetching all of it.
            value = self.client.getrange(key, 0, MAX_VALUE_BYTES)
            return value if value else None
        except self.errors as error:
            raise CacheUnavailable("Redis read unavailable") from error
        except self.response_errors as error:
            raise CacheRejected("Redis value cannot be read as a string") from error

    def set(self, key, value, ttl):
        if type(ttl) is not int or not 1 <= ttl <= 60:
            raise ValueError("ttl must be an integer from 1 to 60 seconds")
        if not isinstance(value, bytes) or not 0 < len(value) <= MAX_VALUE_BYTES:
            raise ValueError("cache value is outside the experiment byte limit")
        try:
            if self.client.set(key, value, ex=ttl) is not True:
                raise CacheUnavailable("Redis write was not acknowledged")
        except self.errors as error:
            raise CacheUnavailable("Redis write unavailable") from error
        except self.response_errors as error:
            raise CacheUnavailable("Redis write rejected") from error

    def delete(self, key):
        try:
            self.client.delete(key)
        except self.errors as error:
            raise CacheUnavailable("Redis deletion unavailable") from error
        except self.response_errors as error:
            raise CacheUnavailable("Redis deletion rejected") from error


def _scope(document_ids):
    if document_ids is None:
        return None
    if not isinstance(document_ids, (list, tuple)) or len(document_ids) > MAX_DOCUMENTS:
        raise ValueError("scope must contain at most 32 document IDs")
    return sorted({document_id(ident) for ident in document_ids})


def _reference(observation):
    identity = observation["identity"]
    return {
        "chunk_id": observation["chunk_id"],
        "document_id": observation["document_id"],
        "page_number": observation["page_number"],
        "start_offset": observation["start_offset"],
        "end_offset": observation["end_offset"],
        "revision_id": identity["revision_id"],
        "span_id": identity["span_id"],
        "chunk_uid": identity["chunk_uid"],
        "page_sha256": observation["page_sha256"],
        "chunk_sha256": observation["chunk_sha256"],
    }


class CacheAsideRetrieval:
    """Cache selected references, then rebuild citations from current SQLite rows.

    A hit avoids lexical ranking, not source validation. The lifecycle gate is
    process-local: this experiment assumes one supported Store writer process.
    SQLite/identity errors are never interpreted as optional-cache outages.
    """

    def __init__(self, store, cache, namespace=None, ttl=30):
        self.store, self.cache = store, cache
        self.namespace = "rag-cache-experiment:" + uuid4().hex if namespace is None else namespace
        if not isinstance(self.namespace, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,120}", self.namespace):
            raise ValueError("invalid experiment namespace")
        if type(ttl) is not int or not 1 <= ttl <= 60:
            raise ValueError("ttl must be an integer from 1 to 60 seconds")
        self.ttl = ttl
        self.retrieval_calls = 0
        self.touched_keys = set()

    def _validate_scope(self, scope):
        for ident in scope or []:
            if not self.store.get(ident, include_text=False)["queryable"]:
                raise ServiceError(409, "DOCUMENT_NOT_QUERYABLE", "指定文档尚未建立可用索引。")

    def _state(self, connection, scope):
        info = metadata(connection)
        where, args = "", []
        if scope is not None:
            if not scope:
                where = " AND 0"
            else:
                where = " AND d.document_id IN (" + ",".join("?" for _ in scope) + ")"
                args = scope
        rows = connection.execute("""SELECT d.document_id,e.revision_id,
            d.original_filename,d.metadata_json,d.source_url,d.document_version
            FROM documents d LEFT JOIN document_evidence e USING(document_id)
            WHERE d.status='parsed' AND d.index_status='ready'
            AND NOT EXISTS(SELECT 1 FROM document_deletions x WHERE x.document_id=d.document_id)
            """ + where + " ORDER BY d.document_id LIMIT ?", [*args, MAX_DOCUMENTS + 1]).fetchall()
        if len(rows) > MAX_DOCUMENTS:
            raise ValueError("experiment supports at most 32 synthetic documents")
        documents = [[row["document_id"], row["revision_id"], fingerprint(dict(row))] for row in rows]
        config = retrieval_spec(self.store.chunking, mode="lexical", selection=self.store.selection,
                                lexical=info["lexical"], active_chunking=info["chunking"])
        return {"index_id": info["index_id"], "scope": scope,
                "documents": documents, "config": config}

    def _snapshot(self, scope):
        with self.store.connection() as connection:
            connection.execute("BEGIN")
            return self._state(connection, scope)

    def _track(self, key):
        if key not in self.touched_keys and len(self.touched_keys) >= MAX_TOUCHED_KEYS:
            raise ValueError("experiment key budget exhausted")
        self.touched_keys.add(key)

    def _discard(self, key):
        try:
            self.cache.delete(key)
        except (CacheUnavailable, CacheRejected):
            pass  # Version validation provides correctness; TTL bounds leftovers.

    def _decode(self, raw, state_fingerprint, request_key):
        if isinstance(raw, str):
            try:
                raw = raw.encode("utf-8")
            except UnicodeError as error:
                raise CacheRejected("invalid cache encoding") from error
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_VALUE_BYTES:
            raise CacheRejected("invalid cache byte length")
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise CacheRejected("invalid cache JSON") from error
        if not isinstance(value, dict) or set(value) != {"schema", "state_fingerprint", "request_key", "outcome", "references"}:
            raise CacheRejected("invalid cache envelope")
        if (value["schema"] != SCHEMA or value["state_fingerprint"] != state_fingerprint
                or value["request_key"] != request_key):
            raise CacheRejected("stale cache envelope")
        refs, outcome = value["references"], value["outcome"]
        if not isinstance(refs, list) or len(refs) > MAX_CITATIONS:
            raise CacheRejected("invalid reference count")
        if outcome not in ("evidence_found", "insufficient_evidence", "needs_clarification"):
            raise CacheRejected("invalid cached outcome")
        if bool(refs) != (outcome == "evidence_found"):
            raise CacheRejected("outcome and references disagree")
        fields = {"chunk_id", "document_id", "page_number", "start_offset", "end_offset",
                  "revision_id", "span_id", "chunk_uid", "page_sha256", "chunk_sha256"}
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) != fields:
                raise CacheRejected("invalid reference shape")
            for field in ("chunk_id", "page_number", "start_offset", "end_offset"):
                if (type(ref[field]) is not int
                        or not (0 if field == "start_offset" else 1) <= ref[field] <= 2**63 - 1):
                    raise CacheRejected("invalid reference coordinate")
            if ref["start_offset"] >= ref["end_offset"]:
                raise CacheRejected("invalid reference interval")
            if any(not isinstance(ref[field], str) or not 1 <= len(ref[field]) <= 128
                   for field in fields - {"chunk_id", "page_number", "start_offset", "end_offset"}):
                raise CacheRejected("invalid reference identity")
        if len({(ref["document_id"], ref["chunk_id"]) for ref in refs}) != len(refs):
            raise CacheRejected("duplicate references")
        return value

    def _rehydrate(self, value, scope, expected):
        rows = []
        with self.store.connection() as connection:
            connection.execute("BEGIN")
            current = self._state(connection, scope)
            if fingerprint(current) != expected:
                raise CacheRejected("index or scope changed during cache lookup")
            allowed = {doc[0] for doc in current["documents"]}
            for ref in value["references"]:
                if ref["document_id"] not in allowed:
                    raise CacheRejected("cached reference is outside current scope")
                row = connection.execute("""SELECT ch.*,d.original_filename,d.metadata_json,
                    d.source_url,d.document_version,p.text AS page_text,
                    e.document_id AS evidence_document_id,e.identity_version,e.source_sha256,
                    e.parser_spec_json,e.page_manifest_json,e.revision_id,
                    e.chunking_spec_json AS evidence_chunking_spec_json
                    FROM chunks ch JOIN documents d USING(document_id)
                    JOIN pages p ON p.document_id=ch.document_id AND p.page_number=ch.page_number
                    LEFT JOIN document_evidence e ON e.document_id=ch.document_id
                    WHERE ch.chunk_id=? AND ch.document_id=? AND d.status='parsed' AND d.index_status='ready'
                    AND NOT EXISTS(SELECT 1 FROM document_deletions x WHERE x.document_id=d.document_id)""",
                    (ref["chunk_id"], ref["document_id"])).fetchone()
                if row is None:
                    raise CacheRejected("cached source no longer exists")
                candidate = dict(row)
                profile_input = dict(candidate, chunking_spec_json=candidate["evidence_chunking_spec_json"])
                profile = decode_profile(profile_input)
                candidate["rank"] = None
                observation = candidate_record(candidate, 1, profile)
                if observation["identity"]["identity_status"] != "recorded" or _reference(observation) != ref:
                    raise CacheRejected("cached source identity changed")
                rows.append(candidate)
        return evidence_result(rows, clarification=value["outcome"] == "needs_clarification")

    def _assert_current(self, scope, state_fingerprint, result):
        ids = {citation["document_id"] for citation in result["citations"]}
        if self.store.has_deleted_documents(ids):
            raise ServiceError(409, "SOURCE_REVOKED", "来源已删除，请重新查询。")
        if fingerprint(self._snapshot(scope)) != state_fingerprint:
            raise ServiceError(409, "SOURCE_CHANGED", "来源或索引已变化，请重新查询。")

    def search(self, question, document_ids=None):
        if not isinstance(question, str) or len(question.encode("utf-8")) > MAX_QUERY_BYTES:
            raise ValueError("question must be a string of at most 4096 UTF-8 bytes")
        scope = _scope(document_ids)
        try:
            with self.store.gate.operation():
                return self._search(question, scope)
        except DocumentBusy:
            raise ServiceError(409, "DOCUMENT_BUSY", "文档删除或索引正在进行，请稍后重试。") from None

    def _search(self, question, scope):
        self._validate_scope(scope)
        state = self._snapshot(scope)
        state_fingerprint = fingerprint(state)
        key = self.namespace + ":" + fingerprint([SCHEMA, question, state])
        self._track(key)  # Includes ambiguous writes that may succeed before timeout.
        observation = "miss"
        try:
            raw = self.cache.get(key)
        except CacheUnavailable:
            raw, observation = None, "bypass"
        except CacheRejected:
            raw, observation = None, "rejected"
            self._discard(key)
        if raw is not None:
            try:
                value = self._decode(raw, state_fingerprint, key)
                result = self._rehydrate(value, scope, state_fingerprint)
            except CacheRejected:
                observation = "rejected"
                self._discard(key)
            else:
                self._assert_current(scope, state_fingerprint, result)
                return {"cache": "hit", "result": result, "key": key}

        # A rejected entry may coincide with a committed source/index change.
        self._validate_scope(scope)
        state = self._snapshot(scope)
        state_fingerprint = fingerprint(state)
        key = self.namespace + ":" + fingerprint([SCHEMA, question, state])
        self._track(key)
        trace = {}
        self.retrieval_calls += 1
        result = search_index(self.store, question, scope, mode="lexical", trace=trace)
        self._assert_current(scope, state_fingerprint, result)
        selected = sorted((item for item in trace.get("candidates", []) if item.get("decision") == "selected"),
                          key=lambda item: item["citation_id"])
        refs = [_reference(item) for item in selected]
        # Legacy evidence still retrieves normally, but this experiment caches
        # only sources carrying the current recorded revision/span contract.
        recorded = all(item["identity"]["identity_status"] == "recorded" for item in selected)
        value = {"schema": SCHEMA, "state_fingerprint": state_fingerprint, "request_key": key,
                 "outcome": result["outcome"], "references": refs}
        payload = canonical_json(value).encode("utf-8")
        if observation != "bypass" and recorded and len(payload) <= MAX_VALUE_BYTES:
            checked = self._decode(payload, state_fingerprint, key)
            if self._rehydrate(checked, scope, state_fingerprint) != result:
                raise ServiceError(409, "SOURCE_CHANGED", "来源或索引已变化，请重新查询。")
            try:
                self.cache.set(key, payload, self.ttl)
            except (CacheUnavailable, CacheRejected):
                observation = "bypass"
        elif observation != "bypass":
            observation = "bypass"
        self._assert_current(scope, state_fingerprint, result)
        return {"cache": observation, "result": result, "key": key}

    def cleanup(self):
        failed = []
        for key in sorted(self.touched_keys):
            try:
                self.cache.delete(key)
            except (CacheUnavailable, CacheRejected):
                failed.append(key)
        return failed


def _redis_client(unix_socket, *, must_exist=True):
    """Lazy optional dependency, direct UNIX connection, no URL/TCP fallback."""
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("UNIX sockets are unavailable in this Python environment")
    path = Path(unix_socket)
    if not path.is_absolute():
        raise ValueError("--unix-socket must name an absolute local socket path")
    if must_exist and (path.is_symlink() or not stat.S_ISSOCK(path.stat().st_mode)):
        raise ValueError("--unix-socket must name an existing dedicated UNIX socket")
    try:
        # Some optional HTTP dependencies probe IPv6 with a bind during import.
        # The probe needs only AF_UNIX; suppress that probe without relaxing the
        # runtime network guard, following the existing evaluation convention.
        from unittest.mock import patch
        with patch("socket.has_ipv6", False):
            import redis
            from redis.backoff import NoBackoff
            from redis.retry import Retry
    except ImportError as error:
        raise RuntimeError("redis-py is not installed; real Redis experiment was not run") from error
    client = redis.Redis(unix_socket_path=str(path), decode_responses=False,
                         socket_connect_timeout=0.5, socket_timeout=0.5,
                         retry=Retry(NoBackoff(), 0), retry_on_timeout=False)
    adapter = RedisCache(client, (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError),
                         (redis.exceptions.ResponseError,))
    return client, adapter, redis.__version__


def _production_data_roots(protected_data_roots=()):
    # These defaults follow the imported modules, not an undiscoverable original
    # checkout or a custom Store directory. Staged/custom runs must add those
    # directories explicitly. Additional roots cannot replace either default.
    store_module = sys.modules[Store.__module__]
    roots = {Path(store_module.__file__).resolve().parents[2] / "data",
             Path(__file__).resolve().parents[1] / "data"}
    if isinstance(protected_data_roots, (str, bytes, os.PathLike)):
        raise ValueError("additional protected data roots must be a collection of absolute paths")
    try:
        extra_roots = tuple(protected_data_roots)
    except TypeError as error:
        raise ValueError("additional protected data roots must be a collection of absolute paths") from error
    for extra in extra_roots:
        path = Path(extra)
        if not path.is_absolute():
            raise ValueError("additional protected data roots must be absolute paths")
        roots.add(path)
    return frozenset(path.resolve() for path in roots)


def install_probe_guard(selected_socket, synthetic_root, protected_data_roots=()):
    """Permanent process-local boundary; use a fresh process for each real run.

    This is a CPython audit guard, not an OS sandbox. It permits only the chosen
    AF_UNIX connection and the controlled nonexistent outage endpoint. It never
    changes system security, server settings, or firewall rules. Explicit data
    roots add to the imported modules' default data roots; they cannot replace
    them. The resolved roots are frozen before the audit hook is installed.
    """
    selected = Path(selected_socket)
    root = Path(synthetic_root)
    if not selected.is_absolute() or not root.is_absolute():
        raise ValueError("probe socket and synthetic root must be absolute paths")
    root = root.resolve()
    production_roots = _production_data_roots(protected_data_roots)
    if any(root.is_relative_to(path) or path.is_relative_to(root) for path in production_roots):
        raise RuntimeError("Synthetic probe root cannot overlap production data")
    allowed_sockets = {selected.resolve(), root / "absent-redis.sock"}
    attempts = []

    def deny(event, reason):
        attempts.append(event)
        raise RuntimeError(reason)

    def guard(event, args):
        if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"):
            deny(event, "DNS/network resolution disabled during Redis experiment")
        if event in ("socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"):
            if event != "socket.connect" or args[0].family != socket.AF_UNIX:
                deny(event, "Only the selected UNIX socket connection is allowed")
            address = args[1]
            if not isinstance(address, (str, bytes, os.PathLike)):
                deny(event, "Unknown UNIX socket target")
            address = os.fsdecode(address)
            if not address or "\x00" in address:
                deny(event, "Abstract or empty UNIX socket targets are disabled")
            target = Path(address)
            if not target.is_absolute() or target.resolve() not in allowed_sockets:
                deny(event, "UNIX socket target is outside this experiment")
        if event in ("open", "os.listdir", "os.scandir") and isinstance(args[0], (str, bytes, os.PathLike)):
            target = Path(os.fsdecode(args[0])).resolve()
            if any(target.is_relative_to(path) for path in production_roots):
                deny(event, "Production data access disabled during Redis experiment")

    sys.addaudithook(guard)
    # This existing helper validates URI flags, decoding and query options, and
    # guards the C-level sqlite3.connect audit event as well as the Python API.
    # In-memory SQLite is permitted; file databases must stay in this root.
    from tests.sqlite_isolation import install_sqlite_guard
    install_sqlite_guard(root)
    return attempts


def _run_in_directory(unix_socket, ttl, directory, blocked_attempts):
    """The caller has installed the permanent runtime guard before this import."""
    client, cache, redis_py_version = _redis_client(unix_socket)
    retriever = None
    rows, cleanup_failed, cleanup_remaining = [], [], []

    def require(condition, label):
        if not condition:
            raise RuntimeError("real Redis verification failed: " + label)

    try:
        try:
            # A real-run preflight must fail, never silently substitute a mock.
            require(client.ping() is True, "PING acknowledgement")
        except cache.errors + cache.response_errors as error:
            raise CacheUnavailable("selected local Redis socket is unavailable; real experiment was not run") from error
        from tests.fixtures import pdf_bytes
        store = Store(Path(directory))
        store.initialize()
        one = store.ingest(pdf_bytes(["ZX768 training limit is 2000 units."]), "synthetic-v1.pdf")["document_id"]
        rebuild(store)
        retriever = CacheAsideRetrieval(store, cache, ttl=ttl)

        def record(label, scope=None):
            item = retriever.search("ZX768", scope)
            rows.append({"step": label, "cache": item["cache"], "retrieval_calls": retriever.retrieval_calls,
                         "ttl": client.ttl(item["key"]), "citations": item["result"]["citations"]})
            return item

        first = record("cold")
        require(first["cache"] == "miss" and rows[-1]["ttl"] > 0
                and bool(first["result"]["citations"]), "cold fill with evidence and positive TTL")
        require(record("warm")["cache"] == "hit" and retriever.retrieval_calls == 1,
                "warm lookup skips retrieval")
        time.sleep(ttl + 0.05)
        require(record("expired")["cache"] == "miss", "TTL expiry")
        two = store.ingest(pdf_bytes(["ZX768 training limit is 2500 units."]), "synthetic-v2.pdf")["document_id"]
        store.delete(one, lambda ident: None)
        rebuild(store)
        updated = record("replacement_new_index")
        require(updated["cache"] == "miss" and updated["key"] != first["key"], "new index cache key")
        require(bool(updated["result"]["citations"])
                and all(c["document_id"] == two and "2500" in c["quote"]
                        for c in updated["result"]["citations"]), "replacement evidence")
        require(record("replacement_warm")["cache"] == "hit", "replacement warm lookup")

        # A fresh absent pathname proves an unavailable-endpoint fallback;
        # it does not stop the user's Redis or claim to test server shutdown.
        missing = str(Path(directory) / "absent-redis.sock")
        outage_client, outage_cache, _ = _redis_client(missing, must_exist=False)
        try:
            outage = CacheAsideRetrieval(store, outage_cache, ttl=ttl)
            bypass = outage.search("ZX768")
            require(bypass["cache"] == "bypass" and outage.retrieval_calls == 1
                    and bypass["result"] == updated["result"], "unavailable socket fresh evidence")
            rows.append({"step": "absent_socket", "cache": bypass["cache"],
                         "retrieval_calls": outage.retrieval_calls, "citations": bypass["result"]["citations"]})
        finally:
            outage_client.close()
        store.delete(two, lambda ident: None)
        require(record("deleted")["result"]["citations"] == [], "deleted evidence excluded")
    finally:
        if retriever is not None:
            cleanup_failed = retriever.cleanup()
            try:
                cleanup_remaining = [key for key in sorted(retriever.touched_keys) if client.exists(key)]
            except Exception:
                cleanup_remaining = ["verification_unavailable"]
        client.close()
    if cleanup_failed or cleanup_remaining:
        raise RuntimeError("exact-key cleanup could not be verified; short TTL bounds remaining probe keys")
    require(not blocked_attempts, "runtime guard blocked an unexpected operation")
    return {"mode": "real_redis", "redis_py_version": redis_py_version,
            "cache_kind": "selected_evidence_references", "rows": rows,
            "cleanup": "all_exact_touched_keys_absent", "touched_key_count": len(retriever.touched_keys),
            "runtime_boundary": "selected_AF_UNIX_only; derived_and_explicit_data_roots_denied; synthetic_SQLite_only",
            "guard_blocked_operations": blocked_attempts,
            "limits": "synthetic lexical retrieval; one Store writer process; no model calls"}


def run_real(unix_socket, ttl=2, protected_data_roots=()):
    """Standalone real probe; installs permanent guards before optional imports."""
    if type(ttl) is not int or not 1 <= ttl <= 5:
        raise ValueError("real probe TTL must be from 1 to 5 seconds")
    production_roots = _production_data_roots(protected_data_roots)
    temporary_parent = Path(tempfile.gettempdir()).resolve()
    if any(temporary_parent.is_relative_to(path) for path in production_roots):
        raise RuntimeError("Temporary directory cannot be inside production data")
    with tempfile.TemporaryDirectory(prefix="rag-redis-experiment-", dir=temporary_parent) as directory:
        blocked_attempts = install_probe_guard(unix_socket, Path(directory), protected_data_roots=production_roots)
        report = _run_in_directory(unix_socket, ttl, directory, blocked_attempts)
        report["protected_data_root_count"] = len(production_roots)
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="write short-lived synthetic probe keys")
    parser.add_argument("--unix-socket", help="existing dedicated local Redis UNIX socket")
    parser.add_argument("--ttl", type=int, default=2)
    parser.add_argument("--protect-data-root", action="append", type=Path, default=[],
                        help="add an absolute actual/custom data directory to the protected roots; repeat as needed")
    args = parser.parse_args(argv)
    if not args.run or not args.unix_socket:
        parser.error("real Redis requires --run --unix-socket /absolute/dedicated/socket; no connection made")
    try:
        report = run_real(args.unix_socket, args.ttl, protected_data_roots=args.protect_data_root)
    except (RuntimeError, ValueError, CacheUnavailable) as error:
        parser.exit(2, "Real Redis experiment failed; no successful result produced: " + str(error) + "\n")
    except OSError as error:
        parser.exit(2, "Real Redis experiment failed; local socket/filesystem unavailable ("
                    + type(error).__name__ + "); no successful result produced\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
