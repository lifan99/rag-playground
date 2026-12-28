"""Local health UI and API. No document, model-management or debug routes."""
import asyncio
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
import time
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..config import validate_model_proxy
from ..conversations import Conversations, context_messages
from ..errors import ServiceError
from ..model_session import ModelConfig, ModelSettings, validated_config
from ..retrieval.model_call import ModelClient
from .agent import answer
from .catalog import MANIFEST, prepare

WEB = Path(__file__).resolve().parents[2] / "web" / "health"
COOKIE = "local_health_owner"
LOCAL_ENDPOINT = "http://127.0.0.1:11434"
LOCAL_MODEL = "qwen3.5:4b"
SETTINGS = {"generation_strategy": "agent", "retrieval_mode": "lexical", "document_ids": None}


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    question: str = Field(min_length=1, max_length=1000)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=36)


def deepseek(key: str | None) -> ModelConfig | None:
    if not key:
        return None
    return validated_config(ModelSettings(
        provider_id="deepseek", protocol="openai", model="deepseek-flash",
        endpoint="https://api.deepseek.com", api_key=key, thinking="enabled",
        max_output_tokens=4096, context_window=49152,
    ), None)


def local_model() -> ModelConfig:
    """Use an installed, on-device model. Never forward a provider key or proxy."""
    return validated_config(ModelSettings(
        provider_id="ollama", protocol="ollama", model=LOCAL_MODEL,
        endpoint=LOCAL_ENDPOINT, max_output_tokens=4096, context_window=49152,
    ), None)


def data_root(data_dir: Path, *, local: bool) -> Path:
    # A later start with an external service must not pick up local-only history.
    return data_dir / ("medical-local-v1" if local else "medical-v1")


def public_chat(record):
    turns = [{name: turn.get(name) for name in ("id", "question", "created", "status", "result", "error_code")}
             for turn in record["turns"]]
    return {**{key: record[key] for key in ("id", "title", "updated")}, "turns": turns}


def failure(status, code, message, *, asking=False):
    error = {"code": code, "message": message}
    if asking and status >= 500:
        error["emergency_notice"] = "如遇急症，请立即联系当地急救服务，不要等待重试。"
    return JSONResponse({"error": error}, status_code=status)


def create_app(data_dir: Path, *, config: ModelConfig | None = None, model_proxy=None,
               manifest: Path = MANIFEST, transport=None, embedding_model_dir: Path | None = None) -> FastAPI:
    proxy = validate_model_proxy(model_proxy)
    local_only = config is not None and config.protocol == "ollama"
    if local_only and (proxy or config.endpoint != LOCAL_ENDPOINT or config.model != LOCAL_MODEL or config.api_key):
        raise ValueError("本机模式仅支持本地 Ollama，不使用代理。")
    root = data_root(data_dir, local=local_only)

    @asynccontextmanager
    async def lifespan(app):
        catalog = await asyncio.to_thread(prepare, root, manifest, embedding_model_dir=embedding_model_dir)
        async with Conversations(root, catalog.store).open() as chats, httpx.AsyncClient(
            trust_env=False, proxy=proxy, transport=transport, follow_redirects=False
        ) as client:
            app.state.chats = chats
            app.state.catalog = catalog
            # Sentence selection is short and bounded. Long reasoning can
            # exhaust the local model's entire answer budget.
            app.state.model = (ModelClient(client, ollama_think=False, ollama_temperature=0)
                               if local_only else ModelClient(client))
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/assets", StaticFiles(directory=WEB), name="assets")

    @app.exception_handler(ServiceError)
    async def service_error(request, exc):
        message = exc.message
        if local_only and exc.code == "UPSTREAM_TIMEOUT":
            message = "本机模型未能及时回答，请稍后重试。"
        elif local_only and exc.code == "MODEL_CALL_CANCELLED":
            message = "已停止等待本机模型回答。"
        return failure(exc.http_status, exc.code, message, asking=request.url.path == "/ask")

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return failure(422, "INVALID_REQUEST", "请用 1 到 1000 个字描述你的问题。")

    @app.exception_handler(Exception)
    async def internal_error(request, exc):
        return failure(500, "INTERNAL_ERROR", "本地服务暂时不可用，请稍后重试。", asking=request.url.path == "/ask")

    @app.middleware("http")
    async def local(request, call_next):
        if request.url.hostname not in ("127.0.0.1", "localhost", "::1", "testserver"):
            return failure(403, "LOCAL_ONLY", "此服务只接受本机访问。")
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            return failure(403, "ORIGIN_NOT_ALLOWED", "请从本地服务地址打开页面。")
        if request.method in ("POST", "DELETE"):
            if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return failure(415, "UNSUPPORTED_MEDIA_TYPE", "请使用 JSON 提交。")
            length = request.headers.get("content-length", "")
            if not length.isdigit() or len(length) > 5 or int(length) > 16384:
                return failure(413, "INVALID_REQUEST", "请求长度不符合限制。")
        try:
            owner = str(UUID(request.cookies.get(COOKIE, "")))
        except ValueError:
            owner = str(uuid4())
        request.state.owner = owner
        response = await call_next(request)
        if request.url.path == "/conversations" and request.cookies.get(COOKIE) != owner:
            response.set_cookie(COOKIE, owner, httponly=True, samesite="strict", max_age=365 * 86400)
        response.headers.update({
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                       "frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
        })
        return response

    @app.get("/")
    async def home():
        return FileResponse(WEB / "index.html")

    @app.get("/health")
    async def health():
        return {"configured": bool(config), "external": bool(config) and not local_only,
                "source_count": len(app.state.catalog.readings)}

    @app.get("/conversations")
    async def conversations(request: Request):
        return {"conversations": await app.state.chats.list(request.state.owner)}

    @app.post("/conversations")
    async def create(request: Request):
        return public_chat(await app.state.chats.create(request.state.owner, SETTINGS))

    @app.get("/conversations/{chat_id}")
    async def get(chat_id: str, request: Request):
        return public_chat(await app.state.chats.get(request.state.owner, chat_id))

    @app.delete("/conversations/{chat_id}")
    async def delete(chat_id: str, request: Request):
        await app.state.chats.delete(request.state.owner, chat_id)
        return {"deleted": True}

    @app.post("/ask")
    async def ask(payload: Question, request: Request):
        deadline = time.monotonic() + 60
        if config and config.api_key and config.api_key in payload.question:
            raise ServiceError(422, "INVALID_REQUEST", "请勿在问题中填写模型凭据。")
        chats, owner = app.state.chats, request.state.owner
        turn = chats.turn(owner, payload.conversation_id, SETTINGS) if payload.conversation_id else nullcontext()
        try:
            async with asyncio.timeout(60), turn as record:
                messages = context_messages(record["turns"], include_gaps=True) if record else []
                previous = (record["turns"][-1].get("result") or {}) if messages and record["turns"] else {}
                result, seen = await answer(
                    payload.question, catalog=app.state.catalog, messages=messages, config=config,
                    previous_citations=previous.get("citations", ()),
                    model=app.state.model, is_disconnected=request.is_disconnected, deadline=deadline,
                )
                if await request.is_disconnected():
                    raise ServiceError(409, "MODEL_CALL_CANCELLED", "已停止本次回答。")
                if record:
                    await chats.append(owner, record, payload.question, result=result, source_refs=seen)
                return result
        except TimeoutError:
            raise ServiceError(504, "UPSTREAM_TIMEOUT", "本次问答超时，请稍后重试。") from None

    return app
