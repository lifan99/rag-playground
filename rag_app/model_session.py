"""本地单 worker 的短期模型配置；锁保护内存会话状态，网络等待在锁外。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import re
import secrets
import threading
import time
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictInt, StrictStr

from .errors import ServiceError

COOKIE = 'rag_model_session'
PROVIDERS = {'openai_compatible_a': 'openai', 'openai_compatible_b': 'openai',
             'qwen': 'openai', 'kimi': 'openai', 'deepseek': 'openai', 'ollama': 'ollama'}
PROVIDER_MODE_FIELDS = {'qwen': 'enable_thinking', 'kimi': 'reasoning_effort', 'deepseek': 'thinking'}


class ModelSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    provider_id: StrictStr = Field(min_length=1, max_length=64)
    protocol: StrictStr
    model: StrictStr = Field(min_length=1, max_length=200)
    endpoint: StrictStr = Field(min_length=1, max_length=2048)
    api_key: SecretStr | None = Field(default=None, max_length=4096, repr=False)
    timeout_seconds: StrictInt = Field(default=60, ge=10, le=60)
    max_output_tokens: StrictInt = Field(default=1024, ge=1, le=8192)
    context_window: StrictInt = Field(ge=1024, le=1048576)
    supports_json_mode: StrictBool = True
    output_limit_field: StrictStr = 'max_tokens'
    enable_thinking: StrictBool | None = None
    thinking: Literal['enabled', 'disabled'] | None = None
    reasoning_effort: Literal['low', 'high', 'max'] | None = None


@dataclass(frozen=True, repr=False)
class ModelConfig:
    provider_id: str
    protocol: str
    model: str
    endpoint: str
    api_key: str | None = field(repr=False)
    timeout_seconds: int = 60
    max_output_tokens: int = 1024
    context_window: int = 8192
    supports_json_mode: bool = True
    output_limit_field: str = 'max_tokens'
    config_revision: str = ''
    enable_thinking: bool | None = None
    thinking: Literal['enabled', 'disabled'] | None = None
    reasoning_effort: Literal['low', 'high', 'max'] | None = None


def validated_config(settings: ModelSettings, previous: ModelConfig | None) -> ModelConfig:
    # 1. 先检查目标地址和能力字段，不能将凭据发往未经允许的目标。
    if PROVIDERS.get(settings.provider_id) != settings.protocol or not settings.model.strip():
        raise ServiceError(422, 'INVALID_REQUEST', '服务标识、协议或模型名称不符合约定。')
    # Named providers require an explicit mode; never inherit a vendor's changing default.
    required_mode = PROVIDER_MODE_FIELDS.get(settings.provider_id)
    if required_mode and getattr(settings, required_mode) is None:
        raise ServiceError(422, 'INVALID_REQUEST', '请显式设置所选服务的思考模式或推理强度。')
    if any(getattr(settings, name) is not None and name != required_mode
           for name in PROVIDER_MODE_FIELDS.values()):
        raise ServiceError(422, 'INVALID_REQUEST', '思考模式或推理强度字段不适用于所选服务。')
    try:
        url = urlsplit(settings.endpoint)
        # urlsplit 只拆分地址；访问 port 才会检查非法或越界端口。
        _ = url.port
        endpoint_allowed = bool(
            url.hostname and not url.username and not url.password
            and '?' not in settings.endpoint and '#' not in settings.endpoint
        )
        is_loopback = url.hostname == 'localhost'
        if url.hostname and not is_loopback:
            try:
                is_loopback = ipaddress.ip_address(url.hostname).is_loopback
            except ValueError:
                # 普通域名不能按 IP 解析；它仍须通过下方的协议规则。
                pass
        endpoint_allowed = endpoint_allowed and (
            url.scheme == 'https'
            or (settings.protocol == 'ollama' and is_loopback and url.scheme == 'http')
        )
        endpoint_allowed = endpoint_allowed and not any(
            char.isspace() or ord(char) < 32 for char in settings.endpoint
        )
    except ValueError:
        endpoint_allowed = False
    if not endpoint_allowed:
        raise ServiceError(422, 'MODEL_ENDPOINT_NOT_ALLOWED', '远端服务需 HTTPS；仅本地 Ollama 允许回环 HTTP，不接受账号、查询参数或片段。')
    # This field is a base URL: the protocol appends its own operation path.
    operation_path = '/chat/completions' if settings.protocol == 'openai' else '/api/chat'
    if url.path.rstrip('/').endswith(operation_path):
        raise ServiceError(422, 'MODEL_ENDPOINT_NOT_ALLOWED', '请填写服务基址，不要包含完整的对话接口路径。')
    if settings.output_limit_field not in ('max_tokens', 'max_completion_tokens'):
        raise ServiceError(422, 'MODEL_CAPABILITY_UNVERIFIED', '请核对输出上限字段。')
    if settings.context_window <= settings.max_output_tokens + 512:
        raise ServiceError(422, 'MODEL_CAPABILITY_UNVERIFIED', '上下文窗口必须容纳输入、输出和安全余量。')

    # 2. 只有服务、协议和规范化地址都未改变，省略 Key 时才可沿用旧凭据。
    endpoint = settings.endpoint.rstrip('/')
    key = settings.api_key.get_secret_value() if settings.api_key is not None else None
    same_destination = previous and (
        previous.provider_id, previous.protocol, previous.endpoint
    ) == (settings.provider_id, settings.protocol, endpoint)
    if key is None and same_destination:
        key = previous.api_key
    if settings.protocol == 'openai' and not key:
        raise ServiceError(422, 'INVALID_REQUEST', '请为所选服务输入凭据；切换服务或地址不能沿用旧凭据。')
    if key is not None and (not key or key != key.strip() or any(ord(char) < 32 or ord(char) > 126 for char in key)):
        raise ServiceError(422, 'INVALID_REQUEST', '凭据格式不符合 HTTP 请求头要求。')
    if settings.protocol == 'ollama' and key:
        raise ServiceError(422, 'INVALID_REQUEST', '本地 Ollama 配置不使用远端 Key。')

    # 3. 返回完整的新快照；调用方成功后才替换会话，版本不复用旧值。
    return ModelConfig(
        provider_id=settings.provider_id,
        protocol=settings.protocol,
        model=settings.model.strip(),
        endpoint=endpoint,
        api_key=key,
        timeout_seconds=settings.timeout_seconds,
        max_output_tokens=settings.max_output_tokens,
        context_window=settings.context_window,
        supports_json_mode=settings.supports_json_mode,
        output_limit_field=settings.output_limit_field,
        config_revision='cfg_' + secrets.token_hex(16),
        enable_thinking=settings.enable_thinking,
        thinking=settings.thinking,
        reasoning_effort=settings.reasoning_effort,
    )


def revision_header(value: str | None) -> str:
    if value is None:
        raise ServiceError(428, 'MODEL_REVISION_REQUIRED', '请刷新模型配置摘要后明确提交。')
    if value != 'none' and re.fullmatch(r'cfg_[0-9a-f]{32}', value) is None:
        raise ServiceError(422, 'INVALID_REQUEST', '模型配置版本格式不正确。')
    return value


@dataclass(repr=False)
class Session:
    config: ModelConfig
    created: float
    used: float
    # None 表示空闲；Event 表示已有在途调用，同时供清除/过期时通知取消。
    cancel: asyncio.Event | None = None
    last_verified_at: str | None = None


class ModelSessionStore:
    def contains_credential(self, text):
        """Reject active credentials before conversation persistence; never return them."""
        with self._lock:
            return any(record.config.api_key and record.config.api_key in text for record in self._records.values())

    def __init__(self, *, clock=time.time, idle_seconds=1800, lifetime_seconds=7200):
        self.clock, self.idle_seconds, self.lifetime_seconds = clock, idle_seconds, lifetime_seconds
        self._records: dict[str, Session] = {}
        self._lock = threading.Lock()

    def _active(self, sid):
        """调用方须已持锁；读取时会移除过期记录，并通知其在途调用取消。"""
        record = self._records.get(sid)
        expired = record is not None and (self.clock() >= record.used + self.idle_seconds or self.clock() >= record.created + self.lifetime_seconds)
        if expired:
            self._records.pop(sid)
            if record.cancel is not None:
                record.cancel.set()
            record = None
        return record, expired

    def _summary(self, record):
        if record is None:
            return {'state': 'unconfigured', 'config_revision': None}
        c = record.config
        stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
        return {'state': 'verified' if record.last_verified_at else 'configured_unverified',
                'provider_id': c.provider_id, 'protocol': c.protocol, 'model': c.model,
                'endpoint': c.endpoint, 'credential_present': bool(c.api_key), 'config_revision': c.config_revision,
                'timeout_seconds': c.timeout_seconds, 'max_output_tokens': c.max_output_tokens,
                'context_window': c.context_window, 'supports_json_mode': c.supports_json_mode,
                'output_limit_field': c.output_limit_field,
                'enable_thinking': c.enable_thinking, 'thinking': c.thinking,
                'reasoning_effort': c.reasoning_effort,
                'idle_expires_at': stamp(record.used + self.idle_seconds),
                'absolute_expires_at': stamp(record.created + self.lifetime_seconds),
                'last_verified_at': record.last_verified_at}

    def get(self, sid):
        with self._lock:
            record, _ = self._active(sid)
            return self._summary(record)

    def request_timeout(self, sid):
        # 只读取编排时限；不取 Key、不续期、不提前消费无证据路径的会话检查。
        with self._lock:
            record = self._records.get(sid)
            return record.config.timeout_seconds if record else 60

    def save(self, sid, expected, settings):
        with self._lock:
            current, _ = self._active(sid)
            expected = revision_header(expected)
            self._compare(current, expected)
            if current and current.cancel is not None:
                raise ServiceError(409, 'MODEL_SESSION_BUSY', '生成或探针仍在进行，请完成后切换，或先清除配置。')
            # 新配置先完整验证，失败时保留旧配置和凭据。
            config = validated_config(settings, current.config if current else None)
            sid = sid if current else secrets.token_urlsafe(32)
            now = self.clock()
            # 修改配置刷新空闲时间，但保留首次创建时间，不能借反复保存延长绝对寿命。
            record = Session(config, current.created if current else now, now)
            self._records[sid] = record
            return sid, self._summary(record)

    def _compare(self, record, expected):
        actual = record.config.config_revision if record else 'none'
        if expected != actual:
            raise ServiceError(409, 'MODEL_CONFIG_CHANGED', '模型配置已变化；请刷新摘要，不会自动重放旧请求。')

    def acquire(self, sid, expected):
        with self._lock:
            record, expired = self._active(sid)
            if record is None:
                raise ServiceError(409, 'MODEL_SESSION_EXPIRED' if expired else 'MODEL_SESSION_MISSING', '模型会话已过期或不存在，请重新配置。')
            self._compare(record, revision_header(expected))
            if record.cancel is not None:
                raise ServiceError(409, 'MODEL_SESSION_BUSY', '当前会话已有生成或探针请求。')
            record.used = self.clock()
            record.cancel = asyncio.Event()
            return record.config, record.cancel

    def release(self, sid, config, *, verified=False):
        with self._lock:
            record, _ = self._active(sid)
            # 迟到请求只能释放自己取得的版本，不能改变新版本的忙碌状态或验证结果。
            if record and record.config.config_revision == config.config_revision:
                record.cancel = None
                if verified:
                    record.last_verified_at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()

    def clear(self, sid, expected):
        with self._lock:
            record, _ = self._active(sid)
            if record:
                self._compare(record, revision_header(expected))
                self._records.pop(sid)
                if record.cancel is not None:
                    record.cancel.set()
            return {'state': 'unconfigured', 'config_revision': None}

    def purge(self):
        with self._lock:
            for sid in list(self._records):
                self._active(sid)

    def close(self):
        with self._lock:
            for record in self._records.values():
                if record.cancel is not None:
                    record.cancel.set()
            self._records.clear()
