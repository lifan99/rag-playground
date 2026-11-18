"""Fixed RAG with one grounded follow-up search; no tool loop or implicit retries."""
import json
import time
from copy import deepcopy

from ..errors import ServiceError
from ..tracing import QueryTrace
from .context import prepare_context, messages_for
from .generation import grounded_response, InvalidGroundedResponse
from .model_call import cancellable_call

SECTIONS = {'possible_causes': '原因 背景 cause background', 'steps': '检查 处理 check recovery', 'verification': '验证 verification'}
RETRY_PROMPT = '''
如果证据不足但有与问题直接相关的原文线索，可在 insufficient_evidence 中增加 retry_plan：
{"anchors":[{"citation_id":1,"text":"原文中的组件或错误名"}],"missing_sections":["steps","verification"]}。
最多两个2至80字符的锚点，必须逐字来自本次引文。缺失部分只能为 possible_causes、steps、verification。
没有相关线索时不要提出计划；缺用户环境时先澄清。answered 和 needs_clarification 不得带计划。
不输出思考过程，不指定文档、路径、URL或工具。'''


def retry_messages(question, evidence, history=None):
    messages = messages_for(question, evidence, history)
    messages[0] = {**messages[0], 'content': messages[0]['content'] + RETRY_PROMPT}
    return messages


def plan_query(payload, sent):
    plan = payload.get('retry_plan')
    if 'retry_plan' not in payload:
        return None, []
    def reject():
        raise InvalidGroundedResponse('retry_plan_invalid')
    if payload.get('outcome') != 'insufficient_evidence' or type(plan) is not dict or set(plan) != {'anchors', 'missing_sections'}:
        reject()
    anchors, missing = plan['anchors'], plan['missing_sections']
    if type(anchors) is not list or not 1 <= len(anchors) <= 2 or type(missing) is not list or not missing:
        reject()
    if any(type(s) is not str or s not in SECTIONS for s in missing) or len(set(missing)) != len(missing):
        reject()
    # 补查锚点只能逐字来自实际发送的引文，不能让模型自造检索线索或扩大文档范围。
    by_id = {c['citation_id']: c for c in sent}
    texts, ids = [], []
    for anchor in anchors:
        if type(anchor) is not dict or set(anchor) != {'citation_id', 'text'}:
            reject()
        ident, text = anchor['citation_id'], anchor['text']
        if type(ident) is not int or ident not in by_id or type(text) is not str or not 2 <= len(text.strip()) <= 80 or text != text.strip() or text not in by_id[ident]['quote']:
            reject()
        texts.append(text)
        ids.append(ident)
    query = ' '.join(dict.fromkeys(texts)) + ' ' + ' '.join(SECTIONS[s] for s in missing)
    if len(query) > 500:
        reject()
    return query, ids


def merge_evidence(first, second, anchors):
    # 先保留解释补查缘由的锚点，再放新证据；编号随本轮合并重建，不能沿用旧编号解释结果。
    ordered = [c for c in first if c['citation_id'] in anchors] + second + [c for c in first if c['citation_id'] not in anchors]
    merged, new_ids = [], set()
    for item in ordered:
        same_page = lambda c: (c['document_id'], c['page_number']) == (item['document_id'], item['page_number'])
        if any(same_page(c) and item['quote'] in c['quote'] for c in merged):
            continue
        if len(merged) == 5:
            break
        is_new = not any(same_page(c) and item['quote'] in c['quote'] for c in first)
        entry = {**item, 'citation_id': len(merged) + 1}
        merged.append(entry)
        if is_new:
            new_ids.add(entry['citation_id'])
    return merged, new_ids


def usage_summary(rounds):
    attempted = [r for r in rounds if r.get('attempted')]
    known = [r['usage'] for r in attempted if r.get('usage_status') == 'reported' and r.get('usage')]
    totals = {key: sum(r[key] for r in known) for key in ('input_tokens', 'output_tokens')}
    complete = bool(attempted) and len(known) == len(attempted)
    return dict(usage=totals if complete else None, usage_status='reported' if complete else 'unknown',
                known_usage=totals, attempts_without_complete_usage=len(attempted)-len(known),
                cost=None, cost_status='unknown')


