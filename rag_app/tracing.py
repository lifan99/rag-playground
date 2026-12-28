"""Bounded local diagnostics. Full traces require an explicit isolated test run.

This archive is independent of the knowledge database and is not an evaluator.
Retention is best effort at save/read time; exported copies are user-managed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import os
import stat
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from .safe_paths import absolute_path, identity, open_directory
from .documents.evidence import fingerprint, text_sha256 as text_digest


SCHEMA_VERSION = "rag-query-trace/1"
MAX_RECORD_BYTES = 256 * 1024
MAX_RECORDS = 100
RETENTION_DAYS = 7
MAX_DATABASE_PAGES = 4096  # 16 MiB at the archive's fixed 4096-byte page size.
SAVE_TIMEOUT_SECONDS = 0.5
logger = logging.getLogger(__name__)


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def referenced_documents(value: object) -> set[str]:
    """Collect explicit references without validating their surrounding structure.

    Malformed fields keep the existing permissive traversal rules. Archive
    operations must use validated_references before relying on this result.
    """
    result: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "document_id" and isinstance(item, str):
                result.add(item)
            elif key == "document_ids" and isinstance(item, list):
                result.update(ident for ident in item if isinstance(ident, str))
            else:
                result.update(referenced_documents(item))
    elif isinstance(value, list):
        for item in value:
            result.update(referenced_documents(item))
    return result


def validated_references(record: object) -> set[str]:
    """Validate the supported v1 structure before collecting its references."""
    # 第一层确认受支持的 v1 外层结构；未知结构不能安全地判定与删除文档无关。
    if not isinstance(record, dict):
        raise ValueError("Unsupported trace schema")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported trace schema")
    required = {
        "trace_id", "created_at", "endpoint", "query", "document_ids", "validation",
        "retrieval", "generation", "business_response", "error_code", "evaluation",
    }
    optional = {"schema_version", "completed_at", "http_status"}
    if not required.issubset(record):
        raise ValueError("Unknown trace structure")
    if set(record) - required - optional:
        raise ValueError("Unknown trace structure")
    if not isinstance(record["trace_id"], str):
        raise ValueError("Invalid trace identity")
    if record["endpoint"] not in ("/search", "/ask", "/compare"):
        raise ValueError("Invalid trace identity")
    if record["query"] is not None and not isinstance(record["query"], str):
        raise ValueError("Invalid trace query")
    retrieval = record["retrieval"]
    generation = record["generation"]
    if not isinstance(retrieval, dict):
        raise ValueError("Invalid trace stages")
    if not isinstance(generation, dict):
        raise ValueError("Invalid trace stages")
    if not isinstance(record["evaluation"], dict):
        raise ValueError("Invalid trace stages")

    # 第二层要求候选项和已有响应的引用字段存在，不能仅检查出现过的字段。
    if not isinstance(retrieval.get("candidates"), list):
        raise ValueError("Invalid trace candidates")
    for candidate in retrieval["candidates"]:
        if not isinstance(candidate, dict):
            raise ValueError("Invalid candidate reference")
        if not isinstance(candidate.get("document_id"), str):
            raise ValueError("Invalid candidate reference")
    responses = (
        retrieval.get("result"), generation.get("response"), record["business_response"],
    )
    for response in responses:
        if response is None:
            continue
        if not isinstance(response, dict):
            raise ValueError("Invalid trace response")
        if not isinstance(response.get("citations"), list):
            raise ValueError("Invalid trace response")
        for citation in response["citations"]:
            if not isinstance(citation, dict):
                raise ValueError("Invalid citation reference")
            if not isinstance(citation.get("document_id"), str):
                raise ValueError("Invalid citation reference")

    # 第三层递归检查任意位置的同名引用；document_ids 仍允许 None。
    def validate_reference_fields(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "document_id" and not isinstance(item, str):
                    raise ValueError("Invalid document reference")
                if key == "document_ids" and item is not None:
                    if not isinstance(item, list):
                        raise ValueError("Invalid document scope")
                    if any(not isinstance(ident, str) for ident in item):
                        raise ValueError("Invalid document scope")
                validate_reference_fields(item)
        elif isinstance(value, list):
            for item in value:
                validate_reference_fields(item)

    validate_reference_fields(record)
    # 先完成严格校验，再调用宽松收集器；保留两者各自的输入契约。
    return referenced_documents(record)


class QueryTrace:
    def __init__(self, endpoint: str):
        self.record = {
            "schema_version": SCHEMA_VERSION, "trace_id": str(uuid4()),
            "created_at": timestamp(), "endpoint": endpoint,
            "query": None, "document_ids": None,
            "validation": "not_completed",
            "retrieval": {"status": "not_started", "candidates": []},
            "generation": {"status": "not_requested" if endpoint == "/search" else "not_started",
                           "execution_kind": "not_called", "response": None},
            "business_response": None, "error_code": None,
            "evaluation": {"kind": "retrieval_only", "generated_answer": None,
                           "eligible_for_live_answer_evaluation": False,
                           "official_scores": None},
        }

    @property
    def ident(self) -> str:
        return self.record["trace_id"]

    def bind(self, question: str, ids: list[str] | None) -> None:
        self.record.update(query=question, document_ids=ids, validation="accepted")

    def fail(self, code: str) -> None:
        self.record["error_code"] = code
        if self.record["validation"] == "not_completed":
            self.record["validation"] = "rejected"
        for stage in ("retrieval", "generation"):
            if self.record[stage]["status"] == "running":
                self.record[stage]["status"] = "failed"

    def finish(self, http_status: int) -> dict:
        self.record.update(completed_at=timestamp(), http_status=http_status)
        if http_status >= 400 and not self.record["error_code"]:
            self.fail(f"HTTP_{http_status}")
        if http_status >= 400:
            self.record["business_response"] = None
        return self.record


def _fields(source, names):
    """Select app-controlled scalars only. Never include new nested fields by default."""
    return {key: source[key] for key in names if key in source
            and (source[key] is None or type(source[key]) in (str, int, float, bool))}


def _model_diagnostics(generation):
    from .retrieval.model_call import safe_response_diagnostic

    model = _fields(generation, ('status', 'execution_kind', 'attempted', 'error_code', 'validation_reason',
                                 'usage_status', 'cost_status', 'count_status', 'input_estimate', 'input_limit',
                                 'output_reserved', 'latency_ms', 'elapsed_ms', 'cost'))
    for key, fields in (
        ('usage', ('input_tokens', 'output_tokens')),
        ('known_usage', ('input_tokens', 'output_tokens')),
        ('usage_details', ('cache_read_input_tokens', 'cache_miss_input_tokens',
                           'cache_write_input_tokens', 'reasoning_output_tokens')),
        ('transport_diagnostic', ('phase', 'error_type', 'status_code', 'elapsed_ms')),
        ('agent', ('mode', 'model_rounds', 'tool_calls', 'stop_reason')),
        ('retry', ('performed', 'model_requests', 'stop_reason')),
    ):
        if isinstance(generation.get(key), dict):
            model[key] = _fields(generation[key], fields)
    if 'response_diagnostic' in generation:
        model['response_diagnostic'] = safe_response_diagnostic(generation['response_diagnostic'])
    return model


def _diagnostics(record, references):
    """Project v1 into the same readable envelope without any free text.

    Keep the union of source IDs even for discarded hits, later hops and
    comparison sides. Tombstone checks and purge still cover every source.
    This projection must also be safe to apply to already projected rows.
    """
    result = _fields(record, ('schema_version', 'trace_id', 'created_at', 'completed_at', 'endpoint',
                              'validation', 'http_status', 'error_code'))
    retrieval, generation = record['retrieval'], record['generation']
    read = _fields(retrieval, ('status', 'requested_mode', 'ready_document_count', 'error_code',
                               'index_id', 'lexical_mode', 'evidence_tokens'))
    read['document_ids'] = sorted(references)
    read['candidates'] = [_fields(item, ('document_id', 'candidate_rank', 'decision', 'citation_id',
                                         'single_term_fallback')) for item in retrieval['candidates']]
    if isinstance(retrieval.get('config'), dict):
        read['config'] = _fields(retrieval['config'], ('mode', 'retrieval_contract_version'))
    if isinstance(retrieval.get('branch_candidates'), dict):
        read['branch_candidates'] = {
            name: [_fields(item, ('chunk_id', 'rank')) for item in rows if isinstance(item, dict)]
            for name, rows in retrieval['branch_candidates'].items()
            if name in ('lexical', 'dense') and isinstance(rows, list)}
    model = _model_diagnostics(generation)
    if isinstance(generation.get('rounds'), list):
        model['rounds'] = [_model_diagnostics(item) for item in generation['rounds'] if isinstance(item, dict)]
    model['response'] = None
    result.update(query=None, document_ids=record['document_ids'], retrieval=read, generation=model,
                  business_response=None, evaluation={'kind': 'diagnostics_only', 'generated_answer': None,
                  'eligible_for_live_answer_evaluation': False, 'official_scores': None})
    return result


class TraceArchive:
    """One bounded archive per app, with a nonblocking single-writer gate.

    SQLite busy waits are capped at 100 ms. The caller separately caps waiting
    for a worker at 500 ms. A stuck filesystem worker holds the gate, so later
    requests cannot accumulate more stuck archive writers.
    """
    def __init__(self, root: Path, *, blocked_documents=None, detailed=False):
        self.root = absolute_path(root)
        self.path = self.root / "query-traces.sqlite3"
        self._writer = threading.Lock()
        self.blocked_documents = blocked_documents or (lambda ids: False)
        self.detailed = detailed
        self._root_identity = None

    def _storage_boundary(self, *, create=False):
        """Check directory identity/type and report whether the database exists.

        False means the database is absent, or the directory has never been
        observed and is absent. A missing previously observed directory,
        replacement, unsafe type, or other access failure raises instead.
        """
        try:
            fd = open_directory(self.root, create=create)
        except FileNotFoundError:
            if self._root_identity is not None:
                raise OSError("Trace directory disappeared") from None
            return False
        try:
            current = identity(fd)
            if self._root_identity is not None and self._root_identity != current:
                raise OSError("Trace directory was replaced")
            self._root_identity = current
        finally:
            os.close(fd)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Unexpected trace database type")
        return True

    def _cutoff(self) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat(timespec="microseconds")

    @contextmanager
    def _connection(self, *, readonly=False):
        # 连接前仍复查路径；这些检查不保证路径检查与 SQLite 打开之间的原子性。
        self._storage_boundary(create=not readonly)
        conn = sqlite3.connect(self.path.as_uri() + "?mode=ro" if readonly else self.path,
                               uri=readonly, timeout=0.1)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                yield conn
        finally:
            conn.close()

    def save(self, record: dict) -> None:
        references = validated_references(record)
        if not self.detailed:
            record = _diagnostics(record, references)
        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode()) > MAX_RECORD_BYTES:
            raise ValueError("Trace exceeds local development record limit")
        if not self._writer.acquire(blocking=False):
            raise TimeoutError("Archive writer busy")
        try:
            if self.blocked_documents(references):
                raise ValueError("Trace references a deleted document")
            self._storage_boundary(create=True)
            if self.path.is_symlink():
                raise OSError("Trace archive symlink not allowed")
            with self._connection() as conn:
                conn.execute("PRAGMA page_size=4096")
                conn.execute(f"PRAGMA max_page_count={MAX_DATABASE_PAGES}")
                conn.execute("CREATE TABLE IF NOT EXISTS query_traces (trace_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, record TEXT NOT NULL)")
                conn.execute("DELETE FROM query_traces WHERE created_at < ?", (self._cutoff(),))
                # Make space before inserting, even when the DB is at its cap.
                conn.execute("DELETE FROM query_traces WHERE trace_id IN (SELECT trace_id FROM query_traces ORDER BY created_at DESC, trace_id DESC LIMIT -1 OFFSET ?)", (MAX_RECORDS - 1,))
                conn.execute("INSERT INTO query_traces VALUES(?,?,?)", (record["trace_id"], record["created_at"], encoded))
            self.path.chmod(0o600)
        finally:
            self._writer.release()

    def read(self, ident: str) -> str | None:
        if not self._storage_boundary():
            return None
        if self.path.is_symlink():
            raise OSError("Trace archive symlink not allowed")
        # A fixed developer-controlled path, never one supplied by the request.
        with self._connection(readonly=True) as conn:
            row = conn.execute("SELECT record FROM query_traces WHERE trace_id=? AND created_at>=?", (ident, self._cutoff())).fetchone()
        if row:
            record = json.loads(row[0])
            references = validated_references(record)
            if not self.blocked_documents(references):
                if self.detailed:
                    return row[0]
                # Older installations may have stored full v1 rows. Filter
                # detail and export without modifying the user's old data.
                return json.dumps(_diagnostics(record, references), ensure_ascii=False, allow_nan=False)
        return None

    def purge_document(self, ident: str) -> int:
        if not self._writer.acquire(timeout=0.2):
            raise TimeoutError("Archive writer busy")
        try:
            if not self._storage_boundary():
                return 0
            if self.path.is_symlink():
                raise OSError("Trace archive symlink not allowed")
            with self._connection() as conn:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='query_traces'").fetchone():
                    return 0
                rows = conn.execute("SELECT trace_id,record FROM query_traces").fetchall()
                targets = []
                # 全部记录先解析、校验、筛选；任一失败都不能先删除已匹配的记录。
                for trace_id, encoded_record in rows:
                    record = json.loads(encoded_record)
                    references = validated_references(record)
                    if ident in references:
                        targets.append(trace_id)
                conn.executemany("DELETE FROM query_traces WHERE trace_id=?", [(value,) for value in targets])
            return len(targets)
        finally:
            self._writer.release()

    def delete(self, ident: str) -> bool:
        if not self._storage_boundary():
            return False
        if self.path.is_symlink():
            raise OSError("Trace archive symlink not allowed")
        with self._connection() as conn:
            return bool(conn.execute("DELETE FROM query_traces WHERE trace_id=?", (ident,)).rowcount)


def log_trace_failure(ident: str, exc: Exception) -> None:
    # Never log the exception message: it may contain query text or a path.
    logger.warning("operation=trace_archive trace_id=%s exception_type=%s", ident, type(exc).__name__)
