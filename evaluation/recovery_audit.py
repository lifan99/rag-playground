"""Experimental inventory of explicitly isolated, standalone recovery snapshots.

Sources are descriptor-read only. SQLite sees private copies, never source
paths. No initialization, recovery, deletion, model, server, or network work.
An exit code of zero is not permission or evidence to restore these artifacts.
"""
import argparse
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from uuid import NAMESPACE_URL, uuid5

from rag_app.safe_paths import ORIGINAL_MEDIA_TYPES, open_directory, original_suffix
from rag_app.tracing import validated_references


DEFAULT_LIMITS = {
    "db_bytes": 256 * 1024 * 1024, "rows": 100_000, "entries": 10_000,
    "original_bytes": 1024 * 1024 * 1024, "json_bytes": 256 * 1024,
    "json_depth": 64, "json_nodes": 100_000, "sql_steps": 5_000_000,
}
LIMITATIONS = {
    "quiescence": "declared_not_certified",
    "standalone_image_provenance": "declared_unverified",
    "latest_deletion_facts": "unverified", "cross_resource_epoch": "unavailable",
    "snapshot_provenance": "unverified", "restore_safety": "not_assessed",
    "coverage": "inventory_not_full_retrieval_or_vector_validation",
}
SCHEMAS = {
    "knowledge": {
        "documents": {"document_id", "original_filename", "status", "byte_size", "index_status"},
        "pages": {"document_id"}, "chunks": {"document_id"},
        "document_evidence": {"document_id", "source_sha256"},
        "document_deletions": {"document_id", "state"},
        "index_metadata": {"singleton", "index_id"},
    },
    "jobs": {"jobs": {"job_id", "state", "origin", "attempts", "max_attempts",
                       "payload_json", "result_json"}},
    "traces": {"query_traces": {"trace_id", "record"}},
}
PRIMARY_KEYS = {"documents": {"document_id": 1}, "pages": {"document_id": 1, "page_number": 2},
                "chunks": {"chunk_id": 1}, "document_evidence": {"document_id": 1},
                "document_deletions": {"document_id": 1}, "index_metadata": {"singleton": 1},
                "jobs": {"job_id": 1}, "query_traces": {"trace_id": 1}}
