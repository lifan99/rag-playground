"""Rank fusion and complete-span selection; no model/database dependencies."""
from ..errors import ServiceError
from ..config import RRF_CONSTANT, EVIDENCE_TOKEN_BUDGET, MAX_CITATIONS


def rrf(branches, constant=RRF_CONSTANT):
    if type(constant) is not int or constant < 1:
        raise ValueError('RRF constant must be positive')
    union = {}
    index_id = None
    for branch, candidates in branches.items():
        seen = set()
        for item in candidates:
            if index_id is None:
                index_id = item['index_id']
            if item['index_id'] != index_id:
                raise ServiceError(409, 'INDEX_MISMATCH', '检索分支来自不同索引快照。')
            key = item['chunk_id']
            if key in seen:
                continue
            seen.add(key)
            rank = len(seen)
            if key not in union:
                union[key] = {**item, 'branches': {}, 'fused_score': 0.0}
            row = union[key]
            if any(row[k] != item[k] for k in ('document_id', 'page_number', 'start_offset', 'end_offset', 'text', 'revision_id')):
                raise ServiceError(409, 'CANDIDATE_MISMATCH', '相同块身份对应不同来源内容。')
            row['branches'][branch] = {'rank': rank, 'raw_score': item['raw_score'], 'score_direction': item['score_direction']}
            row['fused_score'] += 1.0 / (constant + rank)
    for row in union.values():
        for branch in branches:
            row['branches'].setdefault(branch, None)
    return sorted(union.values(), key=lambda row: (-row['fused_score'], row['chunk_id']))


def select_spans(candidates, pages, token_count, *, budget=EVIDENCE_TOKEN_BUDGET, limit=MAX_CITATIONS):
    """One frozen source snapshot; merge only overlapping ranges of the same source."""
    if type(budget) is not int or budget < 1 or type(limit) is not int or limit < 1:
        raise ValueError('Evidence budget and limit must be positive')
    selected, decisions = [], []
    used_tokens = 0
    for candidate in candidates:
        source = (candidate['index_id'], candidate['document_id'], candidate['revision_id'], candidate['page_number'])
        start, end = candidate['start_offset'], candidate['end_offset']
        page = pages[(candidate['document_id'], candidate['page_number'])]
        if not 0 <= start < end <= len(page) or page[start:end] != candidate['text']:
            raise ServiceError(409, 'SOURCE_SPAN_INVALID', '候选块与冻结来源范围不一致。')
        decision = {'chunk_id': candidate['chunk_id']}

        # 完全覆盖的候选沿用首个已选区间的成员，不再计算预算。
        covering_span = None
        for span in selected:
            if span['source'] == source and span['start_offset'] <= start and end <= span['end_offset']:
                covering_span = span
                break
        if covering_span:
            decision.update(decision='duplicate_span', members=covering_span['members'])
            decisions.append(decision)
            continue

        overlapping_spans = []
        for span in selected:
            if span['source'] == source and start < span['end_offset'] and span['start_offset'] < end:
                overlapping_spans.append(span)
        if overlapping_spans:
            merged_start = min(start, *(span['start_offset'] for span in overlapping_spans))
            merged_end = max(end, *(span['end_offset'] for span in overlapping_spans))
            merged_text = page[merged_start:merged_end]
            merged_cost = token_count(merged_text)
            replaced_cost = sum(span['token_count'] for span in overlapping_spans)
            merged_total = used_tokens - replaced_cost + merged_cost
            if merged_total <= budget:
                # 合并后保留首个重叠区间的排序位置和来源字段，成员按块 ID 排序。
                first_position = selected.index(overlapping_spans[0])
                member_ids = {candidate['chunk_id']}
                for span in overlapping_spans:
                    member_ids.update(span['members'])
                members = sorted(member_ids)
                replacement = {
                    **overlapping_spans[0],
                    'start_offset': merged_start,
                    'end_offset': merged_end,
                    'text': merged_text,
                    'token_count': merged_cost,
                    'members': members,
                }
                remaining_spans = []
                for span in selected:
                    if span not in overlapping_spans:
                        remaining_spans.append(span)
                selected = remaining_spans
                selected.insert(first_position, replacement)
                used_tokens = merged_total
                decision.update(decision='merged', members=members)
                decisions.append(decision)
                continue
            decision['decision'] = 'merged_span_exceeds_budget'
            decisions.append(decision)
            continue

        # 新候选按完整引文计费；是否入选还受数量上限约束。
        candidate_cost = token_count(candidate['text'])
        if len(selected) >= limit:
            decision['decision'] = 'evidence_limit'
        elif used_tokens + candidate_cost > budget:
            decision['decision'] = 'budget_exceeded'
        else:
            selected.append({**candidate, 'source': source, 'token_count': candidate_cost, 'members': [candidate['chunk_id']]})
            used_tokens += candidate_cost
            decision['decision'] = 'selected'
        decisions.append(decision)
    return selected, decisions, used_tokens
