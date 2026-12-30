"""三种用途共用的窄模型传输：不注入产品提示词，不解析业务 JSON。"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
import time

import httpx

from ..errors import ServiceError
from ..model_session import ModelConfig


@dataclass(repr=False)
class ModelCallResult:
    content: str = field(repr=False)
    metadata: dict
    tool_calls: list = field(default_factory=list, repr=False)


def estimated_tokens(messages):
    # 按 UTF-8 字节加固定消息余量保守估计；不是精确 tokenizer，也不是计费用量。
    return sum(len(m['content'].encode('utf-8')) + len(m['role']) + 32 for m in messages) + 32


def estimated_tool_input(messages, tools, tool_choice):
    return len(json.dumps(
        {'messages': messages, 'tools': tools, 'tool_choice': tool_choice}, ensure_ascii=False
    ).encode('utf-8')) + 64


def aggregate_usage(rounds):
    """Sum reported tokens across attempts; any unreported attempt leaves the total unknown."""
    attempted = [r for r in rounds if r.get('attempted')]
    known = [r['usage'] for r in attempted if r.get('usage_status') == 'reported' and r.get('usage')]
    totals = {key: sum(r[key] for r in known) for key in ('input_tokens', 'output_tokens')}
    complete = bool(attempted) and len(known) == len(attempted)
    return dict(usage=totals if complete else None, usage_status='reported' if complete else 'unknown',
                known_usage=totals, attempts_without_complete_usage=len(attempted)-len(known),
                cost=None, cost_status='unknown')


def _token_count(value):
    return value if type(value) is int and value >= 0 else None


def _usage_metadata(body, protocol):
    """Copy only numeric usage fields; details are subsets, never extra billed totals."""
    body = body if isinstance(body, dict) else {}
    raw = body.get('usage')
    raw = raw if isinstance(raw, dict) else {}
    if protocol == 'openai':
        input_tokens = _token_count(raw.get('prompt_tokens'))
        output_tokens = _token_count(raw.get('completion_tokens'))
    else:
        input_tokens = _token_count(body.get('prompt_eval_count'))
        output_tokens = _token_count(body.get('eval_count'))
    reported = input_tokens is not None and output_tokens is not None
    details = {}
    if protocol == 'openai':
        prompt = raw.get('prompt_tokens_details')
        prompt = prompt if isinstance(prompt, dict) else {}
        completion = raw.get('completion_tokens_details')
        completion = completion if isinstance(completion, dict) else {}
        fields = {
            'cache_read_input_tokens': (input_tokens, (
                prompt.get('cached_tokens'), raw.get('prompt_cache_hit_tokens'),
                raw.get('cached_tokens'), raw.get('cache_read_input_tokens'))),
            'cache_write_input_tokens': (input_tokens, (
                prompt.get('cache_write_tokens'), raw.get('cache_creation_input_tokens'))),
            'cache_miss_input_tokens': (input_tokens, (raw.get('prompt_cache_miss_tokens'),)),
            'reasoning_output_tokens': (output_tokens, (completion.get('reasoning_tokens'),)),
        }
        for name, (total, aliases) in fields.items():
            values = [value for value in aliases if value is not None]
            # Duplicate aliases must agree. Invalid or contradictory counts remain unknown.
            if values and all(_token_count(value) is not None for value in values):
                value = values[0]
                if all(other == value for other in values) and (total is None or value <= total):
                    details[name] = value
        read, miss = details.get('cache_read_input_tokens'), details.get('cache_miss_input_tokens')
        if input_tokens is not None and read is not None and miss is not None and read + miss != input_tokens:
            details.pop('cache_read_input_tokens')
            details.pop('cache_miss_input_tokens')
        write = details.get('cache_write_input_tokens')
        if input_tokens is not None and read is not None and write is not None and read + write > input_tokens:
            details.pop('cache_read_input_tokens', None)
            details.pop('cache_write_input_tokens')
    return {
        'usage': {'input_tokens': input_tokens, 'output_tokens': output_tokens} if reported else None,
        'usage_status': 'reported' if reported else 'unknown',
        'usage_details': details or None,
        'cost': None, 'cost_status': 'unknown',
    }


_RESPONSE_BRANCHES = frozenset(('response_json', 'openai_choices', 'openai_message',
    'openai_content_field', 'openai_finish_field', 'openai_refusal', 'tool_content_type',
    'unexpected_tool_calls', 'ollama_content_field', 'ollama_finish_field', 'ollama_done',
    'response_truncated', 'response_finish', 'response_content_type', 'response_empty_text',
    'response_parsed', 'tool_count', 'tool_type', 'tool_identity', 'tool_name',
    'tool_arguments', 'tool_arguments_json', 'tool_arguments_object',
    'request_privacy_rejected', 'response_size_rejected', 'response_privacy_rejected',
    'response_accepted'))
_RESPONSE_TYPES = frozenset(('object', 'array', 'string', 'number', 'boolean', 'null', 'other'))
_RESPONSE_TYPE_FIELDS = frozenset(('body_type', 'choices_type', 'choice_type', 'message_type',
    'content_type', 'finish_type', 'tools_type', 'tool_type', 'id_type', 'function_type',
    'name_type', 'arguments_type', 'arguments_object_type'))
_RESPONSE_COUNTS = {'choices_count': 4, 'tools_count': 4, 'tool_position': 2, 'arguments_bytes': 4097}


def safe_response_diagnostic(value):
    """Allowlist the same tiny diagnostic at trace and evaluation receipt boundaries."""
    if not isinstance(value, dict):
        return {}
    branch = value.get('branch')
    result = {'branch': branch if isinstance(branch, str) and branch in _RESPONSE_BRANCHES else 'unknown'}
    for key in _RESPONSE_TYPE_FIELDS:
        item = value.get(key)
        if isinstance(item, str) and item in _RESPONSE_TYPES:
            result[key] = item
    for key, maximum in _RESPONSE_COUNTS.items():
        item = value.get(key)
        if type(item) is int and 0 <= item <= maximum:
            result[key] = item
    finish = value.get('finish_class')
    if isinstance(finish, str) and finish in ('stop', 'tool_calls', 'length', 'max_tokens', 'content_filter', 'other'):
        result['finish_class'] = finish
    return result


def _diagnostic(attempt, branch, **shape):
    # Call sites supply literal branch/field names and bounded structure only.
    # Never pass response values, exception text, tool IDs, or argument contents.
    if attempt is not None:
        previous = attempt.get('response_diagnostic', {})
        if branch == 'tool_type':
            # A later malformed item must not inherit the previous item's shape.
            previous = {key: value for key, value in previous.items() if key not in (
                'tool_position', 'tool_type', 'id_type', 'function_type', 'name_type',
                'arguments_type', 'arguments_bytes', 'arguments_object_type')}
        attempt['response_diagnostic'] = safe_response_diagnostic({**previous, 'branch': branch, **shape})



# Exception names are a fixed vocabulary, never arbitrary class names or text.
_TRANSPORT_ERRORS = frozenset(('ConnectError', 'ReadError', 'WriteError', 'CloseError',
    'ProxyError', 'UnsupportedProtocol', 'LocalProtocolError', 'RemoteProtocolError',
    'DecodingError', 'HTTPStatusError', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout',
    'PoolTimeout', 'TimeoutError', 'CancelledError', 'ServiceError'))


def _transport_failure(diagnostic, error):
    name = type(error).__name__
    diagnostic['error_type'] = name if name in _TRANSPORT_ERRORS else 'other'


def _json_type(value):
    return {dict: 'object', list: 'array', str: 'string', int: 'number',
            float: 'number', bool: 'boolean', type(None): 'null'}.get(type(value), 'other')


def _parse_response(data, protocol, *, attempt=None, allow_tools=False):
    """只解析上游协议：返回文本、结束原因、输入/输出用量；不解析产品 JSON。"""
    # 结构错误转换只包住外部响应，不把本地发送代码的错误伪装成上游格式错误。
    try:
        _diagnostic(attempt, 'response_json')
        body = json.loads(data)
        metadata = _usage_metadata(body, protocol)
        if attempt is not None:
            # A failed/truncated answer can still have reported usage. Never copy raw text.
            attempt.update(metadata)
        if protocol == 'openai':
            _diagnostic(attempt, 'openai_choices', body_type=_json_type(body))
            choices = body.get('choices') if isinstance(body, dict) else None
            _diagnostic(attempt, 'openai_choices', choices_type=_json_type(choices),
                        choices_count=min(len(choices), 4) if isinstance(choices, list) else None)
            first_choice = body['choices'][0]
            _diagnostic(attempt, 'openai_message', choice_type=_json_type(first_choice))
            message = first_choice['message']
            _diagnostic(attempt, 'openai_content_field', message_type=_json_type(message))
            content = first_choice['message']['content']
            _diagnostic(attempt, 'openai_finish_field', content_type=_json_type(content))
            finish_reason = first_choice['finish_reason']
            _diagnostic(attempt, 'openai_refusal',
                        finish_type=_json_type(finish_reason),
                        finish_class=finish_reason if isinstance(finish_reason, str) and finish_reason in (
                            'stop', 'tool_calls', 'length', 'max_tokens', 'content_filter') else 'other')
            if first_choice['message'].get('refusal') or finish_reason == 'content_filter':
                raise ServiceError(502, 'GENERATION_REFUSED', '模型拒答或内容策略阻止输出，不等于知识库证据不足。')
            if allow_tools and finish_reason == 'tool_calls':
                calls = _parse_tool_calls(first_choice['message'].get('tool_calls'), attempt=attempt)
                _diagnostic(attempt, 'tool_content_type')
                if content is not None and not isinstance(content, str):
                    raise ValueError('Invalid tool response content type')
                _diagnostic(attempt, 'response_parsed')
                return content or '', finish_reason, metadata, calls
            _diagnostic(attempt, 'unexpected_tool_calls')
            if first_choice['message'].get('tool_calls'):
                raise ValueError('Unexpected tool calls')
        else:
            _diagnostic(attempt, 'ollama_content_field', body_type=_json_type(body))
            content = body['message']['content']
            _diagnostic(attempt, 'ollama_finish_field', content_type=_json_type(content))
            finish_reason = body['done_reason']
            _diagnostic(attempt, 'ollama_done')
            if body.get('done') is not True:
                raise ServiceError(502, 'GENERATION_INVALID_OUTPUT', '上游响应尚未完成。')
    except (ValueError, KeyError, IndexError, TypeError):
        raise ServiceError(502, 'GENERATION_INVALID_OUTPUT', '上游响应结构不符合所选协议。') from None

    _diagnostic(attempt, 'response_truncated')
    if finish_reason in ('length', 'max_tokens'):
        raise ServiceError(502, 'GENERATION_TRUNCATED', '模型输出被长度限制截断，请调整问题或核实输出上限。')
    _diagnostic(attempt, 'response_finish' if finish_reason != 'stop' else
                'response_content_type' if not isinstance(content, str) else 'response_empty_text')
    if finish_reason != 'stop' or not isinstance(content, str) or not content.strip():
        raise ServiceError(502, 'GENERATION_INVALID_OUTPUT', '模型没有返回完整可读的文本结果。')
    _diagnostic(attempt, 'response_parsed')
    return (content, finish_reason, metadata, []) if allow_tools else (content, finish_reason, metadata)


def _parse_tool_calls(raw, *, attempt=None):
    """Copy only the native tool interface, never reasoning or extra metadata."""
    _diagnostic(attempt, 'tool_count', tools_type=_json_type(raw),
                tools_count=min(len(raw), 4) if isinstance(raw, list) else None)
    if not isinstance(raw, list) or not 1 <= len(raw) <= 3:
        raise ValueError('Invalid tool count')
    calls = []
    for position, item in enumerate(raw):
        _diagnostic(attempt, 'tool_type', tool_position=position, tool_type=_json_type(item))
        if not isinstance(item, dict) or item.get('type') != 'function':
            raise ValueError('Invalid tool type')
        ident, function = item.get('id'), item.get('function')
        _diagnostic(attempt, 'tool_identity', id_type=_json_type(ident), function_type=_json_type(function))
        if not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', ident) or not isinstance(function, dict):
            raise ValueError('Invalid tool identity')
        name, arguments = function.get('name'), function.get('arguments')
        _diagnostic(attempt, 'tool_name', name_type=_json_type(name))
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name):
            raise ValueError('Invalid tool name')
        _diagnostic(attempt, 'tool_arguments', arguments_type=_json_type(arguments))
        _diagnostic(attempt, 'tool_arguments',
                    arguments_bytes=min(len(arguments.encode('utf-8')), 4097) if isinstance(arguments, str) else None)
        if not isinstance(arguments, str) or len(arguments.encode('utf-8')) > 4096:
            raise ValueError('Invalid tool arguments')
        _diagnostic(attempt, 'tool_arguments_json')
        args = json.loads(arguments)
        _diagnostic(attempt, 'tool_arguments_object', arguments_object_type=_json_type(args))
        if not isinstance(args, dict):
            raise ValueError('Invalid tool arguments object')
        calls.append({'name': name, 'args': args, 'id': ident, 'type': 'tool_call'})
    return calls


class ModelClient:
    def __init__(self, client: httpx.AsyncClient, *, ollama_think: bool | None = None,
                 ollama_temperature: float | None = None):
        self.client = client
        self.ollama_think = ollama_think
        self.ollama_temperature = ollama_temperature

    async def call(self, messages, output_mode, config: ModelConfig, deadline, *, attempt=None,
                   tools=None, tool_choice='auto', ollama_schema: dict | None = None):
        """发送一次调用并返回文本/元数据；deadline 是 monotonic 时钟的绝对时刻。

        attempt 是调用方的可选记录：标记发送尝试，收到响应后保留安全用量，不代表成功。
        产品问答、探针和评测共用这里，各自负责提示词及业务结果校验。
        """
        # 1. 检查整个请求。探针和官方评测不经过产品证据筛选，仍需要窗口检查。
        if output_mode not in ('json', 'text'):
            raise ValueError('Unsupported output mode')
        if ollama_schema is not None and (config.protocol != 'ollama' or output_mode != 'json'):
            raise ValueError('A local JSON schema requires Ollama JSON output')
        if tools is not None and (config.protocol != 'openai' or tool_choice not in ('auto', 'required', 'none')):
            raise ValueError('Unsupported tool protocol or choice')
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            raise ServiceError(504, 'UPSTREAM_TIMEOUT', '请求总时限已到，未开始新的上游调用。')
        margin = max(256, config.context_window // 20)
        input_estimate = (estimated_tokens(messages) if tools is None
                          else estimated_tool_input(messages, tools, tool_choice))
        if ollama_schema is not None:
            input_estimate += len(json.dumps(ollama_schema, ensure_ascii=False).encode('utf-8'))
        if input_estimate + config.max_output_tokens + margin > config.context_window:
            raise ServiceError(413, 'CONTEXT_BUDGET_EXCEEDED', '消息与输出预留超过已配置模型窗口。')

        # 2. 只按已验证配置组装协议；凭据放本次请求，不进入共享客户端默认头。
        # 模型协议不用浏览器式会话 cookie，避免共享客户端携带上游设置的 cookie。
        headers = {'Cookie': ''}
        payload = {'model': config.model, 'messages': messages, 'stream': False}
        if tools is not None:
            payload.update(tools=tools, tool_choice=tool_choice)
        if config.protocol == 'openai':
            endpoint = config.endpoint + '/chat/completions'
            payload[config.output_limit_field] = config.max_output_tokens
            if output_mode == 'json' and config.supports_json_mode:
                payload['response_format'] = {'type': 'json_object'}
            if config.enable_thinking is not None:
                payload['enable_thinking'] = config.enable_thinking
            if config.thinking is not None:
                payload['thinking'] = {'type': config.thinking}
            if config.reasoning_effort is not None:
                payload['reasoning_effort'] = config.reasoning_effort
            if config.api_key:
                headers['Authorization'] = 'Bearer ' + config.api_key
        else:
            endpoint = config.endpoint + '/api/chat'
            payload['options'] = {'num_predict': config.max_output_tokens, 'num_ctx': config.context_window}
            if self.ollama_think is not None:
                payload['think'] = self.ollama_think
            if self.ollama_temperature is not None:
                payload['options']['temperature'] = self.ollama_temperature
            if output_mode == 'json':
                payload['format'] = ollama_schema if ollama_schema is not None else 'json'

        # 3. 网络等待只转换网络错误；本地代码异常交给调用方定位。
        if tools is not None:
            serialized = json.dumps(payload, ensure_ascii=False)
            if len(serialized.encode('utf-8')) > 32768:
                raise ServiceError(413, 'CONTEXT_BUDGET_EXCEEDED', '完整工具请求超过本地字节上限。')
            if config.api_key and config.api_key in serialized:
                _diagnostic(attempt, 'request_privacy_rejected')
                raise ServiceError(502, 'GENERATION_INVALID_OUTPUT', '工具上下文包含凭据，已停止。')
            if attempt is not None:
                attempt.update(input_estimate=input_estimate, count_method='full_tool_payload_utf8_upper_estimate/1')

        started = time.monotonic()
        execution_kind = 'live' if type(self.client._transport) is httpx.AsyncHTTPTransport else 'mock_or_custom_transport'
        # This phase includes DNS/TCP/TLS, sending and waiting for headers;
        # it must not be reported as a proven connection failure.
        transport_diagnostic = {'phase': 'request_or_headers'}
        if attempt is not None:
            attempt['transport_diagnostic'] = transport_diagnostic
        try:
            async with asyncio.timeout(remaining_seconds):
                # 记录发起尝试，不代表上游已收到或成功；前置预算/取消失败不会到此处。
                if attempt is not None:
                    attempt.update(attempted=True, execution_kind=execution_kind)
                async with self.client.stream(
                    'POST', endpoint, json=payload, headers=headers,
                    timeout=httpx.Timeout(min(45, remaining_seconds), connect=min(5, remaining_seconds)),
                ) as response:
                    transport_diagnostic.update(phase='response_status', status_code=response.status_code)
                    if response.status_code in (401, 403):
                        raise ServiceError(503, 'UPSTREAM_AUTH_FAILED', '上游拒绝凭据或权限，请维护者检查当前配置。')
                    if response.status_code == 429:
                        raise ServiceError(503, 'UPSTREAM_RATE_LIMITED', '上游限流，请稍后手动重试。')
                    response.raise_for_status()
                    # 外部服务可能忽略输出上限；按解码后的字节限制响应内存。
                    transport_diagnostic['phase'] = 'response_body'
                    data = bytearray()
                    async for piece in response.aiter_bytes(65536):
                        data.extend(piece)
                        if len(data) > 2 * 1024 * 1024:
                            _diagnostic(attempt, 'response_size_rejected')
                            raise ServiceError(502, 'GENERATION_INVALID_OUTPUT', '上游响应超过本地大小限制。')
                    transport_diagnostic['phase'] = 'response_close'
                transport_diagnostic['phase'] = 'response_complete'
        except (TimeoutError, httpx.TimeoutException) as error:
            _transport_failure(transport_diagnostic, error)
            raise ServiceError(504, 'UPSTREAM_TIMEOUT', '本次模型等待超时，上游可能已经计费。') from None
        except httpx.HTTPError as error:
            _transport_failure(transport_diagnostic, error)
            raise ServiceError(503, 'GENERATION_UNAVAILABLE', '模型连接失败或服务不可用，请手动重试。') from None
        except BaseException as error:
            _transport_failure(transport_diagnostic, error)
            raise
        finally:
            transport_diagnostic['elapsed_ms'] = round(min(3600000, max(0, (time.monotonic() - started) * 1000)), 3)

        # 4. 解码协议后再做本地隐私检查；缺失或无效用量保持 unknown，不能填零。
        parsed = _parse_response(data, config.protocol, attempt=attempt, allow_tools=tools is not None)
        content, finish_reason, usage_metadata = parsed[:3]
        tool_calls = parsed[3] if tools is not None else []
        if config.api_key and (config.api_key in content or config.api_key in json.dumps(tool_calls, ensure_ascii=False)):
            _diagnostic(attempt, 'response_privacy_rejected')
            raise ServiceError(502, 'GENERATION_INVALID_OUTPUT', '上游响应包含不应返回的凭据，结果已丢弃。')
        _diagnostic(attempt, 'response_accepted')
        request_id = response.headers.get('x-request-id')
        # 不把任意上游 header 当日志文本；标识只保留有限可打印字符。
        if request_id and (len(request_id) > 128 or not all(c.isalnum() or c in '_-' for c in request_id)):
            request_id = None
        if request_id and config.api_key and config.api_key in request_id:
            request_id = None
        return ModelCallResult(content, {
            'protocol_version': 'model-call/1', 'provider_id': config.provider_id, 'model': config.model,
            'config_revision': config.config_revision, 'finish_reason': finish_reason,
            **usage_metadata,
            'upstream_request_id': request_id, 'latency_ms': round((time.monotonic() - started) * 1000, 3),
            'attempted': True, 'execution_kind': execution_kind,
        }, tool_calls)


async def cancellable_call(operation_coro, cancel: asyncio.Event, is_disconnected=None):
    """接管尚未调度的 coroutine；前置失败关闭它，开始后负责结束所有辅助任务。

    operation_coro 必须是尚未调度的 coroutine，不能传已运行的 Task。
    清除/断连只取消本地等待，不承诺撤销上游费用。
    """
    try:
        # coroutine 尚未调度；已知停止时不能先发送问题再报告取消。
        blocked = cancel.is_set()
        if not blocked and is_disconnected is not None:
            blocked = await is_disconnected() or cancel.is_set()
        if blocked:
            raise ServiceError(409, 'MODEL_CALL_CANCELLED', '已停止等待，未开始本次上游调用。')
    except BaseException:
        # 关闭尚未运行的 coroutine，包括预检查本身被取消的情况。
        operation_coro.close()
        raise

    stopped = asyncio.Event()

    async def watch_disconnect():
        # is_disconnected 内部使用取消域；显式结束标志避免取消恰好被其消费后继续轮询。
        while not stopped.is_set():
            if is_disconnected is not None and await is_disconnected():
                return
            await asyncio.sleep(0.05)

    call_task = asyncio.create_task(operation_coro)
    clear_task = asyncio.create_task(cancel.wait())
    disconnect_task = asyncio.create_task(watch_disconnect())
    tasks = (call_task, clear_task, disconnect_task)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        # 同时完成时仍优先处理清除/断连，不发布用户已经放弃的结果。
        if clear_task.done() or disconnect_task.done():
            raise ServiceError(409, 'MODEL_CALL_CANCELLED', '已停止等待，上游请求可能仍在处理或计费。')
        return await call_task
    finally:
        stopped.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        # 这里只收集清理结果；上面的主调用错误或取消会继续传播。
        await asyncio.gather(*tasks, return_exceptions=True)
