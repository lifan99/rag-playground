"""Read one index snapshot, rank evidence, return citations. No trace-store dependency."""
import json
import re
from ..config import (MAX_CITATIONS, MAX_QUERY_TERMS, MAX_SEARCH_CANDIDATES, retrieval_spec,
                      LEXICAL_LITERAL_VERSION, LEXICAL_LITERAL_MAX_LENGTH, LEXICAL_LITERAL_SUFFIXES)
from ..documents.evidence import candidate_record, decode_profile, fingerprint
from ..documents.processing import lexical_tokens
from ..documents.records import document_id
from ..errors import ServiceError
from ..lifecycle import DocumentBusy
from .fusion import rrf, select_spans
from .index import load_vectors, metadata
from .embedding import validate_vectors


_SYMBOLIC_IDENTIFIER = re.compile(r'(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)([*+#]+)')

_READY_DOCUMENT = """d.status='parsed' AND d.index_status='ready'
    AND NOT EXISTS (SELECT 1 FROM document_deletions x WHERE x.document_id=d.document_id)"""
_CHUNK_SOURCE = """FROM chunks ch JOIN documents d ON d.document_id=ch.document_id
    JOIN pages p ON p.document_id=ch.document_id AND p.page_number=ch.page_number"""


def _identifier_character(character):
    return character.isascii() and (character.isalnum() or character == '_')


def _literal_boundary(text, start, end):
    # ASCII identifier boundaries allow Chinese prose beside the literal.
    # A qualified member or a longer symbolic suffix is not this bare literal.
    if start and (_identifier_character(text[start - 1]) or text[start - 1] in '.*+#'):
        return False
    if end < len(text):
        if _identifier_character(text[end]) or text[end] in '*+#':
            return False
        if text[end] == '.' and end + 1 < len(text) and _identifier_character(text[end + 1]):
            return False
    return True


def _contains_literal(text, literal):
    start = text.find(literal)
    while start != -1:
        if _literal_boundary(text, start, start + len(literal)):
            return True
        start = text.find(literal, start + 1)
    return False


def _literal_policy(question, tokens, lexical):
    """Select the single literal eligible for an exact source-text match."""
    context = {'version': LEXICAL_LITERAL_VERSION, 'state': 'none', 'literal': None, 'folded_terms': []}
    matches = list(_SYMBOLIC_IDENTIFIER.finditer(question))
    if not matches:
        return context
    if any(len(match[0]) > LEXICAL_LITERAL_MAX_LENGTH or match[2] not in LEXICAL_LITERAL_SUFFIXES
           or not _literal_boundary(question, match.start(), match.end()) for match in matches):
        return {**context, 'state': 'unsupported'}
    if len({match[0] for match in matches}) != 1:
        return {**context, 'state': 'multiple'}
    literal, base = matches[0][0], matches[0][1]
    remainder, previous = [], 0
    for match in matches:
        remainder.extend((question[previous:match.start()], ' '))
        previous = match.end()
    remainder.append(question[previous:])
    remaining_text = ''.join(remainder)
    # Preserve existing comparison behavior if the bare base was also written.
    # This is a conservative syntactic check, not natural-language intent detection.
    if any(_literal_boundary(remaining_text, match.start(), match.end())
           for match in re.finditer(re.escape(base), remaining_text, flags=re.IGNORECASE)):
        return {**context, 'state': 'comparison'}
    folded = sorted(set(lexical_tokens(literal, lexical, query=True)) & set(tokens))
    if not folded:
        return {**context, 'state': 'unindexable'}
    return {**context, 'state': 'active', 'literal': literal, 'folded_terms': folded}


