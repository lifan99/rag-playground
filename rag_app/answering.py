"""问答用例，不读取 HTTP 请求，也不持有模型凭据的生命周期。

先读 answer_question：检索 → 无证据早返回 → 占用会话 → 生成 → 释放 → 记录结果。
模型阶段的细节在 _generate_answer；线程与截止时间的细节在 _retrieve_before_deadline。
retrieve_evidence 是 /search 的入口，只返回原文证据，不进入生成流程。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from functools import partial
from typing import Any

from anyio import to_thread

from .contracts import AskResult, CitationData, RetrievalEncoder, RetrievalMode, SearchResult
from .documents.records import Store
from .errors import ServiceError
from .model_session import ModelConfig, ModelSessionStore
from .retrieval.context import messages_for, prepare_context
from .retrieval.generation import InvalidGroundedResponse, grounded_response, response_shape
from .retrieval.model_call import ModelCallResult, ModelClient, cancellable_call
from .retrieval.search import search as search_documents
from .tracing import QueryTrace


logger = logging.getLogger(__name__)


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
    """执行一次问答，负责会话占用/释放和最终业务、trace 状态。

    API 层负责输入校验和 HTTP 错误转换；本函数让失败继续向上传播。
    模拟测试只替换 model_client 的传输，仍经过相同的预算和引用校验。
    """
    # 1. 时限从检索前开始。这里只读取配置的时限，不验证版本、不续期或占用会话。
    started = time.monotonic()
    deadline = started + min(60, sessions.request_timeout(session_id))
    # 只取最近两次用户问题补充追问主题；历史助手答案不参与检索拼接，避免旧结论影响召回。
    prior_questions = [m.content for m in (conversation_messages or []) if m.type == 'human'][-2:]
    if anchor_citation is not None:
        # 指定旧引文时，当前追问只在这份资料里补查，避免最近聊过的另一份手册抢占证据。
        document_ids = [anchor_citation['document_id']]
        prior_questions = []
        trace.record['retrieval']['source_anchor'] = {
            'document_id': anchor_citation['document_id'], 'page_number': anchor_citation['page_number'],
        }
    retrieval_question = '\n'.join([*prior_questions, question])
    # 只在词法选词时优先保留本轮问题，向量检索仍使用完整的追问上下文。
    priority = question if prior_questions and generation_strategy in ('fixed', 'fixed_retry', 'agent') and mode != 'dense' else None
    snapshot = {} if generation_strategy == 'fixed_retry' else None
    evidence = await _retrieve_before_deadline(
        retrieval_question, document_ids, mode=mode, store=store, encoder=encoder,
        trace=trace, deadline=deadline, **({"snapshot": snapshot} if snapshot is not None else {}),
        **({"priority_question": priority} if priority is not None else {}),
    )
    retrieval_ms = (time.monotonic() - started) * 1000
    record = trace.record
    if evidence["outcome"] != "evidence_found" and anchor_citation is None:
        # 无证据时不要求模型配置；业务响应与诊断状态的名称各按已有契约保留。
        record["generation"]["status"] = "not_run_no_evidence"
        result: AskResult = {**evidence, "generation": {"status": "not_called"}}
        if generation_strategy == 'fixed_retry':
            result['generation']['retry'] = {'performed': False, 'model_requests': 0, 'stop_reason': 'needs_clarification' if evidence['outcome'] == 'needs_clarification' else 'no_initial_evidence'}
            record['generation']['retry'] = result['generation']['retry']
        elif generation_strategy in ('tools', 'agent'):
            rounds, tools = (2, 1) if generation_strategy == 'tools' else (3, 3)
            state = {'mode': generation_strategy, 'model_rounds': 0, 'tool_calls': 0,
                     'max_model_rounds': rounds, 'max_tool_calls': tools, 'actions': [],
                     'stop_reason': 'needs_clarification' if evidence['outcome'] == 'needs_clarification' else 'no_evidence'}
            result['generation']['agent'] = state
            record['generation']['agent'] = state
        record["business_response"] = result
        return result

    # 2. 有证据才检查生成开关，并原子比较 revision、占用会话。
    # acquire 返回本次固定的配置快照与取消信号；不在这里重新校验或猜测新版本。
    if not generation_enabled:
        raise ServiceError(503, "GENERATION_NOT_CONFIGURED", "生成总开关尚未启用；保存配置不会打开它。")
    config, cancel_event = sessions.acquire(session_id, expected_revision)
    generation_trace = record["generation"]
    generation_trace.update(status="running", attempted=False, execution_kind="not_called",
                            cost=None, cost_status="unknown")
    try:
        # 3. 生成步骤只使用已取得的配置。失败照常抛出，不能返回半份成功结果。
        common = dict(config=config, cancel_event=cancel_event, model_client=model_client,
                      generation_trace=generation_trace, started=started, deadline=deadline,
                      retrieval_ms=retrieval_ms, is_disconnected=is_disconnected)
        if conversation_messages:
            common['conversation_messages'] = conversation_messages
        if generation_strategy == 'fixed':
            citations: list[CitationData] = evidence['citations']
            if anchor_citation is not None:
                # 历史的显示编号仅在旧轮有效。本轮把所选原文固定为 [1]，同文档补充原文另行编号。
                focused: list[CitationData] = [{**anchor_citation, 'citation_id': 1}]
                for citation in citations:
                    if citation['page_number'] == anchor_citation['page_number'] and citation['quote'] == anchor_citation['quote']:
                        continue
                    focused.append({**citation, 'citation_id': len(focused) + 1})
                citations = focused
            result = await _generate_answer(question, citations, source_followup=anchor_citation is not None, **common)
        elif generation_strategy == 'fixed_retry':
            from .retrieval.fixed_retry import generate_with_retry
            result = await generate_with_retry(question, evidence['citations'], snapshot,
                retrieve=_retrieve_before_deadline, trace=trace, store=store, mode=mode, encoder=encoder, **common)
        else:
            # Optional dependency is loaded only for an explicitly selected tool mode.
            from .retrieval.tool_loop import generate_with_tools
            result = await generate_with_tools(
                question, evidence["citations"], document_ids, strategy=generation_strategy,
                store=store, mode=mode, encoder=encoder, **common)
    except ServiceError as error:
        generation_trace.update(
            status="cancelled" if error.code == "MODEL_CALL_CANCELLED" else "failed",
            error_code=error.code, cost=None, cost_status="unknown",
        )
        if isinstance(error, InvalidGroundedResponse):
            # 只记校验器给出的固定原因，不记录未通过校验的模型原文。
            generation_trace["validation_reason"] = error.reason
        raise
    finally:
        # 包括任务取消、预算失败和输出不合法。会话已被清除/替换时，release 不会动新配置。
        sessions.release(session_id, config)

    # 4. 保存正常完成的业务响应；仅 live 且 answered 标为可评测，本处不执行评分。
    metadata = result["generation"]
    generation_trace.update(metadata, response=result)
    execution_kind = metadata["execution_kind"]
    record["evaluation"].update(
        kind="model_" + execution_kind, generated_answer=result["answer"],
        eligible_for_live_answer_evaluation=execution_kind == "live" and result["outcome"] == "answered",
    )
    record["business_response"] = result
    return result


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
    call_result: ModelCallResult = await cancellable_call(operation, cancel_event, is_disconnected)
    generation_trace.update(call_result.metadata)

    validation_started = time.monotonic()
    try:
        payload = json.loads(call_result.content)
    except (ValueError, TypeError):
        raise ServiceError(502, "GENERATION_INVALID_OUTPUT", "生成文本不是合法 JSON。") from None
    # 只允许引用实际发送的证据；页码、标题和 quote 从本地证据取，不能相信模型自报。
    try:
        answer = grounded_response(payload, sent_citations, allow_short=source_followup)
    except InvalidGroundedResponse:
        generation_trace["validation_shape"] = response_shape(payload)
        raise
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
) -> SearchResult:
    """在绝对截止时刻前等待检索；停止等待后，读取线程仍负责自己的结束清理。"""
    # 线程只能写副本。超时响应归档后，迟到读取不能再把 trace 改成成功。
    snapshot_trace = deepcopy(trace.record["retrieval"])
    # 在提交前占用门禁：连排队期间都不能允许删除/重建抢先通过。
    store.gate.enter()

    def read_snapshot() -> SearchResult:
        try:
            return search_documents(store, question, document_ids,
                                    mode=mode, encoder=encoder, trace=snapshot_trace,
                                    **({"snapshot": snapshot} if snapshot is not None else {}),
                                    **({"priority_question": priority_question} if priority_question is not None else {}))
        finally:
            # 不能放在外层 await 的 finally：请求先超时，线程却可能仍在读资料。
            store.gate.leave()

    try:
        retrieval_future = asyncio.get_running_loop().run_in_executor(None, read_snapshot)
    except BaseException:
        # 提交本身失败，线程没有接手门禁；由提交方释放后原样抛出，包括取消。
        store.gate.leave()
        raise

    def log_late_failure(done: asyncio.Future[SearchResult]) -> None:
        # 已放弃等待的异常仍需被取出并定位；成功结果和 trace 副本都不再发布。
        if done.cancelled():
            return
        error = done.exception()
        if error is not None:
            # 这里关联的是查询，不是文档；异常消息可能含正文或凭据，不能写入日志。
            logger.error("operation=late_retrieval trace_id=%s exception_type=%s",
                         trace.ident, type(error).__name__)

    try:
        async with asyncio.timeout_at(deadline):
            # shield 保留底层 future；它不延长请求时限，也不表示取消了线程。
            result = await asyncio.shield(retrieval_future)
    except TimeoutError:
        retrieval_future.add_done_callback(log_late_failure)
        trace.record["retrieval"].update(status="failed", error_code="UPSTREAM_TIMEOUT")
        raise ServiceError(504, "UPSTREAM_TIMEOUT", "检索等待超过请求总时限；底层读取可能仍在结束，不会发送本次模型请求。") from None
    except asyncio.CancelledError:
        retrieval_future.add_done_callback(log_late_failure)
        raise
    # 只有仍被等待的成功结果，才替换原 trace 中的检索部分。
    trace.record["retrieval"] = snapshot_trace
    trace.record["retrieval"].update(status="completed", result=result)
    return result
