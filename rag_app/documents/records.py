from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections import Counter
from functools import wraps
from typing import Any
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from ..contracts import CitationData
from ..errors import ServiceError
from .evidence import canonical_json, text_sha256, make_revision
from hashlib import sha256
from ..config import ChunkingSpec
from .processing import parse_pdf
from .word import parse_docx
from .formats import ORIGINAL_MEDIA_TYPES, SUPPORTED_FORMATS_MESSAGE, original_suffix
from ..lifecycle import DocumentBusy, gate_for
from ..safe_paths import absolute_path, identity, open_directory, unlink_originals

from pypdf.errors import DependencyError, PdfReadError


logger = logging.getLogger(__name__)


_DOCUMENT_WITH_PROVENANCE = """
    SELECT d.*, e.source_sha256, e.revision_id, (
        SELECT count(*) FROM document_evidence other
        WHERE other.source_sha256=e.source_sha256 AND other.document_id<>d.document_id
          AND NOT EXISTS (SELECT 1 FROM document_deletions x WHERE x.document_id=other.document_id)
    ) AS same_bytes_other_documents
    FROM documents d LEFT JOIN document_evidence e USING(document_id)
"""

_FIND_CONTEXT_CHARS = 48
_LIBRARY_DOCUMENTS = """
    SELECT d.document_id, d.original_filename, d.document_version, d.page_count,
           COALESCE(json_extract(d.metadata_json, '$.source_format'), 'pdf') AS source_format,
           COALESCE(NULLIF(json_extract(d.metadata_json, '$.title'), ''), d.original_filename) AS title
    FROM documents d
    WHERE d.status='parsed' AND d.index_status='ready'
      AND NOT EXISTS (SELECT 1 FROM document_deletions x WHERE x.document_id=d.document_id)
"""


def log_failure(operation: str, ident: str, exc: Exception) -> None:
    """Log diagnostic context without document contents or exception messages.

    Parser/OS exceptions may embed private text or paths, so deliberately record
    only the operation, generated document ID and exception class.
    """
    logger.error("operation=%s document_id=%s exception_type=%s",
                 operation, ident, type(exc).__name__)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def insert_received_document(connection, ident, filename, byte_size, source_url, version, timestamp):
    """普通上传和持久导入在各自的接收事务中创建同一种文档记录。"""
    connection.execute(
        "INSERT INTO documents(document_id,original_filename,byte_size,status,"
        "source_url,document_version,created_at,updated_at) VALUES(?,?,?,'received',?,?,?,?)",
        (ident, filename, byte_size, source_url, version, timestamp, timestamp),
    )


def document_id(value: str) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise ServiceError(422, "INVALID_REQUEST", "文档 ID 必须是 UUID。") from None


def document_operation(method):
    @wraps(method)
    def protected(self, *args, **kwargs):
        try:
            with self.gate.operation():
                return method(self, *args, **kwargs)
        except DocumentBusy:
            raise ServiceError(409, "DOCUMENT_BUSY", "文档操作正在进行，请稍后手动重试。") from None
    return protected