def _include_legacy_language_hits(connection, hits, scope, params, literal_policy):
    """Older indexes can omit the C++/C# token even when the stored quote contains it."""
    if not literal_policy or literal_policy['state'] != 'active':
        return hits
    literal = literal_policy['literal']
    if literal.lower() not in ('c++', 'c#'):
        return hits
    folded_term, = literal_policy['folded_terms']
    ranked_ids = {chunk_id for chunk_id, _ in hits}
    exact_ids = set()
    missing = []
    chunks = connection.execute(f'''SELECT ch.chunk_id, ch.text, ch.search_terms {_CHUNK_SOURCE}
        WHERE {_READY_DOCUMENT} {scope} AND instr(ch.text, ?) > 0 ORDER BY ch.chunk_id''', (*params, literal))
    for row in chunks:
        if not _contains_literal(row['text'], literal):
            continue
        chunk_id = row['chunk_id']
        if chunk_id in ranked_ids:
            exact_ids.add(chunk_id)
        elif len(missing) < MAX_SEARCH_CANDIDATES and folded_term not in row['search_terms'].split():
            missing.append((chunk_id, None))  # An exact stored-text hit has no BM25 score.
    if not missing:
        return hits
    exact_hits = [hit for hit in hits if hit[0] in exact_ids]
    other_hits = [hit for hit in hits if hit[0] not in exact_ids]
    return (exact_hits + missing + other_hits)[:MAX_SEARCH_CANDIDATES]


def citations(rows):
    result = []
    for citation_id, row in enumerate(rows, 1):
        result.append({
            'citation_id': citation_id,
            'document_id': row['document_id'],
            'document_title': json.loads(row['metadata_json']).get('title') or row['original_filename'],
            'page_number': row['page_number'],
            'section': row.get('source_section'),
            'document_version': row['document_version'],
            'source_url': row['source_url'],
            'quote': row['text'],
        })
    return result


def result(rows, *, clarification=False):
    if clarification:
        return {'outcome': 'needs_clarification', 'answer': '请补充具体错误码、产品名称或问题现象。',
                'follow_up_questions': ['遇到的具体错误或异常现象是什么？'], 'citations': []}
    return {'outcome': 'evidence_found' if rows else 'insufficient_evidence',
            'answer': '以下为原文证据，未进行模型生成。' if rows else '当前可检索资料中没有足够相关的原文依据。',
            'follow_up_questions': [], 'citations': citations(rows)}


def search(store, question, ids=None, *, mode='lexical', encoder=None, trace=None, snapshot=None, priority_question=None):
    if mode not in ('lexical', 'dense', 'hybrid'):
        raise ValueError('Unknown retrieval mode')
    try:
        with store.gate.operation():
            return _search(store, question, ids, mode, encoder, trace, snapshot, priority_question)
    except DocumentBusy:
        raise ServiceError(409, 'DOCUMENT_BUSY', '文档删除或索引正在进行，请稍后重试。') from None


def validate_search_scope(store, ids):
    """Check explicit IDs in caller order without reading document bodies."""
    formats = {}
    if not ids:
        return formats
    with store.connection() as db:
        db.execute('BEGIN')
        for ident in dict.fromkeys(ids):
            row = db.execute("""SELECT d.status, d.index_status, x.document_id AS deleted,
                    COALESCE(json_extract(d.metadata_json, '$.source_format'), 'pdf') AS source_format
                FROM (SELECT ? AS document_id) requested
                LEFT JOIN documents d USING(document_id)
                LEFT JOIN document_deletions x USING(document_id)""", (document_id(ident),)).fetchone()
            if row['deleted'] is not None:
                raise ServiceError(410, 'DOCUMENT_DELETED', '文档已删除或删除待完成，原文不可用。')
            if row['status'] is None:
                raise ServiceError(404, 'DOCUMENT_NOT_FOUND', '文档不存在。')
            if row['status'] != 'parsed' or row['index_status'] != 'ready':
                raise ServiceError(409, 'DOCUMENT_NOT_QUERYABLE', '指定文档尚未建立可用索引。')
            formats[ident] = row['source_format']
    return formats


