"""Coordinate receipt, original storage, parsing and parse-result publication."""
from __future__ import annotations

from collections import Counter
import logging
import os
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pypdf.errors import DependencyError, PdfReadError

from ..errors import ServiceError
from . import parsing
from .formats import SUPPORTED_FORMATS_MESSAGE, original_suffix

if TYPE_CHECKING:
    from .records import Store

# Preserve the logger category consumed by existing diagnostics.
logger = logging.getLogger("rag_app.documents.records")


def log_failure(operation: str, ident: str, exc: Exception) -> None:
    """Log diagnostic context without document contents or exception messages.

    Parser/OS exceptions may embed private text or paths, so deliberately record
    only the operation, generated document ID and exception class.
    """
    logger.error("operation=%s document_id=%s exception_type=%s",
                 operation, ident, type(exc).__name__)


def _save_original(originals: Path, content: bytes, ident: str, suffix: str) -> Path:
    partial_path = originals / (ident + ".part")
    original_path = originals / (ident + suffix)
    try:
        with partial_path.open("xb") as stream:
            stream.write(content)
        # 独占创建和硬链接都拒绝覆盖已有原件。
        os.link(partial_path, original_path)
        partial_path.unlink()
    except OSError as exc:
        log_failure("ingest_save_original", ident, exc)
        raise ServiceError(500, "SAVE_FAILED", "原文件保存失败。", ident) from None
    return original_path


def _parse_original(original_path: Path, ident: str, suffix: str):
    try:
        parsed = parsing.parse_document(original_path, suffix)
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


def _record_upload_failure(store, ident, exc, intent):
    if not isinstance(exc, ServiceError):
        log_failure("ingest", ident, exc)
    # 已明确分类的业务错误原样保留；存储错误和意外错误分别给出可定位的失败原因。
    if isinstance(exc, ServiceError):
        error = exc
    elif isinstance(exc, sqlite3.Error):
        error = ServiceError(503, "PERSIST_FAILED", "正文持久化失败。", ident)
    else:
        error = ServiceError(500, "INTERNAL_ERROR", "文档处理失败。", ident)
    error.message += store._cleanup_failed_upload(ident)
    try:
        store._persist_upload_failure(ident, error, intent)
    except sqlite3.Error as exc:
        log_failure("ingest_persist_failure", ident, exc)
        error.message += " 失败状态暂时无法保存，请按 ID 查询确认；修复存储故障后停止服务并通过单进程启动器重启恢复。"
    return error


def ingest_document(
    store: Store, content: bytes, filename: str, source_url: str | None = None,
    version: str | None = None, *, intent=None,
) -> dict[str, Any]:
    """留下接收记录，保存并解析原件，再一次提交页、来源和解析终态。"""
    suffix = original_suffix(filename)
    if suffix is None:
        raise ServiceError(415, "UNSUPPORTED_FILE", SUPPORTED_FORMATS_MESSAGE)
    ident = intent.document_id if intent is not None else str(uuid4())
    if intent is None:
        try:
            store._receive_upload(ident, filename, len(content), source_url, version)
        except sqlite3.Error as exc:
            log_failure("ingest_create_record", ident, exc)
            raise ServiceError(503, "PERSIST_FAILED", "无法创建文档记录，请稍后重试。", ident) from None

    try:
        path = _save_original(store.originals, content, ident, suffix)
        parsed, metadata = _parse_original(path, ident, suffix)
    except Exception as exc:
        raise _record_upload_failure(store, ident, exc, intent) from None

    status = "parsed" if parsed.text else "needs_review"
    revision_id = None
    try:
        with store.connection() as connection:
            revision_id = store._write_parsed_document(connection, ident, content, parsed, metadata, status)
            if intent is not None:
                # 解析结果与待投递回执共用本事务，任务入队由提交后的发布流程负责。
                intent.store_parse_result(connection, status, revision_id)
    except Exception as exc:
        # 数据库可能已提交；独立读取能够确认回滚后，才允许清理原件。
        if intent is None:
            result = store._ordinary_parse_result_after_error(ident, status, revision_id, len(parsed.pages))
            if result is not None:
                return result
        elif intent.committed():
            return store.get(ident, include_text=False)
        raise _record_upload_failure(store, ident, exc, intent) from None

    # 此时解析已提交；只读结果失败不应触发原件清理或把成功记录改为失败。
    try:
        return store.get(ident, include_text=False)
    except sqlite3.Error as exc:
        log_failure("ingest_read_result", ident, exc)
        raise ServiceError(503, "PERSIST_FAILED", "结果读取失败，请使用文档 ID 查询确认。", ident) from None
