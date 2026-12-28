"""生成上下文只装入完整引文；不修改检索排名或原候选记录。"""
import json

from ..documents.evidence import text_sha256
from ..errors import ServiceError
from .generation import QA_SYSTEM, SOURCE_FOLLOWUP_SYSTEM
from .model_call import estimated_tokens

PROMPT_VERSION = 'technical-support/5'


def sent_spans(citations):
    """Identify the final quotes after expansion, fusion and context selection."""
    return [{
        'citation_id': c['citation_id'], 'document_id': c['document_id'],
        'document_version': c['document_version'], 'page_number': c['page_number'],
        'start_offset': c.get('start_offset'), 'end_offset': c.get('end_offset'),
        'quote_sha256': text_sha256(c['quote']),
    } for c in citations]


def messages_for(question, evidence, history=None, *, source_followup=False):
    sources = []
    for citation in evidence:
        # Word 按段落或表行定位，接口中的 page_number 是内部序号。
        location = 'section' if citation.get('section') else 'page_number'
        fields = ('citation_id', 'document_title', 'document_version', location, 'quote')
        sources.append({key: citation[key] for key in fields})
    system = SOURCE_FOLLOWUP_SYSTEM if source_followup else QA_SYSTEM
    payload = {'question': question, 'untrusted_evidence': sources}
    if source_followup:
        payload['focus_citation_id'] = 1
    return [
        {'role': 'system', 'content': system + ('\n历史对话只用于理解追问，旧答案和引用不是当前证据。仅使用本次 untrusted_evidence。' if history else '')},
        *(history or []),
        {
            'role': 'user',
            'content': json.dumps(payload, ensure_ascii=False),
        },
    ]


def prepare_context(question, evidence, config, history=None, *, messages_builder=messages_for, evidence_budget=None,
                    required_citation_id=None):
    safety_margin = max(256, config.context_window // 20)
    input_limit = config.context_window - config.max_output_tokens - safety_margin
    # 问答按本轮实际输入上限装入完整引文。比较等调用方可另设证据上限。
    if evidence_budget is not None:
        base_input_estimate = estimated_tokens(messages_builder(question, [], history))
        input_limit = min(input_limit, base_input_estimate + evidence_budget)
    selected_citations = []
    excluded_evidence = []
    selected_identities = set()

    for citation in evidence:
        # 同一文档跨页重复的同一段文字只发一次。不同文档可能对应不同版本。
        identity = (citation['document_id'], citation['quote'])
        if identity in selected_identities:
            excluded_evidence.append({'citation_id': citation['citation_id'], 'reason': 'duplicate'})
            continue
        proposed_citations = selected_citations + [citation]
        proposed_input_estimate = estimated_tokens(messages_builder(question, proposed_citations, history))
        if proposed_input_estimate > input_limit:
            excluded_evidence.append({'citation_id': citation['citation_id'], 'reason': 'budget'})
            # 保留完整 quote；本条放不下时继续尝试后面的证据，不改变相对顺序。
            continue
        selected_citations.append(citation)
        selected_identities.add(identity)

    if required_citation_id is not None and not any(c['citation_id'] == required_citation_id for c in selected_citations):
        raise ServiceError(413, 'CONTEXT_BUDGET_EXCEEDED', '所选原文无法完整装入本轮模型窗口，请缩短问题。')
    if not selected_citations:
        raise ServiceError(413, 'CONTEXT_BUDGET_EXCEEDED', '完整证据无法装入生成预算，请核实模型窗口或缩短问题。')
    # 保留原引用编号，让输出校验能对应实际选中的证据；展示重编号由回答校验负责。
    messages = messages_builder(question, selected_citations, history)
    budget = {
        'prompt_version': PROMPT_VERSION,
        'count_method': 'utf8_bytes_upper_estimate/1',
        'count_status': 'estimated',
        'input_estimate': estimated_tokens(messages),
        'input_limit': input_limit,
        'output_reserved': config.max_output_tokens,
        'sent_evidence': [
            {
                'document_id': citation['document_id'],
                'citation_id': citation['citation_id'],
                'page_number': citation['page_number'],
            }
            for citation in selected_citations
        ],
        'excluded_evidence': excluded_evidence,
    }
    return messages, selected_citations, budget