def _record_scope(connection, ids, index_id, snapshot, trace):
    if trace is None and snapshot is None:
        return
    # A ready document contributes to the snapshot only if it has a retrievable chunk.
    ready = f"""FROM documents d WHERE {_READY_DOCUMENT} AND EXISTS (
        SELECT 1 FROM chunks ch JOIN pages p
        ON p.document_id=ch.document_id AND p.page_number=ch.page_number
        WHERE ch.document_id=d.document_id)"""
    if snapshot is not None and ids is None:
        ready_ids = [r[0] for r in connection.execute(f'SELECT d.document_id {ready} ORDER BY d.document_id')]
        snapshot.update(document_ids=ready_ids, index_id=index_id)
        return len(ready_ids)
    if snapshot is not None:
        snapshot.update(document_ids=sorted(set(ids)), index_id=index_id)
    if trace is not None:
        return connection.execute(f'SELECT count(*) {ready}').fetchone()[0]


def _dense_hits(connection, ids, params, scope, embedding, encoder, query_vector):
    # Corruption anywhere in the ready index invalidates dense/hybrid search.
    # Validate outside vectors in bounded batches, without fetching source text.
    if ids is not None:
        outside = connection.execute(f'''SELECT ch.vector, ch.vector_sha256 {_CHUNK_SOURCE}
            WHERE {_READY_DOCUMENT} AND ch.document_id NOT IN (SELECT value FROM json_each(?))
            ORDER BY ch.chunk_id''', params)
        while batch := outside.fetchmany(128):
            load_vectors(batch, embedding, encoder)
    rows = connection.execute(f'''SELECT ch.chunk_id, ch.vector, ch.vector_sha256 {_CHUNK_SOURCE}
        WHERE {_READY_DOCUMENT} {scope} ORDER BY ch.chunk_id''', params).fetchall()
    matrix = load_vectors(rows, embedding, encoder)
    scores = matrix @ query_vector[0]
    hits = [(row['chunk_id'], float(score)) for row, score in zip(rows, scores)]
    hits.sort(key=lambda hit: (-hit[1], hit[0]))
    return hits[:MAX_SEARCH_CANDIDATES]


def _candidate_evidence(connection, hits_by_branch):
    ids = sorted({chunk_id for hits in hits_by_branch.values() for chunk_id, _ in hits})
    if not ids:
        return {}
    rows = connection.execute(f'''SELECT ch.chunk_id, ch.document_id, ch.page_number, ch.start_offset,
        ch.end_offset, ch.text, d.original_filename, d.metadata_json, d.source_url, d.document_version,
        p.text AS page_text, e.document_id AS evidence_document_id, e.identity_version, e.source_sha256,
        e.parser_spec_json, e.page_manifest_json, e.revision_id,
        e.chunking_spec_json AS evidence_chunking_spec_json,
        CASE WHEN json_extract(d.metadata_json, '$.source_format')='docx'
             THEN json_extract(u.unit_json, '$.label') END AS source_section
        {_CHUNK_SOURCE}
        LEFT JOIN source_units u ON u.document_id=ch.document_id AND u.page_number=ch.page_number
        LEFT JOIN document_evidence e ON e.document_id=ch.document_id
        WHERE ch.chunk_id IN (SELECT value FROM json_each(?))''', (json.dumps(ids),))
    return {row['chunk_id']: dict(row) for row in rows}