class Store:
    def __init__(self, root: Path, *, chunking: ChunkingSpec | None = None,
                 lexical: str = 'tf', selection: str = 'complementary'):
        if lexical not in ('legacy_unique', 'tf', 'tf_technical') or selection not in ('legacy_page', 'complementary'):
            raise ValueError('Invalid retrieval policy')
        self.lexical, self.selection = lexical, selection
        self.chunking = chunking or ChunkingSpec()
        self.root = absolute_path(root)
        self.originals = self.root / "originals"
        self.db = self.root / "knowledge.sqlite3"
        self.gate = gate_for(self.root)
        self._root_identity = None
        self._originals_identity = None


    def connection(self):
        """One close/commit boundary for document and index operations."""
        from ..db import connect
        return connect(self.db)

    def initialize(self) -> None:
        # 固定目录身份；后续正式删除只操作这些已确认的目录。
        for path, name in [(self.root, "_root_identity"), (self.originals, "_originals_identity")]:
            fd = open_directory(path, create=True)
            try:
                setattr(self, name, identity(fd))
            finally:
                os.close(fd)
        with self.connection() as c:
            # 先拒绝不兼容的持久表，再创建缺失表；不把旧表存在当作契约正确。
            from ..upload_intents import validate_existing
            validate_existing(c)
            self._validate_deletion_schema(c)
            self._validate_evidence_schema(c)
            c.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS documents (
                  document_id TEXT PRIMARY KEY, original_filename TEXT NOT NULL,
                  byte_size INTEGER NOT NULL, status TEXT NOT NULL,
                  page_count INTEGER, text TEXT, metadata_json TEXT,
                  source_url TEXT, document_version TEXT,
                  error_code TEXT, error_message TEXT,
                  index_status TEXT NOT NULL DEFAULT 'not_indexed', index_error TEXT,
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS pages (
                  document_id TEXT NOT NULL REFERENCES documents(document_id),
                  page_number INTEGER NOT NULL, text TEXT NOT NULL,
                  PRIMARY KEY(document_id, page_number));
                CREATE TABLE IF NOT EXISTS source_units (
                  document_id TEXT NOT NULL, page_number INTEGER NOT NULL,
                  unit_json TEXT NOT NULL,
                  PRIMARY KEY(document_id, page_number),
                  FOREIGN KEY(document_id, page_number) REFERENCES pages(document_id, page_number)
                    ON DELETE CASCADE);
                CREATE TABLE IF NOT EXISTS chunks (
                  chunk_id INTEGER PRIMARY KEY,
                  document_id TEXT NOT NULL REFERENCES documents(document_id),
                  page_number INTEGER NOT NULL, start_offset INTEGER NOT NULL,
                  end_offset INTEGER NOT NULL, text TEXT NOT NULL);
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(search_terms);
                CREATE INDEX IF NOT EXISTS idx_documents_created
                  ON documents(created_at DESC, document_id ASC);
                CREATE INDEX IF NOT EXISTS idx_documents_status_created
                  ON documents(status, created_at DESC, document_id ASC);
                CREATE INDEX IF NOT EXISTS idx_chunks_document_page
                  ON chunks(document_id, page_number);
                CREATE TABLE IF NOT EXISTS document_deletions (
                  document_id TEXT PRIMARY KEY,
                  state TEXT NOT NULL CHECK(state IN ('pending','complete')),
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS document_evidence (
                  document_id TEXT PRIMARY KEY NOT NULL
                    REFERENCES documents(document_id) ON DELETE CASCADE,
                  identity_version INTEGER NOT NULL CHECK(identity_version = 1),
                  source_sha256 TEXT NOT NULL,
                  parser_spec_json TEXT NOT NULL,
                  page_manifest_json TEXT NOT NULL,
                  revision_id TEXT NOT NULL,
                  chunking_spec_json TEXT);
                CREATE INDEX IF NOT EXISTS idx_document_evidence_source
                  ON document_evidence(source_sha256);
            """)
            interrupted = [r[0] for r in c.execute("SELECT document_id FROM documents WHERE status='received'")]
            for ident in interrupted:
                cleanup = self._cleanup_failed_upload(ident)
                c.execute("UPDATE documents SET status='failed', error_code='INTERRUPTED', error_message=?, text=NULL, metadata_json=NULL, updated_at=? WHERE document_id=?",
                          ("处理曾中断，请重新上传。" + cleanup, now(), ident))
            c.execute("UPDATE documents SET index_status='failed', index_error='索引曾中断，请重新建立索引。', updated_at=? WHERE index_status='indexing'", (now(),))
            from ..retrieval.index import initialize
            initialize(c)
            from ..upload_intents import maintain_on_initialize
            maintain_on_initialize(c)

    @staticmethod
    def _validate_deletion_schema(conn):
        # PRAGMA table_info: (序号, 名称, 类型, NOT NULL, 默认值, 主键位置)。
        row = conn.execute("SELECT type,sql FROM sqlite_master WHERE name='document_deletions'").fetchone()
        if row is None:
            return
        columns = [tuple(item) for item in conn.execute("PRAGMA table_info(document_deletions)")]
        expected = [(0,'document_id','TEXT',0,None,1), (1,'state','TEXT',1,None,0),
                    (2,'created_at','TEXT',1,None,0), (3,'updated_at','TEXT',1,None,0)]
        normalized = ''.join((row['sql'] or '').lower().split()).replace('"','').replace('`','').replace('[','').replace(']','')
        checks = ["check(statein('pending','complete'))", "check(statein('complete','pending'))"]
        if row['type'] != 'table' or columns != expected or not any(check in normalized for check in checks):
            raise sqlite3.DatabaseError("Incompatible deletion metadata schema")

    @staticmethod
    def _validate_evidence_schema(conn):
        # 同样核对 table_info 的六个字段；外键/版本约束决定身份记录是否可信。
        row = conn.execute("SELECT type,sql FROM sqlite_master WHERE name='document_evidence'").fetchone()
        if row is None:
            return
        columns = [tuple(item) for item in conn.execute("PRAGMA table_info(document_evidence)")]
        names = [('document_id','TEXT',1,1), ('identity_version','INTEGER',1,0),
                 ('source_sha256','TEXT',1,0), ('parser_spec_json','TEXT',1,0),
                 ('page_manifest_json','TEXT',1,0), ('revision_id','TEXT',1,0),
                 ('chunking_spec_json','TEXT',0,0)]
        expected = [(i,name,kind,required,None,primary) for i,(name,kind,required,primary) in enumerate(names)]
        foreign_keys = [tuple(item) for item in conn.execute("PRAGMA foreign_key_list(document_evidence)")]
        sql = ''.join((row['sql'] or '').lower().split())
        if (row['type'] != 'table' or columns != expected
                or foreign_keys != [(0,0,'documents','document_id','document_id','NO ACTION','CASCADE','NONE')]
                or 'check(identity_version=1)' not in sql):
            raise sqlite3.DatabaseError("Incompatible evidence metadata schema")

    def _cleanup_failed_upload(self, ident: str) -> str:
        """仅清理失败/中断上传的文件；清理失败提示追加到原错误，不掩盖原错误。"""
        ident = document_id(ident)
        failed = False
        for suffix in (".part", *ORIGINAL_MEDIA_TYPES):
            try:
                (self.originals / (ident + suffix)).unlink(missing_ok=True)
            except OSError as exc:
                log_failure("cleanup_original", ident, exc)
                failed = True
        return " 部分临时文件清理失败，请保留文档 ID 排查。" if failed else ""

    def _ordinary_parse_result_after_error(self, ident, expected_status, revision_id, unit_count):
        """Return the stored result, or authorize cleanup only for an empty received record."""
        from ..upload_intents import readonly

        try:
            with readonly(self.db) as db:
                db.execute('BEGIN')
                row = db.execute(_DOCUMENT_WITH_PROVENANCE + ' WHERE d.document_id=?', (ident,)).fetchone()
                counts = db.execute("""
                    SELECT (SELECT count(*) FROM pages WHERE document_id=:id),
                           (SELECT count(*) FROM source_units WHERE document_id=:id)
                    """, {'id': ident}).fetchone()
                if (row and revision_id is not None and row['revision_id'] == revision_id
                        and row['status'] == expected_status and row['page_count'] == unit_count
                        and tuple(counts) == (unit_count, unit_count)):
                    return self.serialize(row)
                if (row and row['status'] == 'received' and row['revision_id'] is None
                        and row['page_count'] is None and row['text'] is None and row['metadata_json'] is None
                        and tuple(counts) == (0, 0)):
                    return None
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            log_failure("ingest_verify_commit", ident, exc)
        raise ServiceError(503, "UPLOAD_COMMIT_UNCERTAIN", "解析提交结果未确认，原件已保留，请按文档 ID 核对。", ident)

    def _save_and_parse_original(self, content, ident, suffix):
        partial_path = self.originals / (ident + ".part")
        original_path = self.originals / (ident + suffix)
        try:
            with partial_path.open("xb") as stream:
                stream.write(content)
            # 独占创建和硬链接都拒绝覆盖已有原件。
            os.link(partial_path, original_path)
            partial_path.unlink()
        except OSError as exc:
            log_failure("ingest_save_original", ident, exc)
            raise ServiceError(500, "SAVE_FAILED", "原文件保存失败。", ident) from None
        try:
            parser = {".pdf": parse_pdf, ".docx": parse_docx}.get(suffix)
            if parser is None:
                from .structured import parse_structured
                parsed = parse_structured(original_path, suffix)
            else:
                parsed = parser(original_path)
            quality_counts = Counter(unit["quality"] for unit in parsed.units)
            metadata = {
                "source_format": suffix[1:],
                "source_path": f"data/originals/{ident}{suffix}",
                "total_pages": len(parsed.pages),
                "title": parsed.title,
                "author": parsed.author,
                "quality_counts": dict(quality_counts),
            }
        except (DependencyError, ImportError) as exc:
            log_failure("ingest_parse", ident, exc)
            raise ServiceError(500, "INTERNAL_ERROR", "解析环境缺少必要依赖。", ident) from None
        except OSError as exc:
            log_failure("ingest_parse", ident, exc)
            raise ServiceError(500, "INTERNAL_ERROR", "已保存文件无法读取。", ident) from None
        except (PdfReadError, ValueError, TypeError, KeyError, IndexError) as exc:
            log_failure("ingest_parse", ident, exc)
            raise ServiceError(422, "PARSE_FAILED", f"无法解析此 {suffix[1:].upper()}，请核对格式或加密状态。", ident) from None
        if not parsed.text and suffix == ".pdf" and not (quality_counts["needs_ocr"] or quality_counts["review"]):
            raise ServiceError(422, "NO_TEXT", "PDF 没有可提取的正文或已识别的图像。", ident)
        return parsed, metadata

    def _record_upload_failure(self, ident, exc, intent):
        if not isinstance(exc, ServiceError):
            log_failure("ingest", ident, exc)
        # 已明确分类的业务错误原样保留；存储错误和意外错误分别给出可定位的失败原因。
        if isinstance(exc, ServiceError):
            error = exc
        elif isinstance(exc, sqlite3.Error):
            error = ServiceError(503, "PERSIST_FAILED", "正文持久化失败。", ident)
        else:
            error = ServiceError(500, "INTERNAL_ERROR", "文档处理失败。", ident)
        error.message += self._cleanup_failed_upload(ident)
        try:
            with self.connection() as connection:
                connection.execute("DELETE FROM pages WHERE document_id=?", (ident,))
                connection.execute(
                    "UPDATE documents SET status='failed',text=NULL,metadata_json=NULL,"
                    "error_code=?,error_message=?,updated_at=? WHERE document_id=?",
                    (error.code, error.message, now(), ident),
                )
                if intent is not None:
                    intent.failed(connection, error.code)
        except sqlite3.Error as exc:
            log_failure("ingest_persist_failure", ident, exc)
            error.message += " 失败状态暂时无法保存，请按 ID 查询确认；修复存储故障后停止服务并通过单进程启动器重启恢复。"
        return error

    @document_operation
    def ingest(self, content: bytes, filename: str, source_url: str | None = None,
               version: str | None = None, *, _intent=None) -> dict[str, Any]:
        """留下接收记录，保存并解析原件，再一次提交页、来源和解析终态。"""
        suffix = original_suffix(filename)
        if suffix is None:
            raise ServiceError(415, "UNSUPPORTED_FILE", SUPPORTED_FORMATS_MESSAGE)
        ident = _intent.document_id if _intent is not None else str(uuid4())
        if _intent is None:
            try:
                with self.connection() as connection:
                    insert_received_document(connection, ident, filename, len(content), source_url, version, now())
            except sqlite3.Error as exc:
                log_failure("ingest_create_record", ident, exc)
                raise ServiceError(503, "PERSIST_FAILED", "无法创建文档记录，请稍后重试。", ident) from None

        try:
            parsed, metadata = self._save_and_parse_original(content, ident, suffix)
        except Exception as exc:
            raise self._record_upload_failure(ident, exc, _intent) from None

        status = "parsed" if parsed.text else "needs_review"
        revision_id = None
        try:
            with self.connection() as connection:
                connection.executemany(
                    "INSERT INTO pages VALUES(?,?,?)",
                    [(ident, number, body) for number, body in parsed.pages],
                )
                connection.executemany(
                    "INSERT INTO source_units(document_id,page_number,unit_json) VALUES(?,?,?)",
                    [(ident, number, canonical_json(unit))
                     for (number, _), unit in zip(parsed.pages, parsed.units, strict=True)],
                )
                source_digest = sha256(content).hexdigest()
                page_manifest = [[number, text_sha256(body)] for number, body in parsed.pages]
                revision_id = make_revision(ident, source_digest, parsed.parser_spec, page_manifest)
                connection.execute(
                    "INSERT INTO document_evidence VALUES(?,1,?,?,?,?,NULL)",
                    (ident, source_digest, canonical_json(parsed.parser_spec),
                     canonical_json(page_manifest), revision_id),
                )
                connection.execute(
                    "UPDATE documents SET status=?,page_count=?,text=?,metadata_json=?,updated_at=? WHERE document_id=?",
                    (status, len(parsed.pages), parsed.text, canonical_json(metadata), now(), ident),
                )
                if _intent is not None:
                    # 解析结果与待投递回执共用本事务，任务入队由提交后的发布流程负责。
                    _intent.store_parse_result(connection, status, revision_id)
        except Exception as exc:
            # 数据库可能已提交；独立读取能够确认回滚后，才允许清理原件。
            if _intent is None:
                result = self._ordinary_parse_result_after_error(ident, status, revision_id, len(parsed.pages))
                if result is not None:
                    return result
            elif _intent.committed():
                return self.get(ident, include_text=False)
            raise self._record_upload_failure(ident, exc, _intent) from None

        # 此时解析已提交；只读结果失败不应触发原件清理或把成功记录改为失败。
        try:
            return self.get(ident, include_text=False)
        except sqlite3.Error as exc:
            log_failure("ingest_read_result", ident, exc)
            raise ServiceError(503, "PERSIST_FAILED", "结果读取失败，请使用文档 ID 查询确认。", ident) from None

    @staticmethod
    def serialize(row: sqlite3.Row, include_text: bool = False) -> dict[str, Any]:
        summary = {
            "original_filename": row["original_filename"],
            "byte_size": row["byte_size"],
            "page_count": row["page_count"],
            "text_length": len(row["text"]) if row["text"] is not None else None,
        }
        error = None
        if row["error_code"]:
            error = {"code": row["error_code"], "message": row["error_message"]}
        # 解析完成只说明正文已保存；索引另行建立成功后，文档才可参与检索。
        queryable = row["status"] == "parsed" and row["index_status"] == "ready"
        metadata = json.loads(row["metadata_json"]) if row["metadata_json"] else None
        if metadata is not None:
            # Older evidence predates unit-level quality assessment.
            metadata.setdefault("source_format", "pdf")
            metadata.setdefault("quality_counts", {})
        result = {
            "document_id": row["document_id"], "status": row["status"],
            "summary": summary,
            "metadata": metadata,
            "provenance": {"source_url": row["source_url"], "document_version": row["document_version"],
                           "source_sha256": row["source_sha256"], "revision_id": row["revision_id"],
                           "same_bytes_other_documents": row["same_bytes_other_documents"]},
            "error": error,
            "index_status": row["index_status"], "index_error": row["index_error"],
            "queryable": queryable,
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        if include_text:
            result["text"] = row["text"] if row["status"] == "parsed" else None
        return result

    @document_operation
    def get(self, ident: str, include_text: bool = True) -> dict[str, Any]:
        ident = document_id(ident)
        with self.connection() as c:
            if c.execute("SELECT 1 FROM document_deletions WHERE document_id=?", (ident,)).fetchone():
                raise ServiceError(410, "DOCUMENT_DELETED", "文档已删除或删除待完成，原文不可用。", ident)
            row = c.execute(_DOCUMENT_WITH_PROVENANCE + " WHERE d.document_id=?", (ident,)).fetchone()
        if not row:
            raise ServiceError(404, "DOCUMENT_NOT_FOUND", "文档不存在。", ident)
        return self.serialize(row, include_text=include_text)

    @document_operation
    def list(self, limit: int = 20, offset: int = 0, status: str | None = None) -> dict[str, Any]:
        where, values = ("WHERE status=?", [status]) if status else ("", [])
        with self.connection() as c:
            total = c.execute(f"SELECT count(*) FROM documents {where}", values).fetchone()[0]
            rows = c.execute(_DOCUMENT_WITH_PROVENANCE + f" {where} "
                             "ORDER BY created_at DESC, document_id ASC LIMIT ? OFFSET ?", values + [limit, offset]).fetchall()
        return {"items": [self.serialize(r) for r in rows], "total": total, "limit": limit, "offset": offset}

    @document_operation
    def library(self, query: str, limit: int, offset: int) -> dict:
        catalog = f"FROM ({_LIBRARY_DOCUMENTS})"
        params = {}
        if query:
            catalog += " WHERE instr(lower(title), lower(:q)) > 0 OR instr(lower(original_filename), lower(:q)) > 0"
            params["q"] = query
        with self.connection() as db:
            # 计数与分页共享读快照，资料在本次读取中不会跨越两种索引状态。
            db.execute("BEGIN")
            total = db.execute(f"SELECT count(*) {catalog}", params).fetchone()[0]
            rows = db.execute(f"""SELECT * {catalog}
                ORDER BY title COLLATE NOCASE, original_filename COLLATE NOCASE,
                         document_version COLLATE NOCASE, document_id
                LIMIT :limit OFFSET :offset""", {**params, "limit": limit, "offset": offset}).fetchall()
        return {"items": [dict(row) for row in rows], "total": total, "limit": limit, "offset": offset}

    @document_operation
    def library_document(self, ident: str) -> dict:
        with self.connection() as db:
            return self._library_entry(db, document_id(ident))

    @staticmethod
    def _library_entry(db, ident: str) -> dict:
        row = db.execute(_LIBRARY_DOCUMENTS + " AND d.document_id=?", (ident,)).fetchone()
        if row is None:
            raise ServiceError(404, "LIBRARY_DOCUMENT_UNAVAILABLE", "这份资料当前不可检索。")
        return dict(row)

    @document_operation
    def find_in_manual(self, ident: str, phrase: str, after_page: int, limit: int) -> dict:
        ident = document_id(ident)
        with self.connection() as db:
            db.execute("BEGIN")
            self._library_entry(db, ident)
            # 从指定物理页往后找，每页只给第一次命中的短上下文。SQLite 的字符位置从 1 开始。
            rows = db.execute("""
                WITH hits AS (
                    SELECT page_number, text, instr(lower(text), lower(:phrase)) AS pos,
                           CASE WHEN json_extract(u.unit_json, '$.kind') != 'page'
                                THEN json_extract(u.unit_json, '$.label') END AS source_label
                    FROM pages LEFT JOIN source_units u USING(document_id, page_number)
                    WHERE document_id=:ident AND page_number>:after
                )
                SELECT page_number, source_label, pos-1 AS start_offset,
                       substr(text, max(1, pos-:radius), min(:radius, pos-1)) AS before,
                       substr(text, pos, length(:phrase)) AS match,
                       substr(text, pos+length(:phrase), :radius) AS after
                FROM hits WHERE pos>0 ORDER BY page_number LIMIT :count
                """, {"ident": ident, "phrase": phrase, "after": after_page,
                      "count": limit + 1, "radius": _FIND_CONTEXT_CHARS}).fetchall()
        items = [dict(row) for row in rows[:limit]]
        return {"items": items, "next_after_page": items[-1]["page_number"] if len(rows) > limit else None}

    @document_operation
    def citation_for_match(self, ident: str, number: int, offset: int, match: str) -> CitationData:
        try:
            page = self.page(ident, number)
        except ServiceError as error:
            if error.code not in ('PAGE_NOT_FOUND', 'DOCUMENT_NOT_PARSED'):
                raise
            raise ServiceError(409, 'SOURCE_ANCHOR_UNAVAILABLE', '原词所在页面暂不可用，请重新查找。') from None
        document, text = page['document'], page['text']
        end = offset + len(match)
        if not document['queryable'] or text[offset:end] != match:
            raise ServiceError(409, 'SOURCE_ANCHOR_UNAVAILABLE', '原词位置已无法核对，请重新查找。')
        # 只把访客在查词结果中看见的上下文作为指定原文，从当前保存的物理页重新取字。
        return {'citation_id': 1, 'document_id': document['document_id'],
                'document_title': (document['metadata'] or {}).get('title') or document['summary']['original_filename'],
                'document_version': document['provenance']['document_version'],
                'page_number': number, 'quote': text[max(0, offset - _FIND_CONTEXT_CHARS):end + _FIND_CONTEXT_CHARS],
                'source_url': document['provenance']['source_url'],
                'section': page['source_unit']['label'] if document['metadata']['source_format'] != 'pdf' else None}

    @document_operation
    def page(self, ident: str, number: int) -> dict[str, Any]:
        doc = self.get(ident, include_text=False)
        if doc["status"] not in ("parsed", "needs_review"):
            raise ServiceError(409, "DOCUMENT_NOT_PARSED", "文档尚未解析成功。", ident)
        with self.connection() as c:
            row = c.execute("SELECT p.text, u.unit_json FROM pages p LEFT JOIN source_units u "
                            "USING(document_id,page_number) WHERE document_id=? AND page_number=?",
                            (ident, number)).fetchone()
        if row is None:
            raise ServiceError(404, "PAGE_NOT_FOUND", "该原文位置不存在。", ident)
        if row["unit_json"] is not None:
            unit = json.loads(row["unit_json"])
        elif doc["metadata"]["quality_counts"]:
            raise ServiceError(503, "SOURCE_UNIT_UNAVAILABLE", "原文定位记录缺失。", ident)
        else:
            unit = {"kind": "page", "locator": {"page": number}, "label": f"第 {number} 页", "quality": "unassessed"}
        return {"document_id": ident, "page_number": number, "text": row["text"], "document": doc, "source_unit": unit}


    def has_deleted_documents(self, ids: set[str]) -> bool:
        """任一引用有 pending/complete 删除记录就返回 True；读库失败不能当作未删除。

        晚到的 trace 读写会调用此处，因此使用只读短超时连接，不创建数据库。
        """
        if not ids:
            return False
        if len(ids) > 500:
            raise ValueError("Too many document references")
        conn = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            placeholders = ",".join("?" for _ in ids)
            return conn.execute(f"SELECT 1 FROM document_deletions WHERE document_id IN ({placeholders}) LIMIT 1", sorted(ids)).fetchone() is not None
        finally:
            conn.close()

    def deletion_status(self, ident: str) -> dict[str, Any]:
        ident = document_id(ident)
        with self.connection() as c:
            row = c.execute("SELECT document_id,state,created_at,updated_at FROM document_deletions WHERE document_id=?", (ident,)).fetchone()
        if row is None:
            raise ServiceError(404, "DELETION_NOT_FOUND", "尚无此文档的删除记录。", ident)
        return dict(row)

    def pending_deletions(self, after="", limit=20):
        with self.connection() as c:
            return [row[0] for row in c.execute("SELECT document_id FROM document_deletions WHERE state='pending' AND document_id>? ORDER BY document_id LIMIT ?", (after, limit))]

    def delete(self, ident: str, purge_traces) -> dict[str, Any]:
        """首次删除、同 ID 重试和启动恢复都从这里取得同一把独占锁。"""
        ident = document_id(ident)
        try:
            with self.gate.exclusive():
                already_deleted = self._quarantine_for_deletion(ident) == "complete"
                if not already_deleted:
                    self._finish_pending_deletion(ident, purge_traces)
        except DocumentBusy:
            raise ServiceError(409, "DOCUMENT_BUSY", "文档处理、查询或原件读取正在进行，请稍后重试删除。", ident) from None
        return {"document_id": ident, "status": "deleted", "already_deleted": already_deleted}

    def _quarantine_for_deletion(self, ident: str) -> str:
        """返回已提交的删除状态。pending 和原文、索引的撤下一起提交。"""
        from ..upload_intents import tombstone

        try:
            with self.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                intent = connection.execute(
                    "SELECT state FROM document_deletions WHERE document_id=?", (ident,)
                ).fetchone()
                if intent is None:
                    document = connection.execute(
                        "SELECT status,index_status FROM documents WHERE document_id=?", (ident,)
                    ).fetchone()
                    if document is None:
                        raise ServiceError(404, "DOCUMENT_NOT_FOUND", "文档不存在。", ident)
                    if document["status"] == "received" or document["index_status"] == "indexing":
                        raise ServiceError(409, "DOCUMENT_BUSY", "文档正在处理或索引，请完成后重试删除。", ident)
                    deleted_at = now()
                    connection.execute(
                        "INSERT INTO document_deletions VALUES(?,'pending',?,?)",
                        (ident, deleted_at, deleted_at),
                    )

                # 已完成的重复请求也要撤下关联上传回执。
                tombstone(connection, ident)
                if intent is not None and intent["state"] == "complete":
                    return "complete"

                # 首次与 pending 重试都撤下同一份文档。FTS 先用块 ID 清理，向量随块删除。
                connection.execute(
                    "DELETE FROM chunks_fts WHERE rowid IN (SELECT chunk_id FROM chunks WHERE document_id=?)",
                    (ident,),
                )
                connection.execute("DELETE FROM chunks WHERE document_id=?", (ident,))
                connection.execute("UPDATE index_metadata SET index_id=? WHERE singleton=1", (uuid4().hex,))
                connection.execute("UPDATE index_metadata SET embedding_spec_json=NULL WHERE NOT EXISTS(SELECT 1 FROM chunks)")
                connection.execute("DELETE FROM pages WHERE document_id=?", (ident,))
                connection.execute("DELETE FROM document_evidence WHERE document_id=?", (ident,))
                connection.execute(
                    "UPDATE documents SET status='failed',text=NULL,metadata_json=NULL,"
                    "source_url=NULL,document_version=NULL,error_code='DELETE_PENDING',"
                    "error_message='删除待完成，请重试删除。',index_status='failed',index_error=NULL,"
                    "updated_at=? WHERE document_id=?",
                    (now(), ident),
                )
        except sqlite3.Error as exc:
            log_failure("delete_prepare", ident, exc)
            raise ServiceError(503, "DELETE_FAILED", "删除未确认完成，请刷新状态后使用相同文档 ID 重试。", ident) from None
        return "pending"

    def _finish_pending_deletion(self, ident: str, purge_traces) -> None:
        # 此时 pending 已阻断来源访问及晚到的 trace。外部清理可在同一 ID 上重复执行。
        try:
            purge_traces(ident)
            unlink_originals(self.root, self._root_identity, self._originals_identity, ident)
            with self.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DELETE FROM documents WHERE document_id=?", (ident,))
                connection.execute(
                    "UPDATE document_deletions SET state='complete',updated_at=? WHERE document_id=?",
                    (now(), ident),
                )
        except Exception as exc:
            log_failure("delete_finish", ident, exc)
            raise ServiceError(503, "DELETE_PENDING", "文档已撤下，但删除尚未全部完成。请使用相同文档 ID 重试删除。", ident) from None