async def generate_with_retry(question, citations, snapshot, *, retrieve, trace, store, mode, encoder,
                              config, cancel_event, model_client, generation_trace, started, deadline,
                              retrieval_ms, is_disconnected, conversation_messages=None):
    deadline = min(deadline, started + config.timeout_seconds)
    rounds, sources = [], []
    state = {'performed': False, 'model_requests': 0, 'stop_reason': 'running'}
    generation_trace.update(retry=state, rounds=rounds, sent_evidence=sources)
    first_retrieval = deepcopy(trace.record['retrieval'])
    first_retrieval['elapsed_ms'] = round(retrieval_ms, 3)
    trace.record['retrieval']['rounds'] = [first_retrieval]
    history = None
    if conversation_messages:
        from langchain_core.messages import convert_to_openai_messages
        history = convert_to_openai_messages(conversation_messages)

    async def active():
        if cancel_event.is_set() or (is_disconnected and await is_disconnected()):
            raise ServiceError(409, 'MODEL_CALL_CANCELLED', '已停止本次问答。')
        if time.monotonic() >= deadline:
            raise ServiceError(504, 'UPSTREAM_TIMEOUT', '本次问答已达到总时限。')

    def context(items, first):
        return prepare_context(question, items, config, history,
            messages_builder=retry_messages if first else messages_for)

    async def call(prepared, until, first):
        await active()
        messages, sent, budget = prepared
        attempt = {'attempted': False, 'execution_kind': 'not_called', **budget}
        attempt['prompt_version'] = 'technical-support-retry/1' if first else budget['prompt_version']
        rounds.append(attempt)
        for source in budget['sent_evidence']:
            if source not in sources:
                sources.append(source)
        generation_trace.update(provider_id=config.provider_id, model=config.model, config_revision=config.config_revision)
        try:
            response = await cancellable_call(model_client.call(messages, 'json', config, until, attempt=attempt), cancel_event, is_disconnected)
            attempt.update(response.metadata)
            try:
                payload = json.loads(response.content)
            except (ValueError, TypeError):
                raise InvalidGroundedResponse('response_not_json') from None
            answer = grounded_response(payload, sent)
            return payload, answer, sent
        finally:
            state['model_requests'] = sum(bool(r.get('attempted')) for r in rounds)
            generation_trace.update(usage_summary(rounds), attempted=bool(state['model_requests']),
                execution_kind=attempt.get('execution_kind', 'not_called'))

    def finish(answer, reason):
        state['stop_reason'] = reason
        metadata = {**usage_summary(rounds), 'retry': state, 'rounds': rounds, 'status': 'completed',
                    'attempted': bool(state['model_requests']), 'execution_kind': rounds[-1].get('execution_kind', 'not_called'),
                    'retrieval_ms': round(retrieval_ms, 3), 'elapsed_ms': round((time.monotonic()-started)*1000, 3)}
        return {**answer, 'generation': metadata}

    try:
        payload, initial_answer, sent = await call(context(citations, True), deadline, True)
        query, anchors = plan_query(payload, sent)
        if query is not None:
            state['missing_sections'] = payload['retry_plan']['missing_sections']
        if initial_answer['outcome'] != 'insufficient_evidence':
            return finish(initial_answer, 'answered_initially' if initial_answer['outcome'] == 'answered' else 'needs_clarification')
        if query is None:
            return finish(initial_answer, 'no_grounded_anchor')
        if ' '.join(query.split()).casefold() == ' '.join(question.split()).casefold():
            return finish(initial_answer, 'query_unchanged')
        await active()
        if deadline - time.monotonic() < 10:
            return finish(initial_answer, 'insufficient_time')
        stage_deadline = min(deadline, time.monotonic() + 20)
        # 补查沿用首轮的文档集合，完成后还要核对索引 ID，避免混用两次不同的来源快照。
        second_trace, second_snapshot = QueryTrace('/ask'), {}
        state['performed'] = True
        retrieval_started = time.monotonic()
        try:
            extra = await cancellable_call(retrieve(query, snapshot['document_ids'], mode=mode, store=store,
                encoder=encoder, trace=second_trace, deadline=min(stage_deadline, time.monotonic()+5), snapshot=second_snapshot), cancel_event, is_disconnected)
        finally:
            second_trace.record['retrieval']['elapsed_ms'] = round((time.monotonic()-retrieval_started)*1000, 3)
            trace.record['retrieval']['rounds'].append(second_trace.record['retrieval'])
        if second_snapshot.get('index_id') != snapshot.get('index_id'):
            raise ServiceError(409, 'SOURCE_IDENTITY_INVALID', '补查期间索引已变化，请重新提问。')
        merged, new_ids = merge_evidence(sent, extra['citations'], anchors)
        if not new_ids:
            return finish(initial_answer, 'no_new_evidence')
        prepared = context(merged, False)
        # 检索到新内容仍不代表模型能收到；预算排除全部新证据时，保留首轮拒答而不再调用。
        if not any(c['citation_id'] in new_ids for c in prepared[1]):
            return finish(initial_answer, 'new_evidence_excluded_by_budget')
        await active()
        if stage_deadline - time.monotonic() < 5:
            return finish(initial_answer, 'insufficient_time')
        final_payload, answer, _ = await call(prepared, stage_deadline, False)
        if 'retry_plan' in final_payload:
            raise InvalidGroundedResponse('retry_plan_after_retry')
        return finish(answer, {'answered': 'answered_after_retry', 'needs_clarification': 'needs_clarification'}.get(answer['outcome'], 'still_insufficient'))
    except BaseException as error:
        state['stop_reason'] = getattr(error, 'code', 'cancelled')
        raise