INTEGER_COLUMNS = {"byte_size", "singleton", "attempts", "max_attempts"}
FOREIGN_KEYS = {
    "pages": [(0, 0, "documents", "document_id", "document_id", "NO ACTION", "NO ACTION", "NONE")],
    "chunks": [(0, 0, "documents", "document_id", "document_id", "NO ACTION", "NO ACTION", "NONE")],
    "document_evidence": [(0, 0, "documents", "document_id", "document_id", "NO ACTION", "CASCADE", "NONE")],
}
NULLABLE_CORE = {
    "documents": {"document_id"}, "document_deletions": {"document_id"},
    "index_metadata": {"singleton", "index_id"}, "jobs": {"job_id", "result_json"},
    "query_traces": {"trace_id"},
}
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_HEX = re.compile(r"[0-9a-f]{32}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_REVISION = re.compile(r"rev1:[0-9a-f]{64}\Z")
_INTENT_COLUMNS = (
    ("request_id", "TEXT", 0, 1), ("document_id", "TEXT", 1, 0),
    ("job_id", "TEXT", 1, 0), ("policy_version", "INTEGER", 1, 0),
    ("request_fingerprint", "TEXT", 0, 0), ("source_revision_id", "TEXT", 0, 0),
    ("state", "TEXT", 1, 0), ("error_code", "TEXT", 0, 0),
    ("created_at", "TEXT", 1, 0), ("updated_at", "TEXT", 1, 0),
)
_INTENT_STATES = {"receiving", "parse_failed", "upload_interrupted", "pending", "publishing",
                  "published", "dispatch_uncertain", "needs_review", "deleted"}
_PARSED_INTENT_STATES = {"pending", "publishing", "published", "dispatch_uncertain"}
_STORED_INTENT_STATES = _PARSED_INTENT_STATES | {"needs_review"}


class AuditFault(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _reference(value):
    """Generated IDs are useful; arbitrary names/values are never disclosed."""
    if isinstance(value, str) and (_UUID.fullmatch(value) or _HEX.fullmatch(value)):
        return value
    if isinstance(value, str):
        try:
            raw = os.fsencode(value)
        except UnicodeError:
            raw = value.encode("utf-8", "surrogatepass")
    elif isinstance(value, bytes):
        raw = value
    else:
        raw = type(value).__name__.encode("ascii")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _signature(info):
    # atime is deliberately excluded: ordinary reads can update it.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _absolute(value):
    path = Path(value)
    if not path.is_absolute():
        raise AuditFault("ABSOLUTE_LOCAL_PATH_REQUIRED")
    return Path(os.path.abspath(path))


class _Source:
    """Pinned source directory; only regular single-link files can be read."""
    def __init__(self, path, limit, *, parent=None, name=None):
        self.path, self.limit, self.seen = path, limit, {}
        self.fd = (open_directory(path, create=False) if parent is None else
                   os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                           dir_fd=parent.fd))
        try:
            self.initial = _signature(os.fstat(self.fd))
            self.names = self._names()
        except BaseException:
            os.close(self.fd)
            raise

    def _names(self):
        names = []
        with os.scandir(self.fd) as entries:
            for entry in entries:
                if len(names) >= self.limit:
                    raise AuditFault("DIRECTORY_LIMIT_EXCEEDED")
                names.append(entry.name)
        return tuple(sorted(names))

    def close(self):
        os.close(self.fd)

    def open_file(self, name):
        if name in (".", "..") or os.path.basename(name) != name:
            raise AuditFault("SOURCE_ENTRY_UNSUPPORTED")
        info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        self.seen[name] = _signature(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise AuditFault("SOURCE_ENTRY_UNSUPPORTED")
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=self.fd)
        if _signature(os.fstat(descriptor)) != self.seen[name]:
            os.close(descriptor)
            raise AuditFault("SOURCE_CHANGED_DURING_AUDIT")
        return descriptor, info.st_size

    def verify(self):
        if _signature(os.fstat(self.fd)) != self.initial or self._names() != self.names:
            raise AuditFault("SOURCE_CHANGED_DURING_AUDIT")
        check = open_directory(self.path, create=False)
        try:
            if _signature(os.fstat(check)) != self.initial:
                raise AuditFault("SOURCE_CHANGED_DURING_AUDIT")
        finally:
            os.close(check)
        for name, signature in self.seen.items():
            if _signature(os.stat(name, dir_fd=self.fd, follow_symlinks=False)) != signature:
                raise AuditFault("SOURCE_CHANGED_DURING_AUDIT")


def _stream(descriptor, size, *, output=None):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        data = os.read(descriptor, min(remaining, 1024 * 1024))
        if not data:
            raise AuditFault("SOURCE_CHANGED_DURING_AUDIT")
        if output is not None:
            output.write(data)
        digest.update(data)
        remaining -= len(data)
    if os.read(descriptor, 1):
        raise AuditFault("SOURCE_CHANGED_DURING_AUDIT")
    return digest.hexdigest()


def _json(value, bounds):
    if not isinstance(value, str):
        raise AuditFault("JSON_INVALID")
    if len(value.encode("utf-8", "surrogatepass")) > bounds["json_bytes"]:
        raise AuditFault("JSON_LIMIT_EXCEEDED")
    depth, quoted, escaped = 0, False, False
    for character in value:
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character in "[{":
            depth += 1
            if depth > bounds["json_depth"]:
                raise AuditFault("JSON_LIMIT_EXCEEDED")
        elif character in "]}":
            depth -= 1

    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise AuditFault("JSON_INVALID")
            result[key] = item
        return result

    def invalid_constant(_):
        raise AuditFault("JSON_INVALID")

    try:
        result = json.loads(value, object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, TypeError, RecursionError):
        raise AuditFault("JSON_INVALID") from None
    pending, count = [result], 0
    while pending:
        item = pending.pop()
        count += 1
        if count > bounds["json_nodes"]:
            raise AuditFault("JSON_LIMIT_EXCEEDED")
        if isinstance(item, float) and not math.isfinite(item):
            raise AuditFault("JSON_INVALID")
        if isinstance(item, dict):
            pending.extend(item.values())
            count += len(item)
        elif isinstance(item, list):
            pending.extend(item)
    return result


class _Audit:
    def __init__(self, bounds):
        self.bounds = bounds
        self.report = {
            "schema_version": "rag-recovery-audit/1", "inspection_status": "complete",
            "components": {}, "findings": [], "limitations": dict(LIMITATIONS),
            "bounds": dict(bounds), "runtime": {"sqlite_version": sqlite3.sqlite_version},
        }
        self.sources = []
        self.changed = False
        self.optional_integrity_failed = False
        self.intent_indexes = {}
        self.progress_handlers = {}

    def finding(self, code, component, severity="info", reference=None, count=None):
        item = {"code": code, "component": component, "severity": severity}
        if reference is not None:
            item["reference"] = _reference(reference)
        if count is not None:
            item["count"] = count
        self.report["findings"].append(item)

    def incomplete(self, code, component, reference=None):
        self.report["inspection_status"] = "partial"
        self.report["components"].setdefault(component, {})["inspection"] = "unavailable"
        self.finding(code, component, "error", reference)
        if code == "SOURCE_CHANGED_DURING_AUDIT":
            self.changed = True

    def source(self, path, component, stack, **options):
        try:
            source = _Source(path, self.bounds["entries"], **options)
        except FileNotFoundError:
            self.incomplete("COMPONENT_ABSENT", component)
            self.report["components"][component]["presence"] = "absent"
            return None
        except (OSError, AuditFault) as error:
            self.incomplete(getattr(error, "code", "SOURCE_PATH_UNSUPPORTED"), component)
            return None
        self.sources.append(source)
        stack.callback(source.close)
        return source

    def database(self, source, name, component, scratch, stack):
        if source is None:
            self.incomplete("COMPONENT_UNAVAILABLE", component)
            return None
        if name not in source.names:
            self.incomplete("COMPONENT_ABSENT", component)
            self.report["components"][component]["presence"] = "absent"
            return None
        self.report["components"][component] = {"presence": "present", "inspection": "pending"}
        if any(item in (name + "-wal", name + "-shm", name + "-journal") or
               item.startswith(name + "-mj") for item in source.names):
            self.incomplete("SQLITE_SIDECARS_UNSUPPORTED", component)
            return None
        try:
            descriptor, size = source.open_file(name)
            with os.fdopen(descriptor, "rb", buffering=0) as incoming:
                if size > self.bounds["db_bytes"]:
                    raise AuditFault("DATABASE_LIMIT_EXCEEDED")
                destination = Path(scratch) / (component + ".sqlite3")
                output_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(output_fd, "wb") as output:
                    digest = _stream(incoming.fileno(), size, output=output)
            # SQLite 3.45.1 omits CHECK expressions when loading a read-only
            # Btree. Open only the already-created private copy with rw access,
            # then enforce query-only SQL before reading any schema or rows.
            connection = sqlite3.connect(destination.as_uri() + "?mode=rw", uri=True)
            stack.callback(connection.close)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.enable_load_extension(False)
            connection.execute("PRAGMA temp_store=MEMORY")
            steps = 0
            granularity = min(1000, self.bounds["sql_steps"])

            def progress():
                nonlocal steps
                steps += granularity
                return int(steps > self.bounds["sql_steps"])

            def authorize(action, first, second, database, trigger):
                if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ):
                    return sqlite3.SQLITE_OK if database in (None, "main") else sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_FUNCTION and second in ("count", "length", "substr", "pragma_index_info"):
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_PRAGMA:
                    if first in ("integrity_check", "foreign_key_check", "table_list", "data_version") and second is None:
                        return sqlite3.SQLITE_OK
                    if first in ("table_info", "foreign_key_list") and second in SCHEMAS[component]:
                        return sqlite3.SQLITE_OK
                    if component == "knowledge":
                        if first in ("table_info", "foreign_key_list", "index_list") and second == "upload_intents":
                            return sqlite3.SQLITE_OK
                        if first == "index_info" and second in self.intent_indexes.get(id(connection), set()):
                            return sqlite3.SQLITE_OK
                        if first == "integrity_check" and second in SCHEMAS["knowledge"]:
                            return sqlite3.SQLITE_OK
                        if first == "ignore_check_constraints" and second in ("ON", "OFF"):
                            return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY

            connection.set_authorizer(authorize)
            connection.set_progress_handler(progress, granularity)
            self.progress_handlers[id(connection)] = (progress, granularity)
            table_kinds = {row["name"]: row["type"] for row in self.rows(connection, "PRAGMA table_list")
                           if row["schema"] == "main"}
            integrity = self.integrity(connection, component, table_kinds)
            violations = self.rows(connection, "PRAGMA foreign_key_check")
            if violations:
                self.finding("SQLITE_FOREIGN_KEY_FAILED", component, "error", count=len(violations))
            for table, columns in SCHEMAS[component].items():
                kind = connection.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone()
                if kind is None or kind[0] != "table" or table_kinds.get(table) != "table":
                    raise AuditFault("SCHEMA_UNSUPPORTED")
                # Only fixed allowlisted names are used as SQL identifiers.
                actual = self.rows(connection, "PRAGMA table_info(" + table + ")")
                if len(actual) > 32 or not columns <= {row["name"] for row in actual}:
                    raise AuditFault("SCHEMA_UNSUPPORTED")
                if {row["name"]: row["pk"] for row in actual if row["pk"]} != PRIMARY_KEYS[table]:
                    raise AuditFault("SCHEMA_UNSUPPORTED")
                if any(row["type"].upper() != ("INTEGER" if row["name"] in INTEGER_COLUMNS else "TEXT")
                       for row in actual if row["name"] in columns):
                    raise AuditFault("SCHEMA_UNSUPPORTED")
                if any(row["notnull"] != int(row["name"] not in NULLABLE_CORE.get(table, set()))
                       for row in actual if row["name"] in columns):
                    raise AuditFault("SCHEMA_UNSUPPORTED")
                foreign_keys = self.rows(connection, "PRAGMA foreign_key_list(" + table + ")")
                if [tuple(row) for row in foreign_keys] != FOREIGN_KEYS.get(table, []):
                    raise AuditFault("SCHEMA_UNSUPPORTED")
                count = connection.execute("SELECT count(*) FROM " + table).fetchone()[0]
                if count > self.bounds["rows"]:
                    raise AuditFault("ROW_LIMIT_EXCEEDED")
            self.report["components"][component].update(
                inspection="complete", bytes=size, sha256=digest, integrity=integrity,
                foreign_key_violations=len(violations))
            return connection
        except (AuditFault, sqlite3.Error, OSError) as error:
            self.incomplete(getattr(error, "code", "DATABASE_READ_FAILED"), component)
            return None

    def integrity(self, connection, component, table_kinds):
        """Optional CHECK failures do not imply core physical data is unreadable.

        Only the exact optional-only CHECK diagnostic permits this fallback.
        Global structural integrity and all fixed core table checks must pass.
        All PRAGMAs apply to a private query-only copy, never the source database.
        """
        clean = lambda rows: len(rows) == 1 and tuple(rows[0]) == ("ok",)
        rows = self.rows(connection, "PRAGMA integrity_check")
        if clean(rows):
            return "ok"
        # SQLite's default output stops at 100 errors. A full page cannot
        # establish that a later core/other-table error was not truncated.
        if (component != "knowledge" or table_kinds.get("upload_intents") != "table" or not rows or len(rows) >= 100 or
                any(tuple(row) != ("CHECK constraint failed in upload_intents",) for row in rows)):
            raise AuditFault("SQLITE_INTEGRITY_FAILED")
        try:
            connection.execute("PRAGMA ignore_check_constraints=ON")
            if not clean(self.rows(connection, "PRAGMA integrity_check")):
                raise AuditFault("SQLITE_INTEGRITY_FAILED")
        finally:
            # An exception or exhausted SQL budget must not leave the private
            # connection configured to skip constraints for later operations.
            handler = self.progress_handlers.get(id(connection))
            connection.set_progress_handler(None, 0)
            try:
                connection.execute("PRAGMA ignore_check_constraints=OFF")
            finally:
                if handler is not None:
                    connection.set_progress_handler(*handler)
        for table in SCHEMAS["knowledge"]:
            if not clean(self.rows(connection, "PRAGMA integrity_check(" + table + ")")):
                raise AuditFault("SQLITE_INTEGRITY_FAILED")
        self.optional_integrity_failed = True
        self.incomplete("UPLOAD_INTENT_CONSTRAINT_FAILED", "upload_intents")
        return "core_checked_optional_constraints_failed"

    def rows(self, connection, sql, parameters=()):
        rows = connection.execute(sql, parameters).fetchmany(self.bounds["rows"] + 1)
        if len(rows) > self.bounds["rows"]:
            raise AuditFault("ROW_LIMIT_EXCEEDED")
        return rows

    def knowledge(self, connection):
        documents, tombstones, evidence, counts = {}, {}, {}, {}
        for row in self.rows(connection, "SELECT substr(document_id,1,129) AS id,substr(status,1,32) AS status,"
                             "substr(original_filename,-5) AS filename_tail, byte_size,"
                             "substr(index_status,1,32) AS index_status FROM documents ORDER BY document_id"):
            if not isinstance(row["id"], str) or not _UUID.fullmatch(row["id"]):
                self.incomplete("DOCUMENT_ID_INVALID", "knowledge", row["id"])
                continue
            if (not isinstance(row["filename_tail"], str) or row["status"] not in ("received", "parsed", "needs_review", "failed") or
                    row["index_status"] not in ("not_indexed", "indexing", "ready", "failed") or
                    type(row["byte_size"]) is not int or row["byte_size"] < 0):
                self.incomplete("DOCUMENT_RECORD_INVALID", "knowledge", row["id"])
                continue
            documents[row["id"]] = dict(row)
        for row in self.rows(connection, "SELECT substr(document_id,1,129),substr(state,1,32) FROM document_deletions ORDER BY document_id"):
            if not isinstance(row[0], str) or not _UUID.fullmatch(row[0]) or row[1] not in ("pending", "complete"):
                self.incomplete("TOMBSTONE_RECORD_INVALID", "knowledge", row[0])
                continue
            tombstones[row[0]] = row[1]
            if row[1] == "pending":
                self.finding("DELETION_PENDING", "knowledge", "warning", row[0])
            elif row[0] in documents:
                self.finding("COMPLETE_DELETION_DOCUMENT_RESIDUAL", "knowledge", "error", row[0])
        content_tables = ["pages", "chunks", "document_evidence"]
        units = connection.execute("SELECT type FROM sqlite_master WHERE name='source_units'").fetchone()
        if units:
            if units[0] != "table":
                raise AuditFault("SCHEMA_UNSUPPORTED")
            content_tables.append("source_units")
        for table in content_tables:
            rows = self.rows(connection, "SELECT substr(document_id,1,129) FROM " + table)
            counts[table] = Counter(row[0] for row in rows)
        for ident, document in documents.items():
            # Before multi-format ingestion all retained originals used .pdf.
            has_units = counts.get("source_units", {}).get(ident, 0)
            document["suffix"] = original_suffix(document["filename_tail"]) if has_units else ".pdf"
        for ident in sorted(tombstones):
            residual = sum(values[ident] for values in counts.values())
            if residual:
                self.finding("TOMBSTONE_CONTENT_RESIDUAL", "knowledge", "error", ident, residual)
        for row in self.rows(connection, "SELECT substr(document_id,1,129),substr(source_sha256,1,129) FROM document_evidence"):
            evidence[row[0]] = row[1]
        metadata = self.rows(connection, "SELECT singleton,substr(index_id,1,129) FROM index_metadata")
        index_id = None
        if len(metadata) != 1 or metadata[0][0] != 1:
            self.incomplete("CURRENT_INDEX_INVALID", "knowledge")
        elif metadata[0][1] is None:
            self.finding("CURRENT_INDEX_ABSENT", "knowledge")
        elif not isinstance(metadata[0][1], str) or not _HEX.fullmatch(metadata[0][1]):
            self.incomplete("CURRENT_INDEX_INVALID", "knowledge")
        else:
            index_id = metadata[0][1]
        self.report["components"]["knowledge"].update(documents=len(documents), tombstones=len(tombstones),
                                                     index_id=index_id)
        return {"documents": documents, "tombstones": tombstones, "evidence": evidence, "index_id": index_id}

    def originals(self, source, knowledge):
        if source is None or knowledge is None:
            self.incomplete("COMPONENT_UNAVAILABLE", "originals")
            return
        self.report["components"]["originals"] = {"presence": "present", "inspection": "complete",
                                                  "entries": len(source.names), "bytes_hashed": 0}
        documents, tombstones = knowledge["documents"], knowledge["tombstones"]
        for ident, document in sorted(documents.items()):
            if ident not in tombstones and document["status"] in ("parsed", "needs_review"):
                suffix = document["suffix"]
                if suffix is None or ident + suffix not in source.names:
                    self.finding("ORIGINAL_MISSING", "originals", "error", ident)
            if ident not in tombstones and document["status"] == "received":
                self.finding("UPLOAD_STATE_REQUIRES_REVIEW", "originals", "warning", ident)
        consumed = 0
        for name in source.names:
            suffix = Path(name).suffix
            if suffix == ".part" or suffix in ORIGINAL_MEDIA_TYPES:
                ident = name[:-len(suffix)]
            else:
                self.finding("ORIGINAL_ENTRY_UNSUPPORTED", "originals", "warning", name)
                continue
            if not _UUID.fullmatch(ident):
                self.finding("ORIGINAL_ENTRY_UNSUPPORTED", "originals", "warning", name)
                continue
            try:
                descriptor, size = source.open_file(name)
                with os.fdopen(descriptor, "rb", buffering=0) as incoming:
                    if ident in tombstones:
                        code = ("COMPLETE_DELETION_ORIGINAL_RESIDUAL" if tombstones[ident] == "complete"
                                else "PENDING_DELETION_ORIGINAL_RESIDUAL")
                        self.finding(code, "originals", "error" if tombstones[ident] == "complete" else "warning", ident)
                        continue
                    document = documents.get(ident)
                    if document is None:
                        self.finding("ORIGINAL_UNREFERENCED", "originals", "warning", ident)
                        continue
                    if document["status"] == "failed":
                        self.finding("FAILED_UPLOAD_RESIDUAL", "originals", "warning", ident)
                    elif suffix == ".part":
                        self.finding("ORIGINAL_PART_RESIDUAL", "originals", "warning", ident)
                    elif document["status"] in ("parsed", "needs_review"):
                        if suffix != document["suffix"]:
                            self.finding("ORIGINAL_SUFFIX_MISMATCH", "originals", "error", ident)
                        if consumed + size > self.bounds["original_bytes"]:
                            raise AuditFault("ORIGINAL_BYTE_LIMIT_EXCEEDED")
                        digest = _stream(incoming.fileno(), size)
                        consumed += size
                        if size != document["byte_size"]:
                            self.finding("ORIGINAL_SIZE_MISMATCH", "originals", "error", ident)
                        expected = knowledge["evidence"].get(ident)
                        if not isinstance(expected, str) or not _HASH.fullmatch(expected):
                            self.finding("ORIGINAL_HASH_UNVERIFIABLE", "originals", reference=ident)
                        elif digest != expected:
                            self.finding("ORIGINAL_HASH_MISMATCH", "originals", "error", ident)
            except (OSError, AuditFault) as error:
                self.incomplete(getattr(error, "code", "ORIGINAL_READ_FAILED"), "originals", ident)
        self.report["components"]["originals"]["bytes_hashed"] = consumed

    def _json_sql(self, field):
        # Field names come only from fixed call sites. Oversized values are
        # never fetched from SQLite into Python, including malformed JSON.
        return ("CASE WHEN length(CAST(" + field + " AS BLOB))<=" + str(self.bounds["json_bytes"]) +
                " THEN " + field + " ELSE NULL END AS " + field +
                ",length(CAST(" + field + " AS BLOB)) AS " + field + "_bytes")

    def jobs(self, connection, knowledge):
        query = ("SELECT substr(job_id,1,129) AS job_id,substr(state,1,32) AS state,"
                 "substr(origin,1,32) AS origin,attempts,max_attempts," + self._json_sql("payload_json") +
                 "," + self._json_sql("result_json") + " FROM jobs ORDER BY job_id")
        states = Counter()
        records = {}
        for row in self.rows(connection, query):
            ident, state = row["job_id"], row["state"]
            try:
                if any(row[field] is not None and row[field] > self.bounds["json_bytes"]
                       for field in ("payload_json_bytes", "result_json_bytes")):
                    raise AuditFault("JSON_LIMIT_EXCEEDED")
                if (not isinstance(ident, str) or not _HEX.fullmatch(ident) or
                        state not in ("queued", "running", "succeeded", "failed", "interrupted", "cancelled") or
                        row["origin"] not in ("http", "offline") or type(row["attempts"]) is not int or
                        type(row["max_attempts"]) is not int or not 0 <= row["attempts"] <= row["max_attempts"] <= 5 or
                        row["max_attempts"] < 1):
                    raise AuditFault("JOB_RECORD_INVALID")
                payload = _json(row["payload_json"], self.bounds)
                if (not isinstance(payload, dict) or set(payload) != {"version", "operation", "document_ids", "lexical"} or
                        type(payload["version"]) is not int or payload["version"] != 1 or payload["operation"] != "rebuild" or
                        payload["lexical"] not in ("tf", "legacy_unique", "tf_technical")):
                    raise AuditFault("JOB_RECORD_INVALID")
                ids = payload["document_ids"]
                if ids is not None and (not isinstance(ids, list) or not ids or
                                       any(not isinstance(item, str) or not _UUID.fullmatch(item) for item in ids)):
                    raise AuditFault("JOB_RECORD_INVALID")
                if row["origin"] == "http" and (ids is None or len(ids) != 1 or payload["lexical"] != "tf" or row["max_attempts"] != 3):
                    raise AuditFault("JOB_RECORD_INVALID")
                result = _json(row["result_json"], self.bounds) if row["result_json"] is not None else None
                if result is not None and not isinstance(result, dict):
                    raise AuditFault("JOB_RECORD_INVALID")
                if state == "succeeded" and (not isinstance(result, dict) or
                        not isinstance(result.get("index_id"), str) or not _HEX.fullmatch(result["index_id"])):
                    raise AuditFault("JOB_RECORD_INVALID")
            except (AuditFault, TypeError, ValueError, RecursionError) as error:
                self.incomplete("JOB_RECORD_INVALID", "jobs", ident)
                if getattr(error, "code", None) == "JSON_LIMIT_EXCEEDED":
                    self.finding("JSON_LIMIT_EXCEEDED", "jobs", "error", ident)
                continue
            states[state] += 1
            records[ident] = {"state": state, "origin": row["origin"], "max_attempts": row["max_attempts"],
                              "payload": payload}
            if state == "running":
                self.finding("JOB_RUNNING_SNAPSHOT", "jobs", "warning", ident)
            if knowledge is None:
                continue
            if state == "succeeded":
                current = knowledge["index_id"]
                code = ("JOB_SUCCESS_WITHOUT_CURRENT_INDEX" if current is None else
                        "JOB_INDEX_ID_MATCH" if result["index_id"] == current else "JOB_INDEX_HISTORICAL")
                self.finding(code, "jobs", reference=ident)
            for document in sorted(set(ids or [])):
                deleted = document in knowledge["tombstones"]
                missing = document not in knowledge["documents"]
                if state == "queued" and (deleted or missing):
                    self.finding("JOB_TARGET_DELETED" if deleted else "JOB_TARGET_MISSING", "jobs", "warning", ident)
                elif state == "succeeded" and (deleted or missing):
                    self.finding("JOB_SCOPE_NO_LONGER_PRESENT", "jobs", reference=ident)
        self.report["components"]["jobs"]["states"] = dict(sorted(states.items()))
        if knowledge is None:
            self.incomplete("KNOWLEDGE_COMPARISON_UNAVAILABLE", "jobs")
        return records

    def upload_intents(self, connection, knowledge, jobs):
        component = "upload_intents"
        if connection is None:
            self.incomplete("UPLOAD_INTENT_COMPONENT_UNAVAILABLE", component)
            return
        found = connection.execute("SELECT type FROM sqlite_master WHERE name='upload_intents'").fetchone()
        if found is None:
            self.report["components"][component] = {"presence": "absent", "inspection": "complete",
                                                      "legacy": True, "records": 0, "states": {}}
            return
        self.report["components"][component] = {
            "presence": "present", "inspection": "unavailable" if self.optional_integrity_failed else "complete"}
        if found[0] != "table":
            raise AuditFault("UPLOAD_INTENT_SCHEMA_UNSUPPORTED")
        columns = self.rows(connection, "PRAGMA table_info(upload_intents)")
        actual = tuple((row["name"], row["type"].upper(), row["notnull"], row["pk"]) for row in columns)
        if actual != _INTENT_COLUMNS or any(row["dflt_value"] is not None for row in columns):
            raise AuditFault("UPLOAD_INTENT_SCHEMA_UNSUPPORTED")
        if self.rows(connection, "PRAGMA foreign_key_list(upload_intents)"):
            raise AuditFault("UPLOAD_INTENT_SCHEMA_UNSUPPORTED")
        indexes = self.rows(connection, "PRAGMA index_list(upload_intents)")
        names = {row["name"] for row in indexes if isinstance(row["name"], str) and len(row["name"]) <= 128}
        self.intent_indexes[id(connection)] = names
        unique = set()
        for row in indexes:
            if row["unique"] and not row["partial"] and row["name"] in names:
                fields = self.rows(connection, "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (row["name"],))
                unique.add(tuple(item[0] for item in fields))
        if not {("request_id",), ("document_id",), ("job_id",)} <= unique:
            raise AuditFault("UPLOAD_INTENT_SCHEMA_UNSUPPORTED")
        count = connection.execute("SELECT count(*) FROM upload_intents").fetchone()[0]
        if count > self.bounds["rows"]:
            raise AuditFault("ROW_LIMIT_EXCEEDED")
        revisions = None
        if knowledge is not None:
            evidence_columns = self.rows(connection, "PRAGMA table_info(document_evidence)")
            if any(row["name"] == "revision_id" and row["type"].upper() == "TEXT" for row in evidence_columns):
                revisions = dict(self.rows(connection, "SELECT substr(document_id,1,129),substr(revision_id,1,129) FROM document_evidence"))
        states = Counter()
        projection = ",".join("policy_version" if name == "policy_version" else
                              "substr(" + name + ",1,129) AS " + name for name, *_ in _INTENT_COLUMNS)
        for row in self.rows(connection, "SELECT " + projection + " FROM upload_intents ORDER BY request_id"):
            ident, document, state = row["request_id"], row["document_id"], row["state"]
            try:
                if (not isinstance(ident, str) or not _HEX.fullmatch(ident) or
                        not isinstance(document, str) or not _UUID.fullmatch(document) or
                        not isinstance(row["job_id"], str) or not _HEX.fullmatch(row["job_id"]) or
                        type(row["policy_version"]) is not int or row["policy_version"] != 1 or
                        state not in _INTENT_STATES):
                    raise ValueError
                for field in ("created_at", "updated_at"):
                    stamp = datetime.fromisoformat(row[field].replace("Z", "+00:00"))
                    if stamp.utcoffset() is None or stamp.utcoffset().total_seconds() != 0:
                        raise ValueError
                if row["error_code"] is not None and not isinstance(row["error_code"], str):
                    raise ValueError
                if state != "deleted" and (not isinstance(row["request_fingerprint"], str) or
                                            not _HASH.fullmatch(row["request_fingerprint"])):
                    raise ValueError
                if state in _STORED_INTENT_STATES and (not isinstance(row["source_revision_id"], str) or
                                                       not _REVISION.fullmatch(row["source_revision_id"])):
                    raise ValueError
                if state not in _STORED_INTENT_STATES | {"deleted"} and row["source_revision_id"] is not None and (
                        not isinstance(row["source_revision_id"], str) or not _REVISION.fullmatch(row["source_revision_id"])):
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                self.incomplete("UPLOAD_INTENT_RECORD_INVALID", component, ident)
                continue
            states[state] += 1
            if state == "deleted" and (row["request_fingerprint"] is not None or row["source_revision_id"] is not None):
                self.finding("UPLOAD_INTENT_DELETED_UNSCRUBBED", component, "error", ident)
            fixed = uuid5(NAMESPACE_URL, "rag-playground/upload-index/v1/" + ident).hex
            fixed_matches = row["job_id"] == fixed
            if not fixed_matches:
                self.finding("UPLOAD_INTENT_JOB_ID_MISMATCH", component, "error", ident)
            if knowledge is not None:
                tombstone = knowledge["tombstones"].get(document)
                source = knowledge["documents"].get(document)
                if state == "deleted":
                    if tombstone is None:
                        self.finding("UPLOAD_INTENT_DELETED_WITHOUT_TOMBSTONE", component, "error", ident)
                elif tombstone is not None:
                    self.finding("UPLOAD_INTENT_TOMBSTONE_MISMATCH", component, "error", ident)
                elif source is None:
                    self.finding("UPLOAD_INTENT_DOCUMENT_MISSING", component, "error", ident)
                else:
                    expected = ("parsed" if state in _PARSED_INTENT_STATES else
                                "received" if state == "receiving" else "needs_review" if state == "needs_review" else "failed")
                    if source["status"] != expected:
                        self.finding("UPLOAD_INTENT_SOURCE_STATE_MISMATCH", component, "error", ident)
                    if state in _STORED_INTENT_STATES:
                        revision = revisions.get(document) if revisions is not None else None
                        if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
                            self.incomplete("UPLOAD_INTENT_REVISION_UNAVAILABLE", component, ident)
                        elif row["source_revision_id"] != revision:
                            self.finding("UPLOAD_INTENT_REVISION_MISMATCH", component, "error", ident)
            if state in ("receiving", "parse_failed", "upload_interrupted"):
                self.finding("UPLOAD_INTENT_" + state.upper(), component,
                             "info" if state == "parse_failed" else "warning", ident)
            if jobs is None or not fixed_matches:
                continue
            job = jobs.get(fixed)
            if job is not None:
                payload = job["payload"]
                if (job["origin"] != "http" or job["max_attempts"] != 3 or payload["version"] != 1 or
                        payload["operation"] != "rebuild" or payload["lexical"] != "tf" or
                        payload["document_ids"] != [document]):
                    self.finding("UPLOAD_INTENT_JOB_CONFLICT", component, "error", ident)
                else:
                    self.finding("UPLOAD_INTENT_JOB_PRESENT", component, reference=ident)
                    if state in ("receiving", "parse_failed", "upload_interrupted", "needs_review"):
                        self.finding("UPLOAD_INTENT_JOB_BEFORE_READY", component, "error", ident)
                    elif state in ("pending", "publishing", "dispatch_uncertain"):
                        self.finding("UPLOAD_INTENT_DELIVERY_UNACKNOWLEDGED", component, reference=ident)
            elif state == "published":
                self.finding("UPLOAD_INTENT_PUBLISHED_JOB_MISSING", component, "error", ident)
            elif state in ("pending", "publishing", "dispatch_uncertain"):
                self.finding({"pending": "UPLOAD_INTENT_DELIVERY_PENDING", "publishing": "UPLOAD_INTENT_DELIVERY_PUBLISHING",
                              "dispatch_uncertain": "UPLOAD_INTENT_DELIVERY_UNCERTAIN"}[state], component, "warning", ident)
        self.report["components"][component].update(records=count, states=dict(sorted(states.items())))
        if knowledge is None:
            self.incomplete("UPLOAD_INTENT_SOURCE_COMPARISON_UNAVAILABLE", component)
        if jobs is None:
            self.incomplete("UPLOAD_INTENT_JOB_COMPARISON_UNAVAILABLE", component)

    def traces(self, connection, knowledge):
        count = 0
        query = "SELECT substr(trace_id,1,129) AS trace_id," + self._json_sql("record") + " FROM query_traces ORDER BY trace_id"
        for row in self.rows(connection, query):
            ident = row["trace_id"]
            count += 1
            try:
                if row["record_bytes"] is not None and row["record_bytes"] > self.bounds["json_bytes"]:
                    raise AuditFault("JSON_LIMIT_EXCEEDED")
                if not isinstance(ident, str) or not _UUID.fullmatch(ident):
                    raise AuditFault("TRACE_RECORD_INVALID")
                record = _json(row["record"], self.bounds)
                references = validated_references(record)
                if record["trace_id"] != ident or any(not _UUID.fullmatch(item) for item in references):
                    raise AuditFault("TRACE_RECORD_INVALID")
            except (AuditFault, ValueError, TypeError, KeyError, RecursionError) as error:
                self.incomplete("TRACE_RECORD_INVALID", "traces", ident)
                if getattr(error, "code", None) == "JSON_LIMIT_EXCEEDED":
                    self.finding("JSON_LIMIT_EXCEEDED", "traces", "error", ident)
                continue
            if knowledge is None:
                continue
            for document in sorted(references):
                state = knowledge["tombstones"].get(document)
                if state:
                    self.finding("COMPLETE_DELETION_TRACE_RESIDUAL" if state == "complete" else
                                 "PENDING_DELETION_TRACE_RESIDUAL", "traces", "error" if state == "complete" else "warning", ident)
                elif document not in knowledge["documents"]:
                    self.finding("TRACE_REFERENCE_UNKNOWN", "traces", reference=ident)
        self.report["components"]["traces"]["records"] = count
        if knowledge is None:
            self.incomplete("KNOWLEDGE_COMPARISON_UNAVAILABLE", "traces")

    def finish(self):
        for source in self.sources:
            try:
                source.verify()
            except (OSError, AuditFault):
                self.changed = True
        if self.changed:
            # All cross-component observations depend on the same supplied
            # artifact set. Never return a mixture of before/after conclusions.
            self.report["inspection_status"] = "partial"
            self.report["findings"] = []
            self.report["components"] = {key: {"inspection": "unavailable"}
                                         for key in self.report["components"]}
            self.finding("SOURCE_CHANGED_DURING_AUDIT", "snapshot", "error")
        # Duplicated references (e.g. two residual traces to the same document)
        # produce one stable finding per code/reference, with counts in inventory.
        unique = {json.dumps(item, sort_keys=True): item for item in self.report["findings"]}
        self.report["findings"] = sorted(unique.values(), key=lambda item:
            (item["component"], item["code"], item.get("reference", ""), item.get("count", 0)))
        return self.report


def audit(snapshot_root, *, trace_root=None, trace_not_supplied=False, limits=None):
    bounds = dict(DEFAULT_LIMITS)
    observer = _Audit(bounds)
    try:
        if limits is not None:
            if (not isinstance(limits, dict) or set(limits) - set(bounds) or
                    any(type(value) is not int or not 1 <= value <= bounds[key] for key, value in limits.items())):
                raise AuditFault("LIMITS_INVALID")
            bounds.update(limits)
            observer = _Audit(bounds)
        if (trace_root is None) == (not trace_not_supplied):
            raise AuditFault("TRACE_SELECTION_REQUIRED")
        root = _absolute(snapshot_root)
        trace = _absolute(trace_root) if trace_root is not None else None
        # Do NOT call tempfile.gettempdir(): its probe can create files before
        # overlap is checked. Supply a validated parent to TemporaryDirectory.
        scratch_parent = _absolute(tempfile.tempdir or os.environ.get("TMPDIR") or "/tmp")
        if any(scratch_parent == source or scratch_parent.is_relative_to(source)
               for source in (root, trace) if source is not None):
            raise AuditFault("SCRATCH_OVERLAPS_SOURCE")
        with ExitStack() as stack:
            scratch_fd = open_directory(scratch_parent, create=False)
            stack.callback(os.close, scratch_fd)
            source = observer.source(root, "snapshot", stack)
            archive = observer.source(trace, "traces", stack) if trace is not None else None
            originals = None
            if source is not None:
                originals = observer.source(root / "originals", "originals", stack,
                                            parent=source, name="originals")
            if any((os.fstat(scratch_fd).st_dev, os.fstat(scratch_fd).st_ino) ==
                   (os.fstat(item.fd).st_dev, os.fstat(item.fd).st_ino) for item in observer.sources):
                raise AuditFault("SCRATCH_OVERLAPS_SOURCE")
            # Anchor creation, access and cleanup to the pinned parent. A path
            # replacement cannot redirect mkdir/SQLite/cleanup into an input.
            scratch = stack.enter_context(tempfile.TemporaryDirectory(
                prefix="rag-snapshot-audit-", dir="/proc/self/fd/" + str(scratch_fd)))
            knowledge_db = observer.database(source, "knowledge.sqlite3", "knowledge", scratch, stack)
            jobs_db = observer.database(source, "jobs.sqlite3", "jobs", scratch, stack)
            traces_db = observer.database(archive, "query-traces.sqlite3", "traces", scratch, stack) if trace is not None else None
            if trace_not_supplied:
                observer.incomplete("TRACE_SCOPE_UNAVAILABLE", "traces")
            knowledge = None
            if knowledge_db is not None:
                try:
                    knowledge = observer.knowledge(knowledge_db)
                    if observer.report["components"]["knowledge"]["inspection"] != "complete":
                        # A filtered subset cannot justify cross-resource
                        # absence claims after authoritative rows were invalid.
                        knowledge = None
                except (AuditFault, sqlite3.Error, ValueError, TypeError):
                    observer.incomplete("KNOWLEDGE_CHECK_INCOMPLETE", "knowledge")
            observer.originals(originals, knowledge)
            job_records = None
            for connection, component, inspect in ((jobs_db, "jobs", observer.jobs), (traces_db, "traces", observer.traces)):
                if connection is not None:
                    try:
                        result = inspect(connection, knowledge)
                        if component == "jobs" and observer.report["components"]["jobs"]["inspection"] == "complete":
                            job_records = result
                    except (AuditFault, sqlite3.Error, ValueError, TypeError):
                        observer.incomplete("COMPONENT_CHECK_INCOMPLETE", component)
            try:
                observer.upload_intents(knowledge_db, knowledge, job_records)
            except (AuditFault, sqlite3.Error, ValueError, TypeError) as error:
                observer.incomplete(getattr(error, "code", "UPLOAD_INTENT_CHECK_INCOMPLETE"), "upload_intents")
            return observer.finish()
    except (AuditFault, OSError, ValueError, TypeError) as error:
        observer.report["inspection_status"] = "refused"
        observer.finding(getattr(error, "code", "AUDIT_INPUT_UNAVAILABLE"), "snapshot", "error")
        return observer.report


def exit_code(report):
    if report["inspection_status"] != "complete":
        return 2
    return int(any(item["severity"] in ("warning", "error") for item in report["findings"]))


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse otherwise echoes unknown option values or private paths.
        raise AuditFault("CLI_ARGUMENT_INVALID")


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("--snapshot-root", required=True)
    traces = parser.add_mutually_exclusive_group(required=True)
    traces.add_argument("--trace-snapshot-root")
    traces.add_argument("--trace-not-supplied", action="store_true")
    try:
        args = parser.parse_args(argv)
        report = audit(args.snapshot_root, trace_root=args.trace_snapshot_root,
                       trace_not_supplied=args.trace_not_supplied)
    except Exception as error:
        report = _Audit(DEFAULT_LIMITS).report
        report["inspection_status"] = "refused"
        report["findings"] = [{"code": error.code if isinstance(error, AuditFault) else "AUDIT_INTERNAL_ERROR",
                               "component": "snapshot", "severity": "error"}]
    print(json.dumps(report, ensure_ascii=True, sort_keys=True, allow_nan=False))
    return exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
