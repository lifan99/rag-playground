"""问答用例，不读取 HTTP 请求，也不持有模型凭据的生命周期。

先读 answer_question：检索 → 无证据早返回 → 占用会话 → 生成 → 释放 → 记录结果。
模型阶段的细节在 _generate_answer；线程与截止时间的细节在 _retrieve_before_deadline。
retrieve_evidence 是 /search 的入口，只返回原文证据，不进入生成流程。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from typing import Any

from anyio import to_thread

from .contracts import AskResult, CitationData, RetrievalEncoder, RetrievalMode, SearchResult
from .documents.records import Store
from .errors import ServiceError
from .lifecycle import ReadTimeout, read_before_deadline
from .model_session import ModelConfig, ModelSessionStore
from .retrieval.context import messages_for, prepare_context, sent_spans
from .retrieval.evidence_agent import agent_state, generate_evidence_answer
from .retrieval.generation import InvalidGroundedResponse, parse_grounded_answer
from .retrieval.model_call import ModelCallResult, ModelClient, cancellable_call
from .retrieval.search import search as search_documents
from .tracing import QueryTrace


logger = logging.getLogger(__name__)


_REFERENCE = re.compile(
    r'它|上述|前者|后者|这(?:个|些|种|项|里|时)|^(?:那|还有|如果|假如|然后|还要)|呢[？?。]*$'
    r'|\b(?:it|its|they|them|their|these|those|the former|the latter)\b|^(?:and|what about|how about)\b',
    re.IGNORECASE,
)


def _retrieval_history(question, messages):
    """Only extend a dependent query, stopping at its most recent subject.

    This is a retrieval hint. The model still gets whole exchanges and decides
    whether the new evidence answers the question or needs clarification.
    """
    turns = [m.content for m in messages if m.type == 'human']
    replies = [m.response_metadata.get('outcome') for m in messages if m.type == 'ai']
    context = []
    for previous, outcome in zip(reversed(turns), reversed(replies)):
        fragment = outcome == 'needs_clarification' and not question.rstrip().endswith(('?', '？'))
        if not fragment and not _REFERENCE.search(question.strip()):
            break
        context.insert(0, previous)
        question = previous
    # Long pronoun chains can otherwise crowd out the actual subject.
    # Keep the existing two-question budget, including the latest condition.
    return context if len(context) <= 2 else [context[0], context[-1]]


async def answer_question(
    question: str,
    document_ids: list[str] | None,
    *,
    mode: RetrievalMode,
    store: Store,
    encoder: RetrievalEncoder | None,
    trace: QueryTrace,
    sessions: ModelSessionStore,
    session_id: str | None,
    expected_revision: str | None,
    model_client: ModelClient,
    generation_enabled: bool,
    generation_strategy: str = 'fixed',
    conversation_messages=None,
    anchor_citation: CitationData | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AskResult:
    """先取本轮能用的原文。有证据才占用模型会话；每种回答协议只在这里选一次。"""
    started = time.monotonic()
    deadline = started + min(60, sessions.request_timeout(session_id))
    conversational = generation_strategy in ('fixed', 'agent')
    messages = conversation_messages or []
    history_questions = (_retrieval_history(question, messages) if conversational else
                         [m.content for m in messages if m.type == 'human'][-2:])
    if anchor_citation is not None:
        document_ids = [anchor_citation['document_id']]
        history_questions = []
        trace.record['retrieval']['source_anchor'] = {
            'document_id': anchor_citation['document_id'], 'page_number': anchor_citation['page_number'],
        }
    query = '\n'.join([*history_questions, question])
    priority = question if history_questions and mode != 'dense' and generation_strategy != 'tools' else None
    snapshot = {} if generation_strategy in ('agent', 'fixed_retry') else None
    retrieve = partial(_retrieve_before_deadline, mode=mode, store=store, encoder=encoder)
    evidence = await retrieve(query, document_ids, trace=trace, deadline=deadline,
                              priority_question=priority, snapshot=snapshot,
                              dialogue=bool(conversational and history_questions),
                              allow_single_term=bool(conversational and generation_enabled and not anchor_citation))
    retrieval_ms = (time.monotonic() - started) * 1000
    citations = _current_citations(evidence['citations'], anchor_citation)
    if not citations:
        metadata = _no_evidence_metadata(generation_strategy, evidence['outcome'], query)
        result = {**evidence, 'generation': metadata}
        trace.record['generation'].update(metadata, status='not_run_no_evidence')
        trace.record['business_response'] = result
        return result

    generation = trace.record['generation']
    with _model_session(sessions, session_id, expected_revision, generation_enabled, generation) as (config, cancel):
        model = dict(config=config, cancel_event=cancel, model_client=model_client, generation_trace=generation,
                     started=started, deadline=deadline, retrieval_ms=retrieval_ms, is_disconnected=is_disconnected,
                     conversation_messages=conversation_messages)
        if generation_strategy == 'fixed':
            result = await _generate_answer(question, citations, source_followup=anchor_citation is not None, **model)
        elif generation_strategy == 'agent':
            result = await generate_evidence_answer(question, query, citations, snapshot, retrieve=retrieve, trace=trace, **model)
        elif generation_strategy == 'fixed_retry':
            from .retrieval.fixed_retry import generate_with_retry
            result = await generate_with_retry(question, citations, snapshot, retrieve=retrieve, trace=trace, **model)
        else:  # 'tools' 是工作台保留的原生读页/检索协议。
            from .retrieval.tool_loop import generate_with_tools
            result = await generate_with_tools(question, citations, document_ids, store=store, mode=mode, encoder=encoder, **model)

    generation.update(result['generation'], response=result)
    kind = result['generation']['execution_kind']
    trace.record['evaluation'].update(kind='model_' + kind, generated_answer=result['answer'],
                                      eligible_for_live_answer_evaluation=kind == 'live' and result['outcome'] == 'answered')
    trace.record['business_response'] = result
    return result


def _current_citations(retrieved, anchor):
    """普通问答使用当前命中。指定原文的追问以该段为 [1]，同文档其他原文接在后面。"""
    if anchor is None:
        return retrieved
    citations = [{**anchor, 'citation_id': 1}]
    for item in retrieved:
        if (item['page_number'], item['quote']) != (anchor['page_number'], anchor['quote']):
            citations.append({**item, 'citation_id': len(citations) + 1})
    return citations


def _no_evidence_metadata(strategy, outcome, query):
    """各版本工作台和历史记录约定的“没有调用模型”回执。"""
    metadata = {'status': 'not_called'}
    if strategy == 'fixed_retry':
        reason = 'needs_clarification' if outcome == 'needs_clarification' else 'no_initial_evidence'
        metadata['retry'] = {'performed': False, 'model_requests': 0, 'stop_reason': reason}
    elif strategy in ('agent', 'tools'):
        state = agent_state(query) if strategy == 'agent' else {
            'mode': 'tools', 'model_rounds': 0, 'tool_calls': 0,
            'max_model_rounds': 2, 'max_tool_calls': 1, 'actions': [],
        }
        state['stop_reason'] = 'needs_clarification' if outcome == 'needs_clarification' else 'no_evidence'
        metadata['agent'] = state
    return metadata


@contextmanager
def _model_session(sessions, session_id, expected_revision, enabled, generation):
    """每轮使用一个经版本核对的配置，直到生成结束、失败或取消。"""
    if not enabled:
        raise ServiceError(503, "GENERATION_NOT_CONFIGURED", "生成总开关尚未启用；保存配置不会打开它。")
    config, cancel = sessions.acquire(session_id, expected_revision)
    try:
        generation.update(status='running', attempted=False, execution_kind='not_called', cost=None, cost_status='unknown')
        yield config, cancel
    except ServiceError as error:
        generation.update(status='cancelled' if error.code == 'MODEL_CALL_CANCELLED' else 'failed',
                          error_code=error.code, cost=None, cost_status='unknown')
        if isinstance(error, InvalidGroundedResponse):
            generation['validation_reason'] = error.reason
        raise
    finally:
        sessions.release(session_id, config)


async def retrieve_evidence(
    question: str,
    document_ids: list[str] | None,
    *,
    mode: RetrievalMode,
    store: Store,
    encoder: RetrievalEncoder | None,
    trace: QueryTrace,
) -> SearchResult:
    """/search：等待检索结束并返回证据，不检查或消费生成会话。

    这里沿用线程池的完整等待；/ask 的总时限和超时门禁由下方专用函数处理。
    两个入口没有共同的模型时限，不能为了合并代码给纯检索附加生成限制。
    """
    read_snapshot = partial(
        search_documents, store, question, document_ids,
        mode=mode, encoder=encoder, trace=trace.record["retrieval"],
    )
    result: SearchResult = await to_thread.run_sync(read_snapshot)
    trace.record["retrieval"].update(status="completed", result=result)
    trace.record["business_response"] = result
    return result


async def _generate_answer(
    question: str,
    citations: list[CitationData],
    *,
    config: ModelConfig,
    cancel_event: asyncio.Event,
    model_client: ModelClient,
    generation_trace: dict[str, Any],
    started: float,
    deadline: float,
    retrieval_ms: float,
    is_disconnected: Callable[[], Awaitable[bool]] | None,
    conversation_messages=None,
    source_followup: bool = False,
) -> AskResult:
    """预算内证据 → 模型调用 → JSON/引用校验，返回回答及生成元数据。

    会话的 acquire/release 留在主流程；这里仅补充当前 generation_trace。
    ModelClient 在实际发送边界写 attempted，调用失败也不能被记成“未调用”。
    """
    context_started = time.monotonic()
    history = None
    if conversation_messages:
        from langchain_core.messages import convert_to_openai_messages
        history = convert_to_openai_messages(conversation_messages)
    # 本轮没有一条完整引文装得下时，才从待发送的背景中删去最早一对问答。
    # 最近一对可能是“它”所指的对象，必须保留；这里重算预算，不发模型请求。
    builder = partial(messages_for, source_followup=True) if source_followup else messages_for
    while True:
        try:
            messages, sent_citations, budget = prepare_context(
                question, citations, config, history, messages_builder=builder,
                required_citation_id=1 if source_followup else None)
            break
        except ServiceError as error:
            if error.code != 'CONTEXT_BUDGET_EXCEEDED' or not history or len(history) <= 2:
                raise
            history = history[2:]
    context_ms = (time.monotonic() - context_started) * 1000
    # 记录实际装入的证据及排除原因；最终回答可能少引或拒答，不能反推模型看过哪些内容。
    if source_followup:
        budget['prompt_version'] = 'source-followup/1'
    generation_trace.update(budget)
    generation_trace.update(provider_id=config.provider_id, model=config.model,
                            config_revision=config.config_revision)

    # 本次取得的配置时限仍从请求起点计算，并受检索前确定的截止时间约束。
    call_deadline = min(deadline, started + config.timeout_seconds)
    operation = model_client.call(messages, "json", config, call_deadline, attempt=generation_trace)
    # operation 此时只是 coroutine。cancellable_call 会先检查取消/断连，再调度发送。
    try:
        call_result: ModelCallResult = await cancellable_call(operation, cancel_event, is_disconnected)
    finally:
        if generation_trace.get('attempted'):
            generation_trace['sent_spans'] = sent_spans(sent_citations)
        else:
            generation_trace.pop('sent_evidence', None)
    generation_trace.update(call_result.metadata)

    validation_started = time.monotonic()
    _, answer = parse_grounded_answer(
        call_result.content, sent_citations, trace=generation_trace, allow_short=True,
        invalid_json='生成文本不是合法 JSON。')
    metadata = {
        **call_result.metadata, "status": "completed",
        "retrieval_ms": round(retrieval_ms, 3),
        "context_ms": round(context_ms, 3),
        "generation_ms": call_result.metadata["latency_ms"],
        "validation_ms": round((time.monotonic() - validation_started) * 1000, 3),
        "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
    }
    return {**answer, "generation": metadata}


async def _retrieve_before_deadline(
    question: str,
    document_ids: list[str] | None,
    *,
    mode: RetrievalMode,
    store: Store,
    encoder: RetrievalEncoder | None,
    trace: QueryTrace,
    deadline: float,
    snapshot: dict | None = None,
    priority_question: str | None = None,
    dialogue: bool = False,
    allow_single_term: bool = False,
) -> SearchResult:
    """在绝对截止时刻前等待检索；停止等待后，读取线程仍负责自己的结束清理。"""
    # 线程只能写副本。超时响应归档后，迟到读取不能再把 trace 改成成功。
    snapshot_trace = deepcopy(trace.record["retrieval"])
    options = {}
    if snapshot is not None:
        options['snapshot'] = snapshot
    if priority_question is not None:
        options['priority_question'] = priority_question
    if dialogue and mode != 'dense':
        options['dialogue'] = True
    if allow_single_term and mode == 'lexical':
        options['allow_single_term'] = True
    read = partial(search_documents, store, question, document_ids, mode=mode, encoder=encoder,
                   trace=snapshot_trace, **options)

    def log_late_failure(error):
        logger.error("operation=late_retrieval trace_id=%s exception_type=%s",
                     trace.ident, type(error).__name__)

    try:
        result = await read_before_deadline(store, read, deadline, on_late_error=log_late_failure)
    except ReadTimeout:
        trace.record["retrieval"].update(status="failed", error_code="UPSTREAM_TIMEOUT")
        raise ServiceError(504, "UPSTREAM_TIMEOUT", "检索等待超过请求总时限；底层读取可能仍在结束，不会发送本次模型请求。") from None
    # 只有仍被等待的成功结果，才替换原 trace 中的检索部分。
    trace.record["retrieval"] = snapshot_trace
    trace.record["retrieval"].update(status="completed", result=result)
    return result