def _search(store, question, ids, mode, encoder, trace, snapshot=None, priority_question=None):
    # 1. 先确认指定文档可查询，再准备查询词或查询向量。
    if trace is not None:
        trace.update(status='running', candidates=[])
    validate_search_scope(store, ids)
    if not question.strip():
        return result([], clarification=True)
    query_vector, query_token_counts = None, []
    if mode != 'lexical':
        if encoder is None:
            raise ServiceError(503, 'EMBEDDING_NOT_CONFIGURED', '本地向量模型未配置，词法仍可用。')
        query_vector, query_token_counts = encoder.encode([question], 'query')
        validate_vectors(query_vector, 1)

    # 2. 原文、词法命中和文档向量取自同一次 SQLite 读事务，避免混用不同快照。
    with store.connection() as connection:
        connection.execute('BEGIN')
        index_info = metadata(connection)
        ready_count = _record_scope(connection, ids, index_info['index_id'], snapshot, trace)
        scope = 'AND ch.document_id IN (SELECT value FROM json_each(?))' if ids is not None else ''
        params = (json.dumps(sorted(set(ids))),) if ids is not None else ()
        query_terms = lexical_tokens(question, index_info['lexical'], query=True)
        if priority_question is not None:
            current_terms = lexical_tokens(priority_question, index_info['lexical'], query=True)
            query_terms = current_terms + [term for term in query_terms if term not in current_terms]
        query_terms = query_terms[:MAX_QUERY_TERMS]
        literal_policy = _literal_policy(question, query_terms, index_info['lexical']) if mode == 'lexical' else None
        hits_by_branch = {}
        lexical_hits = []
        if mode != 'dense':
            if query_terms:
                match = ' OR '.join('"' + token.replace('"','""') + '"' for token in query_terms)
                lexical_hits = [tuple(row) for row in connection.execute(f'''SELECT ch.chunk_id, bm25(chunks_fts)
                    {_CHUNK_SOURCE} JOIN chunks_fts ON ch.chunk_id=chunks_fts.rowid
                    WHERE chunks_fts MATCH ? AND {_READY_DOCUMENT} {scope}
                    ORDER BY bm25(chunks_fts), ch.chunk_id LIMIT ?''', (match, *params, MAX_SEARCH_CANDIDATES))]
                lexical_hits = _include_legacy_language_hits(connection, lexical_hits, scope, params, literal_policy)
            hits_by_branch['lexical'] = lexical_hits
        if mode != 'lexical':
            hits_by_branch['dense'] = _dense_hits(connection, ids, params, scope, index_info['embedding'],
                                                  encoder, query_vector)
        chunks_by_id = _candidate_evidence(connection, hits_by_branch)
    config = retrieval_spec(store.chunking, mode=mode, selection=store.selection,
                            lexical=index_info['lexical'], active_chunking=index_info['chunking'])
    if any(score is None for _, score in lexical_hits):
        config['ordering'] = config['literal_policy']['legacy_completion_order']
        config['branches']['lexical'] = {
            'algorithm': 'sqlite_fts5_bm25_with_legacy_literal_completion',
            'ordering': config['ordering'],
        }
    if trace is not None:
        trace.update(config=config, config_sha256=fingerprint(config), index_id=index_info['index_id'],
                     snapshot_scope='single_active_index_sql_read_transaction', lexical_mode=index_info['lexical'],
                     query_terms=query_terms, query_input_tokens=query_token_counts, ready_document_count=ready_count,
                     literal_policy=literal_policy)
    if mode == 'lexical' and not query_terms:
        return result([], clarification=True)

    # 3. 为两路候选验证同一快照内的来源信息。
    document_profiles = {}
    branches = {}
    for branch_name, hits in hits_by_branch.items():
        verified_candidates = []
        for rank, (chunk_id, score) in enumerate(hits, 1):
            row = chunks_by_id[chunk_id]
            ident = row['document_id']
            if ident not in document_profiles:
                profile_input = dict(row)
                profile_input['chunking_spec_json'] = row['evidence_chunking_spec_json']
                document_profiles[ident] = decode_profile(profile_input)

            # 两路候选可能引用同一块：在副本上补字段，不修改共享的快照行。
            candidate_input = dict(row)
            candidate_input['rank'] = score if branch_name == 'lexical' else None
            candidate_observation = candidate_record(candidate_input, rank, document_profiles[ident])
            if branch_name == 'lexical' and score is None:
                candidate_observation['candidate_source'] = 'unindexed_exact_literal'
            identity = candidate_observation['identity']
            if identity['identity_status'] == 'invalid':
                raise ServiceError(409, 'SOURCE_IDENTITY_INVALID', '来源身份或页内位置不匹配，未返回引文。')

            candidate = dict(row)
            candidate.update(
                index_id=index_info['index_id'], revision_id=identity['revision_id'],
                raw_score=float(score) if score is not None else None,
                score_direction='lower' if branch_name == 'lexical' else 'higher',
                branch=branch_name, branch_rank=rank, observed=candidate_observation,
            )
            verified_candidates.append(candidate)
        branches[branch_name] = verified_candidates

    # 4. 词法模式按重叠词与互补规则选证据；向量/混合模式融合排名后按区间和预算选择。
    if mode == 'lexical':
        selected_evidence, observations = select_lexical(branches['lexical'], query_terms, index_info['lexical'], store.selection,
                                                        literal_policy=literal_policy)
    else:
        ranked_candidates = rrf(branches)
        page_texts = {(r['document_id'],r['page_number']):r['page_text'] for r in chunks_by_id.values()}
        selected_evidence, selection_decisions, evidence_tokens = select_spans(ranked_candidates, page_texts, encoder.token_count)
        decisions_by_chunk = {item['chunk_id']: item for item in selection_decisions}
        observations = []
        for row in ranked_candidates:
            decision = decisions_by_chunk[row['chunk_id']]
            observation = dict(row['observed'])
            observation.update(decision)
            observation['fused_score'] = row['fused_score']
            observations.append(observation)
        if trace is not None:
            branch_traces = {}
            for branch_name, candidates in branches.items():
                branch_traces[branch_name] = []
                for candidate in candidates:
                    branch_traces[branch_name].append({
                        'chunk_id': candidate['chunk_id'],
                        'rank': candidate['branch_rank'],
                        'raw_score': candidate['raw_score'],
                    })
            trace.update(evidence_tokens=evidence_tokens, branch_candidates=branch_traces)

    # 5. 返回前复查删除状态；trace 只记录本次选择，引文仍来自已选原文块。
    if store.has_deleted_documents({row['document_id'] for row in selected_evidence}):
        raise ServiceError(409, 'SOURCE_REVOKED', '来源已删除，请重新查询。')
    if trace is not None:
        trace['candidates'] = observations
        snapshot = []
        selection_fields = {'decision', 'citation_id', 'overlap_terms', 'effective_overlap_terms', 'literal_match'}
        for observation in observations:
            snapshot.append({key: value for key, value in observation.items()
                             if key not in selection_fields})
        trace['candidate_snapshot_sha256'] = fingerprint(snapshot)
    return result(selected_evidence)


