from __future__ import annotations

import os
import asyncio
import time
import httpx
import logging
from contextlib import suppress, nullcontext
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from anyio import CancelScope, move_on_after, to_thread
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from .documents.records import Store, document_id, log_failure
from .errors import ServiceError
from .safe_paths import ORIGINAL_MEDIA_TYPES, original_suffix
from .model_session import COOKIE, PROVIDERS, ModelSettings, ModelSessionStore
from .retrieval.model_call import ModelClient, cancellable_call
from .answering import answer_question, retrieve_evidence
from .comparison import compare_documents
from .config import MAX_FILE_BYTES, validate_model_proxy
from .retrieval.index import rebuild, status as index_status
from .tracing import QueryTrace, TraceArchive, SAVE_TIMEOUT_SECONDS, log_trace_failure
from .lifecycle import DocumentOperationsMiddleware
from .jobs import JobConflict
from .job_worker import ServiceJobWorker
from .upload_intents import UploadIntents
from .schemas import (
    DocumentDetailResponse,
    DocumentListResponse,
    DocumentResponse,
    LibraryDocument,
    LibraryResponse,
    ManualFindResponse,
    PageResponse,
    SearchResponse,
    AskResponse,
    DeletionResponse,
    DeletionStateResponse,
    CompareResponse,
)


logger = logging.getLogger(__name__)
MULTIPART_OVERHEAD_BYTES = 65536


@asynccontextmanager
async def _bounded_upload_form(request, max_file_bytes, *, max_fields):
    received, over_limit = 0, False

    async def bounded_receive():
        nonlocal received, over_limit
        message = await request.receive()
        if message['type'] == 'http.request':
            received += len(message.get('body', b''))
            if received > max_file_bytes + MULTIPART_OVERHEAD_BYTES:
                over_limit = True
                # Use the parser's own error category so older supported
                # Starlette parsers also close their partial spools.
                raise MultiPartException('Upload body exceeds the configured limit.')
        return message

    form_request = Request(request.scope, receive=bounded_receive)
    try:
        async with form_request.form(max_files=1, max_fields=max_fields, max_part_size=4096) as form:
            yield form
    except HTTPException:
        # Request.form converts parser failures to HTTP 400. Only our own
        # byte-limit flag selects 413; unrelated parse errors keep their mapping.
        if over_limit:
            raise ServiceError(413, 'FILE_TOO_LARGE', '请求内容超过允许大小。') from None
        raise


def _log_query_failure(trace, endpoint, error):
    """Classify an unexpected query failure without copying exception contents."""
    if trace.record['validation'] != 'accepted':
        stage = 'request'
    elif trace.record['generation']['status'] == 'running':
        stage = 'generation'
    elif trace.record['retrieval']['status'] != 'completed':
        stage = 'retrieval'
    else:
        stage = 'response'
    name = type(error).__name__
    if len(name) > 64 or not name.isascii() or not name.isidentifier():
        name = 'Exception'
    operation = {'/ask': 'query_ask', '/compare': 'query_compare'}.get(endpoint, 'query_search')
    logger.error('operation=%s stage=%s trace_id=%s exception_type=%s',
                 operation, stage, trace.ident, name)


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: StrictStr
    document_ids: list[StrictStr] | None = None
    retrieval_mode: Literal["lexical", "dense", "hybrid"] = "lexical"

    @field_validator("question")
    @classmethod
    def check_question(cls, value):
        value = value.strip()
        if not 1 <= len(value) <= 1000:
            raise ValueError("question must contain 1 to 1000 characters")
        return value

    @field_validator("document_ids")
    @classmethod
    def check_ids(cls, values):
        if values is None:
            return None
        if not 1 <= len(values) <= 20:
            raise ValueError("provide 1 to 20 IDs")
        converted = [str(UUID(value)) for value in values]
        if len(set(converted)) != len(converted):
            raise ValueError("duplicate IDs")
        return converted


class SourceAnchor(BaseModel):
    model_config = ConfigDict(extra='forbid')
    turn_id: UUID
    citation_id: int = Field(strict=True, gt=0)


class ManualMatchAnchor(BaseModel):
    model_config = ConfigDict(extra='forbid')
    document_id: UUID
    page_number: int = Field(strict=True, gt=0, le=2**63 - 1)
    start_offset: int = Field(strict=True, ge=0, le=2**63 - 1)
    match: StrictStr = Field(min_length=1, max_length=100)


class AskQuestion(Question):
    generation_strategy: Literal['fixed', 'fixed_retry', 'tools', 'agent'] = 'fixed'
    conversation_id: StrictStr | None = None
    source_anchor: SourceAnchor | ManualMatchAnchor | None = None

    @model_validator(mode='after')
    def check_anchor_mode(self):
        if self.source_anchor is not None and (self.conversation_id is None or self.generation_strategy != 'fixed'):
            raise ValueError('source_anchor requires a fixed conversation')
        if isinstance(self.source_anchor, ManualMatchAnchor) and self.document_ids != [str(self.source_anchor.document_id)]:
            raise ValueError('manual match requires the selected manual as conversation scope')
        return self

    @field_validator('conversation_id')
    @classmethod
    def check_conversation(cls, value):
        return str(UUID(value)) if value is not None else None