def select_lexical(candidates, tokens, lexical, policy, *, literal_policy=None):
    """Apply the narrow literal exception, then retain complementary full quotes."""
    selected, observed = [], []
    active_literal = literal_policy is not None and literal_policy['state'] == 'active'
    for candidate in candidates:
        # 直接补充候选已有的观测对象；达到上限后保留其未评估状态。
        observation = candidate['observed']
        observed.append(observation)
        if len(selected) == MAX_CITATIONS:
            continue
        overlap = set(tokens) & set(lexical_tokens(candidate['text'], lexical, query=True))
        observation['overlap_terms'] = sorted(overlap)
        literal_match = False
        if active_literal:
            literal_match = _contains_literal(candidate['text'], literal_policy['literal'])
            if not literal_match:
                overlap.difference_update(literal_policy['folded_terms'])
            observation.update(literal_match=literal_match, effective_overlap_terms=sorted(overlap))
        # The threshold always uses the ORIGINAL query terms, never a reduced
        # empty query. A collapsed numeric base cannot supply the digit exception.
        if not literal_match and ((active_literal and not overlap) or len(overlap) < min(2, len(tokens))):
            has_numeric_term = any(any(character.isdigit() for character in term) for term in overlap)
            if not has_numeric_term:
                observation['decision'] = 'insufficient_term_overlap'
                continue

        duplicate = False
        for previous in selected:
            same_page = (previous['document_id'] == candidate['document_id']
                         and previous['page_number'] == candidate['page_number'])
            if not same_page:
                continue
            if (policy == 'legacy_page'
                    or candidate['text'].strip() in previous['text'].strip()
                    or previous['text'].strip() in candidate['text'].strip()):
                duplicate = True
                break
        if duplicate:
            observation['decision'] = 'duplicate_document_page'
            continue
        selected.append(candidate)
        observation.update(decision='selected', citation_id=len(selected))
    return selected, observed