class CompareQuestion(Question):
    document_ids: list[StrictStr]

    @field_validator('document_ids')
    @classmethod
    def exactly_two(cls, values):
        if len(values) != 2:
            raise ValueError('choose exactly two distinct documents')
        return values


class ConversationSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    document_ids: list[StrictStr] | None = None
    retrieval_mode: Literal['lexical', 'dense', 'hybrid'] = 'lexical'
    generation_strategy: Literal['fixed', 'fixed_retry', 'tools', 'agent'] = 'fixed'

    @field_validator('document_ids')
    @classmethod
    def check_ids(cls, values):
        return Question.check_ids(values)


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PrepareRetrieval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunking: Literal["fixed900", "token256"] = "fixed900"


class EnqueueIndex(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: StrictStr

    @field_validator('request_id')
    @classmethod
    def check_request_id(cls, value):
        return UUID(value).hex


class DispatchUpload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirm_uncertain: StrictBool

    @field_validator('confirm_uncertain')
    @classmethod
    def require_confirmation(cls, value):
        if value is not True:
            raise ValueError('Explicit confirmation is required')
        return value


def _leased_call(lease, function, arguments):
    try:
        return function(*arguments)
    finally:
        lease.close()


def create_app(data_dir=None, frontend=None, max_file_bytes=MAX_FILE_BYTES, *, trace_dir=None,
               embedding_model_dir=None, embedding_encoder=None, generation_enabled=None,
               model_transport=None, model_sessions=None, model_proxy=None, background_jobs=False,
               durable_imports=False, write_lease_factory=None) -> FastAPI:
    model_proxy = validate_model_proxy(model_proxy)
    if model_proxy is not None and model_transport is not None:
        raise ValueError('Model proxy and custom model transport cannot be used together.')
    if durable_imports and not background_jobs:
        raise ValueError('Durable imports require background jobs')
    if background_jobs and write_lease_factory is not None:
        raise ValueError('Background jobs and an external write lease owner cannot be combined')
    project = Path(__file__).resolve().parent.parent
    store = Store(Path(data_dir or os.getenv("RAG_DATA_DIR", project / "data")))
    worker = ServiceJobWorker(store, durable_imports=durable_imports) if background_jobs else None
    upload_intents = worker.upload_intents if worker is not None else UploadIntents(store)
    frontend = Path(frontend or project / "web" / "index.html")
    if generation_enabled is None:
        generation_enabled = os.getenv("RAG_ENABLE_GENERATION") == "1"
    sessions = model_sessions or ModelSessionStore()
    from .conversations import Conversations, COOKIE as CONVERSATION_COOKIE, context_messages
    conversations = Conversations(store.root, store)
    deletion_tasks = set()
    closing = False

    async def finish_deletions():
        # Native writes cannot be killed safely. Keep their event loop and
        # conversation saver alive until completion, even if shutdown is cancelled.
        # This wait has no hard timeout; forced process exit uses pending recovery.
        if not deletion_tasks:
            return
        pending = asyncio.gather(*deletion_tasks, return_exceptions=True)
        interrupted = None
        with CancelScope(shield=True):
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError as error:
                    interrupted = error
        if interrupted is not None:
            raise interrupted
    traces = TraceArchive(Path(trace_dir) if trace_dir is not None else store.root / "traces",
                          blocked_documents=store.has_deleted_documents)
    if embedding_model_dir is not None and embedding_encoder is not None:
        raise ValueError("Choose one embedding source: directory or encoder")
    encoder = embedding_encoder
    model_state = {"state": "ready" if encoder is not None else "not_configured", "error_code": None}

    async def run_owned(function, *arguments, abandon_on_cancel=False):
        factory = worker.acquire_lease if worker is not None else write_lease_factory
        if factory is None:
            return await to_thread.run_sync(function, *arguments, abandon_on_cancel=abandon_on_cancel)
        # 第一次 await 前取得锁副本，所有权跟随排队中的实际写操作，直到该操作结束。
        # 默认启动器会在事件循环结束后关闭自己的描述符，请求结束不能提前交出写入所有权。
        lease = factory()
        return await to_thread.run_sync(_leased_call, lease, function, arguments,
                                        abandon_on_cancel=abandon_on_cancel)

    def load_embedding():
        nonlocal encoder
        if embedding_model_dir is not None:
            try: 
                from .retrieval.embedding import BGEEmbedder
                encoder = BGEEmbedder(Path(embedding_model_dir))
                model_state.update(state="ready")
            except (ServiceError, ImportError, OSError, ValueError, RuntimeError, MemoryError) as exc:
                # Optional local runtime failure must not disable TF or claim readiness.
                model_state.update(state="unavailable", error_code=getattr(exc, "code", type(exc).__name__))
                logger.error("operation=embedding_initialization exception_type=%s", type(exc).__name__)

    def require_encoder():
        if encoder is None:
            code = "EMBEDDING_NOT_CONFIGURED" if model_state["state"] == "not_configured" else "EMBEDDING_UNAVAILABLE"
            raise ServiceError(503, code, "本地向量模型未配置或加载失败；请检查启动配置。词法检索仍可用。")

    @asynccontextmanager
    async def lifespan(app):
        nonlocal closing
        closing = False
        # Optional job mode takes ownership before Store.initialize can recover
        # received uploads. The synchronous exit joins the actual worker thread.
        with worker if worker is not None else nullcontext():
            if worker is not None:
                # Startup serves no requests. Keep these steps synchronous so
                # cancelling an async wrapper cannot abandon a live initializer
                # and release its process ownership prematurely.
                store.initialize()
                recover_deletions()
                load_embedding()
                # Deliver cancellation queued during initialization before SQLite opens its thread.
                await asyncio.sleep(0)
            else:
                await run_owned(store.initialize)
                # No main write transaction is held while acquiring the archive gate.
                # At most 100 accepted pending deletions, paged, one attempt each.
                await run_owned(recover_deletions)
                await run_owned(load_embedding)
            async def expire_sessions():
                while True:
                    await asyncio.sleep(30)
                    sessions.purge()
            async with conversations.open(), httpx.AsyncClient(transport=model_transport, proxy=model_proxy, verify=True,
                                         trust_env=False, follow_redirects=False) as client:
                # Check saved history before the index worker can acquire the document gate.
                if worker is not None:
                    worker.start()
                app.state.model_client = ModelClient(client)
                expiry = asyncio.create_task(expire_sessions())
                try:
                    yield
                finally:
                    closing = True
                    try:
                        await finish_deletions()
                    finally:
                        sessions.close()
                        expiry.cancel()
                        with suppress(asyncio.CancelledError):
                            await expiry

    def recover_deletions():
        after, attempted = "", 0
        while attempted < 100:
            pending = store.pending_deletions(after, min(20, 100 - attempted))
            if not pending:
                break
            for ident in pending:
                after = ident
                attempted += 1
                try:
                    store.delete(ident, traces.purge_document)
                except ServiceError as exc:
                    log_failure("delete_recovery", ident, exc)

    app = FastAPI(title="知援本地文档证据服务", lifespan=lifespan)
    app.state.store = store
    app.state.generation_enabled = bool(generation_enabled)
    app.state.model_sessions = sessions
    app.state.conversations = conversations
    app.state.traces = traces
    app.state.job_worker = worker
    app.state.upload_intents = upload_intents
    # 注册后的请求顺序是 query_trace → local_requests → 文档响应门禁 → 路由。
    # 查询归档在门禁外可能晚到，必须另查删除记录；门禁仍持有到响应体结束。
    app.add_middleware(DocumentOperationsMiddleware, gate=store.gate)

    def fail_query(request, code):
        trace = getattr(request.state, "query_trace", None)
        if trace is not None:
            trace.fail(code)
            if code == "GENERATION_NOT_CONFIGURED":
                trace.record["generation"].update(status="not_configured", execution_kind="not_called")

    @app.exception_handler(ServiceError)
    async def service_error(request, exc):
        fail_query(request, exc.code)
        body = exc.body()
        if hasattr(exc, 'agent_state'):
            body['agent'] = exc.agent_state
        return JSONResponse(body, status_code=exc.http_status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        fail_query(request, "INVALID_REQUEST")
        return JSONResponse(ServiceError(422, "INVALID_REQUEST", "请求字段、类型或范围不符合约定。").body(), status_code=422)

    @app.exception_handler(sqlite3.Error)
    async def database_error(request, exc):
        fail_query(request, "PERSIST_FAILED")
        return JSONResponse(ServiceError(503, "PERSIST_FAILED", "数据库暂时不可用，请稍后手动重试。").body(), status_code=503)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        status = 422 if exc.status_code == 400 else exc.status_code
        return JSONResponse(ServiceError(status, "INVALID_REQUEST" if status < 500 else "INTERNAL_ERROR", "请求地址、格式或方法不符合约定。").body(), status_code=status)

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        # 全局 handler 只给安全响应；不能替代 query_trace/探针阻止原异常进入服务器日志。
        fail_query(request, "INTERNAL_ERROR")
        return JSONResponse(ServiceError(500, "INTERNAL_ERROR", "服务内部错误，请保留操作信息后重试。").body(), status_code=500)

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        host = request.url.hostname
        if host not in ("127.0.0.1", "localhost", "::1", "testserver"):
            return JSONResponse(ServiceError(403, "LOCAL_ONLY", "此服务只接受本机访问。").body(), status_code=403)
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            return JSONResponse(ServiceError(403, "ORIGIN_NOT_ALLOWED", "请从本地服务地址打开页面。").body(), status_code=403)
        if request.method in ("POST", "DELETE"):
            expected = "multipart/form-data" if request.url.path in ("/documents", "/document-imports") else "application/json"
            # Index endpoint has an empty JSON body; clients send {}.
            if request.headers.get("content-type", "").split(";")[0].strip().lower() != expected:
                return JSONResponse(ServiceError(415, "UNSUPPORTED_MEDIA_TYPE", f"该接口需要 {expected}。").body(), status_code=415)
            length = request.headers.get("content-length")
            limit = max_file_bytes + MULTIPART_OVERHEAD_BYTES if expected == "multipart/form-data" else 32768
            if length and length.isdigit() and int(length) > limit:
                code = "FILE_TOO_LARGE" if expected == "multipart/form-data" else "INVALID_REQUEST"
                return JSONResponse(ServiceError(413, code, "请求内容超过允许大小。").body(), status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.middleware("http")
    async def query_trace(request: Request, call_next):
        if request.method != "POST" or request.url.path not in ("/search", "/ask", "/compare"):
            return await call_next(request)
        trace = QueryTrace(request.url.path)
        request.state.query_trace = trace
        try:
            response = await call_next(request)
        except Exception as error:
            # Preserve the generic response; classify only safe fields before fail changes stages.
            _log_query_failure(trace, request.url.path, error)
            trace.fail("INTERNAL_ERROR")
            response = JSONResponse(ServiceError(500, "INTERNAL_ERROR", "服务内部错误，请保留操作信息后重试。").body(), status_code=500)
        record = trace.finish(response.status_code)
        status = "unconfirmed"
        try:
            with move_on_after(SAVE_TIMEOUT_SECONDS):
                await run_owned(traces.save, record, abandon_on_cancel=True)
                status = "stored"
        except Exception as exc:
            log_trace_failure(trace.ident, exc)
        response.headers["X-Trace-ID"] = trace.ident
        # Unconfirmed is explicit: a timed-out write may complete later.
        response.headers["X-Trace-Status"] = status
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # 仅公开前端资源目录；文档原件仍由受控的文档接口提供。
    assets = frontend.parent / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/", include_in_schema=False)
    def index_page():
        if not frontend.is_file():
            raise ServiceError(503, "FRONTEND_UNAVAILABLE", "未找到前端页面，请按本地启动说明检查安装。")
        return FileResponse(frontend, media_type="text/html")

    @app.get("/health")
    def health():
        with store.connection() as c:
            count = c.execute("SELECT count(*) FROM documents WHERE status='parsed' AND index_status='ready'").fetchone()[0]
            counts = c.execute("SELECT count(*),sum(status='failed'),sum(status='parsed' AND index_status!='ready') FROM documents").fetchone()
            pending_deletions = c.execute("SELECT count(*) FROM document_deletions WHERE state='pending'").fetchone()[0]
            retrieval = {"type": "sqlite_fts5_bm25", "ready_documents": count}
        return {"status": "ok", "retrieval": retrieval,
                "documents": {"total": counts[0], "failed": counts[1] or 0, "pending_index": counts[2] or 0},
                "generation": {"configured": False, "enabled": app.state.generation_enabled},
                "deletion": {"supported": True, "pending": pending_deletions},
                "max_file_bytes": max_file_bytes,
                "jobs": {"enabled": worker is not None, "durable_imports": bool(durable_imports),
                         "upload_receipts_available": upload_intents.available(),
                         **(worker.status() if worker is not None else {})}}

    def require_jobs():
        if worker is None:
            raise ServiceError(503, 'JOBS_DISABLED', '持久后台索引未启用；当前可使用同步索引。')
        return worker.queue

    def http_job(ident):
        queue = require_jobs()
        try:
            ident = UUID(ident).hex
        except (ValueError, TypeError, AttributeError):
            raise ServiceError(422, 'INVALID_REQUEST', '任务 ID 必须是 UUID。') from None
        try:
            job = queue.get(ident)
        except JobConflict:
            raise ServiceError(404, 'JOB_NOT_FOUND', '未找到该后台索引任务。') from None
        if job['origin'] != 'http':
            raise ServiceError(404, 'JOB_NOT_FOUND', '未找到该后台索引任务。')
        return job

    @app.get('/jobs')
    def list_jobs(request: Request, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), newest_first: bool = False):
        if set(request.query_params) - {'limit', 'offset', 'newest_first'}:
            raise ServiceError(422, 'INVALID_REQUEST', '包含不支持的任务列表参数。')
        queue = require_jobs()
        return {'items': queue.list(limit=limit, offset=offset, origin='http', newest_first=newest_first), 'worker': worker.status()}

    @app.get('/jobs/{ident}')
    def get_job(ident: str):
        return http_job(ident)

    @app.post('/jobs/{ident}/cancel')
    async def cancel_job(ident: str, body: EmptyBody):
        job = await run_in_threadpool(http_job, ident)
        try:
            return await run_owned(worker.queue.cancel, job['job_id'])
        except JobConflict:
            raise ServiceError(409, 'JOB_CONFLICT', '仅可取消尚未领取的任务。原件将保留。') from None

    @app.post('/jobs/{ident}/retry')
    async def retry_job(ident: str, body: EmptyBody):
        job = await run_in_threadpool(http_job, ident)
        if worker.status()['state'] == 'failed':
            raise ServiceError(503, 'JOB_WORKER_UNAVAILABLE', '后台处理已停止，请重启本地服务后核对任务。')
        try:
            result = await run_owned(worker.queue.retry, job['job_id'])
        except JobConflict:
            raise ServiceError(409, 'JOB_CONFLICT', '仅可重试未耗尽次数的失败或中断任务。') from None
        worker.notify()
        return result

    @app.get("/retrieval/status")
    def retrieval_status():
        result = index_status(store, encoder=encoder)
        result.update(default_mode="lexical", model=dict(model_state))
        if encoder is None:
            result["vector"] = {"state": "model_" + model_state["state"],
                                "error_code": model_state["error_code"]}
        return result

    @app.post("/retrieval/index")
    async def prepare_retrieval(body: PrepareRetrieval):
        return await run_owned(prepare_retrieval_now, body)

    def prepare_retrieval_now(body):
        require_encoder()
        try:
            splitter = None
            if body.chunking == "token256":
                from .retrieval.splitting import RecursivePageSplitter
                splitter = RecursivePageSplitter(project / "evaluation/assets/bge-tokenizer.json")
            return rebuild(store, encoder=encoder, splitter=splitter)
        except (sqlite3.Error, OSError, ImportError, ValueError, RuntimeError, MemoryError) as exc:
            logger.error("operation=retrieval_rebuild exception_type=%s", type(exc).__name__)
            raise ServiceError(503, "RETRIEVAL_BUILD_FAILED", "索引重建失败，请检查本地日志后手动重试。") from exc

    def upload_request_id(value):
        try:
            return UUID(value).hex
        except (ValueError, TypeError, AttributeError):
            raise ServiceError(422, "INVALID_REQUEST", "上传请求 ID 必须是 UUID。") from None

    async def upload_fields(request: Request, *, with_request_id=False):
        allowed = {"file", "source_url", "document_version"}
        if with_request_id:
            allowed.add("request_id")
        # 在表单解析写临时文件前限制实际接收字节；退出上下文时关闭已解析的上传文件。
        async with _bounded_upload_form(request, max_file_bytes, max_fields=3 if with_request_id else 2) as form:
            if set(form) - allowed or len(form.getlist("file")) != 1:
                raise ServiceError(422, "INVALID_REQUEST", "请提供一个 file 文件，可选来源地址与版本。")
            file = form.get("file")
            if not isinstance(file, UploadFile):
                raise ServiceError(422, "INVALID_REQUEST", "file 必须是上传文件。")
            filename = (file.filename or "").replace("\\", "/").split("/")[-1]
            filename = "".join(char for char in filename if ord(char) >= 32).strip()
            if not filename or len(filename) > 250:
                raise ServiceError(422, "INVALID_REQUEST", "文件名为空或过长。")
            # Office 客户端也可能上报通用 MIME。用白名单扩展名选择解析器，由解析器核实实际内容。
            if original_suffix(filename) is None:
                raise ServiceError(415, "UNSUPPORTED_FILE", "支持上传 PDF 和 DOCX 文件。")
            provenance = {}
            for name, limit in (("source_url", 2048), ("document_version", 100)):
                value = form.get(name, "")
                if not isinstance(value, str) or len(form.getlist(name)) > 1 or len(value.strip()) > limit:
                    raise ServiceError(422, "INVALID_REQUEST", "来源或版本字段格式不正确。")
                provenance[name] = value.strip() or None
            if provenance["source_url"]:
                try:
                    parsed = urlparse(provenance["source_url"])
                    invalid_url = parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
                except ValueError:
                    invalid_url = True
                if invalid_url:
                    raise ServiceError(422, "INVALID_REQUEST", "来源地址应为不含账号密码的 http/https 地址。")
            request_id = None
            if with_request_id:
                value = form.get("request_id")
                if not isinstance(value, str) or len(form.getlist("request_id")) != 1:
                    raise ServiceError(422, "INVALID_REQUEST", "请提供唯一的上传请求 UUID。")
                request_id = upload_request_id(value)
            body = bytearray()
            while piece := await file.read(65536):
                body.extend(piece)
                if len(body) > max_file_bytes:
                    raise ServiceError(413, "FILE_TOO_LARGE", "文件超过当前 10 MiB 上限。")
            return bytes(body), filename, provenance["source_url"], provenance["document_version"], request_id

    @app.post("/documents", status_code=201, response_model=DocumentResponse)
    async def upload(request: Request):
        content, filename, source_url, version, _ = await upload_fields(request)
        return await run_owned(store.ingest, content, filename, source_url, version)

    def require_durable_imports():
        if not durable_imports or worker is None:
            raise ServiceError(503, 'JOBS_DISABLED', '持久上传索引未启用；当前可使用原上传入口。')
        if worker.status()['state'] == 'failed':
            raise ServiceError(503, 'JOB_WORKER_UNAVAILABLE', '后台处理已停止，请重启服务后核对上传请求。')
        return worker

    @app.post('/document-imports', status_code=202)
    async def import_document(request: Request):
        arguments = await upload_fields(request, with_request_id=True)
        # 响应丢失后先只读核对原回执；持久模式关闭或服务停止接收新写入时也可查询。
        receipt = await run_in_threadpool(upload_intents.replay, *arguments)
        if receipt is not None:
            return receipt
        owner = require_durable_imports()
        lease = owner.acquire_lease()
        # 锁副本交给解析线程的 finally 释放；请求取消不能让仍在解析的线程失去所有权。
        return await run_in_threadpool(upload_intents.ingest, *arguments, lease=lease)

    @app.get('/upload-requests')
    def list_upload_requests(request: Request, limit: int = Query(20, ge=1, le=100),
                             offset: int = Query(0, ge=0), newest_first: bool = False):
        if set(request.query_params) - {'limit', 'offset', 'newest_first'}:
            raise ServiceError(422, 'INVALID_REQUEST', '包含不支持的上传请求列表参数。')
        return upload_intents.list(limit=limit, offset=offset, newest_first=newest_first)

    @app.get('/upload-requests/{request_id}')
    def get_upload_request(request_id: str):
        return upload_intents.get(upload_request_id(request_id))

    @app.post('/upload-requests/{request_id}/dispatch')
    async def dispatch_upload_request(request_id: str, body: DispatchUpload):
        request_id = upload_request_id(request_id)
        owner = require_durable_imports()
        lease = owner.acquire_lease()
        return await run_in_threadpool(upload_intents.dispatch, request_id,
                                      confirmed_uncertainty=body.confirm_uncertain, lease=lease)

    @app.get("/library", response_model=LibraryResponse)
    def library(request: Request, q: str = Query("", max_length=200),
                limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=2**63 - 1)):
        if set(request.query_params) - {"q", "limit", "offset"}:
            raise ServiceError(422, "INVALID_REQUEST", "包含不支持的目录参数。")
        return store.library(q.strip(), limit, offset)

    @app.get("/library/{ident}", response_model=LibraryDocument)
    def library_document(ident: str):
        return store.library_document(ident)

    @app.get("/library/{ident}/find", response_model=ManualFindResponse)
    def find_in_manual(ident: str, request: Request, q: str = Query(min_length=1, max_length=100),
                       after_page: int = Query(0, ge=0, le=2**63 - 1), limit: int = Query(10, ge=1, le=30)):
        if set(request.query_params) - {"q", "after_page", "limit"}:
            raise ServiceError(422, "INVALID_REQUEST", "包含不支持的查页参数。")
        phrase = q.strip()
        if not phrase or "\x00" in phrase:
            raise ServiceError(422, "INVALID_REQUEST", "请输入要在手册中查找的原词或短语。")
        return store.find_in_manual(ident, phrase, after_page, limit)

    @app.get("/documents", response_model=DocumentListResponse)
    def documents(request: Request, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), status: Literal["received", "parsed", "needs_review", "failed"] | None = None):
        if set(request.query_params) - {"limit", "offset", "status"}:
            raise ServiceError(422, "INVALID_REQUEST", "包含不支持的列表参数。")
        return store.list(limit, offset, status)

    @app.get("/documents/{ident}", response_model=DocumentDetailResponse)
    def detail(ident: str):
        return store.get(document_id(ident))

    @app.delete("/documents/{ident}", response_model=DeletionResponse)
    async def delete_document(ident: str, body: EmptyBody):
        if document_id(ident) != ident:
            raise ServiceError(422, "INVALID_REQUEST", "文档 ID 必须是规范 UUID。")
        loop = asyncio.get_running_loop()
        def purge_history(document):
            traces.purge_document(document)
            # Store.delete holds the existing exclusive document gate while this
            # callback purges history. Failure preserves its pending-delete state.
            asyncio.run_coroutine_threadsafe(conversations.purge_document(document), loop).result()
        if closing:
            raise ServiceError(503, 'SERVICE_STOPPING', '本地服务正在停止，不能开始新的删除操作。')
        # Request cancellation abandons only the response, never this owned write.
        task = asyncio.create_task(run_owned(store.delete, ident, purge_history))
        deletion_tasks.add(task)
        def finished(completed):
            deletion_tasks.discard(completed)
            if not completed.cancelled():
                error = completed.exception()
                if error is not None:
                    log_failure('delete_request_finish', ident, error)
        task.add_done_callback(finished)
        return await asyncio.shield(task)

    @app.get("/document-deletions/{ident}", response_model=DeletionStateResponse)
    def deletion_state(ident: str):
        if document_id(ident) != ident:
            raise ServiceError(422, "INVALID_REQUEST", "文档 ID 必须是规范 UUID。")
        return store.deletion_status(ident)

    @app.get("/documents/{ident}/pages/{page_number}", response_model=PageResponse)
    def page(ident: str, page_number: int):
        if page_number < 1:
            raise ServiceError(422, "INVALID_REQUEST", "来源位置序号从 1 开始。")
        return store.page(document_id(ident), page_number)

    @app.get("/documents/{ident}/file")
    def original(ident: str):
        ident = document_id(ident)
        doc = store.get(ident, include_text=False)
        if doc["status"] not in ("parsed", "needs_review"):
            raise ServiceError(409, "DOCUMENT_NOT_PARSED", "文档尚未完成解析。", ident)
        filename = doc["summary"]["original_filename"]
        # The parser that saved the original determines its type, including historical PDFs.
        suffix = "." + doc["metadata"]["source_format"]
        if suffix not in ORIGINAL_MEDIA_TYPES:
            raise ServiceError(404, "ORIGINAL_NOT_FOUND", "原件格式无法确认。", ident)
        path = store.originals / (ident + suffix)
        if not path.is_file():
            raise ServiceError(404, "ORIGINAL_NOT_FOUND", "原件不可用。", ident)
        return FileResponse(path, media_type=ORIGINAL_MEDIA_TYPES[suffix], filename=filename,
                            content_disposition_type="inline" if suffix == ".pdf" else "attachment")

    @app.post("/documents/{ident}/index", response_model=DocumentResponse)
    async def build_index(ident: str, body: EmptyBody):
        ident = document_id(ident)
        return await run_owned(build_index_now, ident)

    def build_index_now(ident):
        rebuild(store, [ident])
        return store.get(ident, include_text=False)

    @app.post('/documents/{ident}/index-jobs', status_code=202)
    async def enqueue_index(ident: str, body: EnqueueIndex):
        queue = require_jobs()
        ident = document_id(ident)
        # A repeated request must recover its original outcome even if its
        # source was subsequently deleted. New requests validate the source.
        try:
            previous = await run_in_threadpool(queue.replay_http, ident, body.request_id)
        except JobConflict:
            raise ServiceError(409, 'JOB_CONFLICT', '此请求 ID 已用于其他任务参数。', ident) from None
        if previous is not None:
            return previous
        if worker.status()['state'] == 'failed':
            raise ServiceError(503, 'JOB_WORKER_UNAVAILABLE', '后台处理已停止，请重启本地服务后核对任务。')
        return await run_owned(enqueue_index_now, ident, body.request_id)

    def enqueue_index_now(ident, request_id):
        document = store.get(ident, include_text=False)
        if document['status'] != 'parsed':
            raise ServiceError(409, 'DOCUMENT_NOT_PARSED', '请先完成文档解析。', ident)
        try:
            job = worker.queue.enqueue([ident], request_id=request_id)
        except JobConflict:
            raise ServiceError(409, 'JOB_CONFLICT', '此请求 ID 已用于其他任务参数。', ident) from None
        worker.notify()
        return job

    def require_generation():
        if not app.state.generation_enabled:
            raise ServiceError(503, "GENERATION_NOT_CONFIGURED", "生成总开关尚未启用；保存配置不会打开它。")

    @app.get("/model-session")
    async def model_session_status(request: Request):
        return {**sessions.get(request.cookies.get(COOKIE)), "providers": PROVIDERS,
                "generation_enabled": app.state.generation_enabled}

    @app.post("/model-session")
    async def save_model_session(body: ModelSettings, request: Request):
        sid, summary = sessions.save(request.cookies.get(COOKIE), request.headers.get("X-Model-Revision"), body)
        response = JSONResponse(summary)
        response.set_cookie(COOKIE, sid, httponly=True, samesite="strict", secure=request.url.scheme == "https", path="/")
        return response

    @app.delete("/model-session")
    async def clear_model_session(body: EmptyBody, request: Request):
        summary = sessions.clear(request.cookies.get(COOKIE), request.headers.get("X-Model-Revision"))
        response = JSONResponse(summary)
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")
        return response

    @app.post("/model-session/check")
    async def check_model_session(body: EmptyBody, request: Request):
        require_generation()
        sid = request.cookies.get(COOKIE)
        config, cancel = sessions.acquire(sid, request.headers.get("X-Model-Revision"))
        verified = False
        try:
            # 固定公开探针不读取知识库，也不用排障 SYSTEM 或 JSON 解析器。
            result = await cancellable_call(app.state.model_client.call(
                [{"role": "user", "content": "Reply with exactly OK."}], "text", config,
                time.monotonic() + min(config.timeout_seconds, 60)), cancel, request.is_disconnected)
            if result.content.strip() != "OK":
                raise ServiceError(502, "GENERATION_INVALID_OUTPUT", "探针未返回约定文本；不标记为已验证。")
            verified = True
        except ServiceError:
            raise
        except Exception as error:
            # 探针没有 query trace 中间件兜底，必须在 HTTP 边界阻止原异常到达服务器日志。
            # 只记录定位所需的固定操作/错误码和异常类型，不附带消息、请求头或 traceback。
            logger.error("operation=model_probe error_code=INTERNAL_ERROR exception_type=%s", type(error).__name__)
            raise ServiceError(500, "INTERNAL_ERROR", "服务内部错误，请保留操作信息后重试。") from None
        finally:
            sessions.release(sid, config, verified=verified)
        return {**sessions.get(sid), "probe": result.metadata}

    def bind_query(body: Question, request: Request):
        # HTTP 层负责已验证输入、可用模式和 trace 关联；用例不读取 Request。
        trace = request.state.query_trace
        trace.bind(body.question, body.document_ids)
        trace.record["retrieval"]["requested_mode"] = body.retrieval_mode
        if body.retrieval_mode != "lexical":
            require_encoder()
        return trace

    @app.post("/search", response_model=SearchResponse)
    async def search(body: Question, request: Request):
        return await retrieve_evidence(
            body.question, body.document_ids, mode=body.retrieval_mode,
            store=store, encoder=encoder, trace=bind_query(body, request),
        )

    @app.post("/ask", response_model=AskResponse)
    async def ask(body: AskQuestion, request: Request):
        if body.conversation_id and sessions.contains_credential(body.question):
            raise ServiceError(422, 'CREDENTIAL_IN_QUESTION', '问题中含有当前模型凭据，请移除后再提交。')
        trace = bind_query(body, request)
        async def answer(history=None, anchor_citation=None):
            return await answer_question(
                body.question, body.document_ids, mode=body.retrieval_mode,
                store=store, encoder=encoder, trace=trace,
                sessions=sessions, session_id=request.cookies.get(COOKIE),
                expected_revision=request.headers.get("X-Model-Revision"),
                model_client=app.state.model_client,
                generation_enabled=app.state.generation_enabled,
                generation_strategy=body.generation_strategy,
                conversation_messages=history, anchor_citation=anchor_citation,
                is_disconnected=request.is_disconnected,
            )
        if body.conversation_id is None:
            return await answer()
        owner = conversation_owner(request)
        settings = {key: getattr(body, key) for key in ('document_ids', 'retrieval_mode', 'generation_strategy')}
        # 从读取历史到追加结果始终占用同一会话，防止并发请求各自基于旧历史生成分叉。
        async with conversations.turn(owner, body.conversation_id, settings) as record:
            anchor = body.source_anchor
            citation = None
            if isinstance(anchor, ManualMatchAnchor):
                citation = await run_in_threadpool(store.citation_for_match, str(anchor.document_id),
                                                   anchor.page_number, anchor.start_offset, anchor.match)
            elif anchor is not None:
                # turn() 已在同一会话锁内复核来源；只从该轮恢复引文，不接受浏览器传来的原文。
                citation = conversations.find_citation(record, str(anchor.turn_id), anchor.citation_id)
                if citation is None:
                    raise ServiceError(409, 'SOURCE_ANCHOR_UNAVAILABLE', '所选原文已失效或不在当前对话中，请重新选择。')
            try:
                result = await answer(context_messages(record['turns']), citation)
            except ServiceError as error:
                await conversations.append(owner, record, body.question, error_code=error.code, agent=getattr(error, 'agent_state', None))
                raise
            except Exception:
                await conversations.append(owner, record, body.question, error_code='INTERNAL_ERROR')
                raise
            await conversations.append(owner, record, body.question, result=result,
                                       source_refs=trace.record['generation'].get('sent_evidence', []),
                                       source_anchor=anchor.model_dump(mode='json') if anchor else None)
            return result

    @app.post('/compare', response_model=CompareResponse)
    async def compare(body: CompareQuestion, request: Request):
        if sessions.contains_credential(body.question):
            raise ServiceError(422, 'CREDENTIAL_IN_QUESTION', '问题中含有当前模型凭据，请移除后再提交。')
        return await compare_documents(
            body.question, body.document_ids, mode=body.retrieval_mode, store=store,
            encoder=encoder, trace=bind_query(body, request), sessions=sessions,
            session_id=request.cookies.get(COOKIE), expected_revision=request.headers.get('X-Model-Revision'),
            model_client=app.state.model_client, generation_enabled=app.state.generation_enabled,
            is_disconnected=request.is_disconnected,
        )

    def conversation_owner(request):
        value = request.cookies.get(CONVERSATION_COOKIE)
        try:
            return str(UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise ServiceError(404, 'CONVERSATION_NOT_FOUND', '当前浏览器没有此对话。') from None

    @app.get('/conversations')
    async def list_conversations(request: Request):
        try:
            owner = conversation_owner(request)
        except ServiceError:
            owner = str(uuid4())
        response = JSONResponse({'conversations': await conversations.list(owner)})
        response.set_cookie(CONVERSATION_COOKIE, owner, httponly=True, samesite='strict',
                            secure=request.url.scheme == 'https', max_age=31536000, path='/')
        return response

    @app.post('/conversations')
    async def create_conversation(body: ConversationSettings, request: Request):
        return await conversations.create(conversation_owner(request), body.model_dump())

    @app.get('/conversations/{conversation_id}')
    async def get_conversation(conversation_id: str, request: Request):
        return await conversations.get(conversation_owner(request), conversation_id)

    @app.delete('/conversations/{conversation_id}')
    async def delete_conversation(conversation_id: str, body: EmptyBody, request: Request):
        await conversations.delete(conversation_owner(request), conversation_id)
        return {'deleted': True}

    def trace_id(value: str) -> str:
        try:
            converted = str(UUID(value))
            if converted != value:
                raise ValueError
            return converted
        except ValueError:
            raise ServiceError(422, "INVALID_REQUEST", "trace_id 必须是规范 UUID。") from None

    def read_trace(value: str) -> str:
        ident = trace_id(value)
        try:
            content = traces.read(ident)
        except (OSError, sqlite3.Error, ValueError):
            raise ServiceError(503, "TRACE_UNAVAILABLE", "本地轨迹存储暂时不可用；不表示原查询失败。") from None
        if content is None:
            raise ServiceError(404, "TRACE_NOT_FOUND", "轨迹不存在、已清理或保存尚未确认。")
        return content

    @app.get("/query-traces/{ident}")
    def inspect_trace(ident: str):
        return Response(read_trace(ident), media_type="application/json")

    @app.get("/query-traces/{ident}/export")
    def export_trace(ident: str):
        content = read_trace(ident)
        return Response(content + "\n", media_type="application/x-ndjson",
                        headers={"Content-Disposition": f'attachment; filename="query-trace-{ident}.jsonl"'})

    @app.delete("/query-traces/{ident}")
    async def delete_trace(ident: str, body: EmptyBody):
        ident = trace_id(ident)
        try:
            deleted = await run_owned(traces.delete, ident)
        except (OSError, sqlite3.Error):
            raise ServiceError(503, "TRACE_UNAVAILABLE", "本地轨迹暂时无法清理。") from None
        if not deleted:
            raise ServiceError(404, "TRACE_NOT_FOUND", "轨迹不存在或已清理。")
        return {"trace_id": ident, "deleted": True}

    return app
