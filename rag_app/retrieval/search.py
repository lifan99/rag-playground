"""Read one index snapshot, rank evidence, return citations. No trace-store dependency."""
import json
import re
from functools import lru_cache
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
_IDENTIFIERS = re.compile(r'[a-z0-9]+(?:[-_./:][a-z0-9]+)*', re.I | re.ASCII)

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
    # A single letter with a suffix may be absent from some or all indexed chunks.
    check_source = len(base) == 1 and base.isalpha()
    if not folded and (not check_source or len(tokens) == MAX_QUERY_TERMS):
        return {**context, 'state': 'unindexable'}
    return {**context, 'state': 'active', 'literal': literal, 'folded_terms': folded,
            'check_source': check_source}


def _include_unindexed_symbols(connection, hits, scope, params, literal_policy):
    """Complete a symbolic lookup when the active index has no token for it."""
    if not literal_policy or not literal_policy.get('check_source'):
        return hits
    literal = literal_policy['literal']
    folded_terms = set(literal_policy['folded_terms'])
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
        elif len(missing) < MAX_SEARCH_CANDIDATES and folded_terms.isdisjoint(row['search_terms'].split()):
            missing.append((chunk_id, None))  # An exact stored-text hit has no BM25 score.
        if not hits and len(missing) == MAX_SEARCH_CANDIDATES:
            break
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
            # Legacy callers can supply display-only rows. Never invent a
            # location for such quotes or infer it from the first occurrence.
            **{key: row[key] for key in ('start_offset', 'end_offset') if key in row},
        })
    return result


def result(rows, *, clarification=False):
    if clarification:
        return {'outcome': 'needs_clarification', 'answer': '请补充要查的对象或具体问题。',
                'follow_up_questions': ['你想了解什么内容？'], 'citations': []}
    return {'outcome': 'evidence_found' if rows else 'insufficient_evidence',
            'answer': '以下为原文证据，未进行模型生成。' if rows else '当前可检索资料中没有足够相关的原文依据。',
            'follow_up_questions': [], 'citations': citations(rows)}


def search(store, question, ids=None, *, mode='lexical', encoder=None, trace=None, snapshot=None,
           priority_question=None, allow_single_term=False, dialogue=False):
    if mode not in ('lexical', 'dense', 'hybrid'):
        raise ValueError('Unknown retrieval mode')
    try:
        with store.gate.operation():
            return _search(store, question, ids, mode, encoder, trace, snapshot, priority_question,
                           allow_single_term, dialogue)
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


def _compound_identifier(question, terms, lexical):
    """One punctuated alphanumeric name. Multiple names may be a comparison."""
    names = {m[0].lower() for m in _IDENTIFIERS.finditer(question)
             if not m[0].isalnum() and any(c.isalpha() for c in m[0]) and any(c.isdigit() for c in m[0])}
    if len(names) != 1:
        return None
    name, = names
    if len(name) > LEXICAL_LITERAL_MAX_LENGTH:
        return None
    folded = set(lexical_tokens(name, lexical, query=True))
    if not folded or not folded.issubset(terms):
        return None
    return name, folded


def _whole_name(name):
    # Chinese text can touch an identifier. Reject suffixes and prefixes of longer names.
    return re.compile(r'(?<![a-z0-9_])(?<![a-z0-9][-./:])' + re.escape(name)
                      + r'(?![a-z0-9_]|[-./:][a-z0-9])', re.I | re.ASCII)


def _ranked_hits(connection, query_terms, scope, params, *, identifier, editions, question, focus_terms=()):
    """Rank within the authorized FTS rows, before applying the candidate limit."""
    if not query_terms:
        return []
    match = ' OR '.join('"' + token.replace('"', '""') + '"' for token in query_terms)
    source = f"""{_CHUNK_SOURCE} JOIN chunks_fts ON ch.chunk_id=chunks_fts.rowid
        WHERE chunks_fts MATCH ? AND {_READY_DOCUMENT} {scope}"""
    args = (match, *params, MAX_SEARCH_CANDIDATES)
    exact = '0'
    current = set(focus_terms)
    background = set(query_terms) - current
    focus = '0'
    reserve = ''
    if current and background:
        # A follow-up needs both its subject and its new condition. Keep joint
        # matches first, then one hit from each side before applying LIMIT.
        def coverage(terms):
            words = terms.split()
            if current.isdisjoint(words):
                return 0
            return 1 if background.isdisjoint(words) else 2

        connection.create_function('coverage', 1, coverage, deterministic=True)
        focus = 'coverage(ch.search_terms)'
        reserve = """CASE WHEN focused = 2 OR row_number() OVER (
            PARTITION BY focused ORDER BY complete DESC, preferred DESC, score, chunk_id
        ) = 1 THEN 0 ELSE 1 END,"""
    if identifier:
        pattern = _whole_name(identifier[0])
        connection.create_function('complete_name', 1, lambda s: bool(pattern.search(s)), deterministic=True)
        exact = 'complete_name(ch.text)'
    if editions:
        # Give each matching document a first chance. A repeated page in one edition
        # must not crowd every other edition out of the model's evidence window.
        @lru_cache(maxsize=128)
        def requested_version(version):
            return bool(version and _whole_name(version).search(question))

        connection.create_function('requested_version', 1, requested_version, deterministic=True)
    if editions or reserve:
        preferred = 'requested_version(d.document_version)' if editions else '0'
        sql = f"""WITH hits AS MATERIALIZED (
            SELECT ch.chunk_id, ch.document_id, bm25(chunks_fts) AS score,
                   nullif(d.document_version, '') AS edition,
                   {exact} AS complete, {preferred} AS preferred, {focus} AS focused
            {source}
        ), numbered AS (
            SELECT *, min(edition) OVER () != max(edition) OVER () AS competing,
            row_number() OVER (
                PARTITION BY document_id ORDER BY complete DESC, focused DESC, score, chunk_id
            ) AS position FROM hits
        )
        SELECT chunk_id, score FROM numbered
        ORDER BY complete DESC, preferred DESC, {reserve} focused DESC,
                 CASE WHEN competing AND position > 1 THEN 1 ELSE 0 END, score, chunk_id LIMIT ?"""
    else:
        priority = 'complete_name(ch.text) DESC,' if identifier else ''
        sql = f"""SELECT ch.chunk_id, bm25(chunks_fts) {source}
            ORDER BY {priority} bm25(chunks_fts), ch.chunk_id LIMIT ?"""
    return [tuple(row) for row in connection.execute(sql, args)]


def _has_editions(connection, ids, params):
    if ids is not None and len(ids) < 2:
        return False
    scope = 'AND d.document_id IN (SELECT value FROM json_each(?))' if ids is not None else ''
    versions = connection.execute(f"""SELECT 1 FROM documents d
        WHERE d.document_version IS NOT NULL AND d.document_version != '' AND {_READY_DOCUMENT}
        {scope} LIMIT 1""", params)
    return versions.fetchone() is not None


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
        e.chunking_spec_json, json_extract(u.unit_json, '$.kind') AS source_kind,
        CASE WHEN json_extract(d.metadata_json, '$.source_format') != 'pdf'
             THEN json_extract(u.unit_json, '$.label') END AS source_section
        {_CHUNK_SOURCE}
        LEFT JOIN source_units u ON u.document_id=ch.document_id AND u.page_number=ch.page_number
        LEFT JOIN document_evidence e ON e.document_id=ch.document_id
        WHERE ch.chunk_id IN (SELECT value FROM json_each(?))''', (json.dumps(ids),))
    return {row['chunk_id']: dict(row) for row in rows}


def _verified_branches(hits_by_branch, chunks_by_id, index_id):
    """A chunk can rank twice in a hybrid search. Verify its source once; keep both ranks."""
    profiles = {}
    verified = {}
    branches = {}
    for branch_name, hits in hits_by_branch.items():
        lexical = branch_name == 'lexical'
        candidates = []
        for rank, (chunk_id, score) in enumerate(hits, 1):
            row = chunks_by_id[chunk_id]
            bm25_score = score if lexical else None
            if chunk_id not in verified:
                doc = row['document_id']
                if doc not in profiles:
                    profiles[doc] = decode_profile(row)
                source = candidate_record({**row, 'rank': bm25_score}, rank, profiles[doc])
                if source['identity']['identity_status'] == 'invalid':
                    raise ServiceError(409, 'SOURCE_IDENTITY_INVALID', '来源身份或页内位置不匹配，未返回引文。')
                verified[chunk_id] = source

            observation = {**verified[chunk_id], 'candidate_rank': rank, 'bm25_score': bm25_score}
            if lexical and score is None:
                observation['candidate_source'] = 'unindexed_exact_literal'
            # A Word table row is one assertion with its own keys and headers.
            # Keep the verified chunk in diagnostics, but select and budget the
            # entire stored row for quoting, even for older split indexes.
            if row['source_kind'] == 'table_row' and row['text'] != row['page_text']:
                row = {**row, 'text': row['page_text'], 'start_offset': 0, 'end_offset': len(row['page_text'])}
                observation['quote_range'] = [0, row['end_offset']]
            candidates.append({
                **row, 'index_id': index_id, 'revision_id': observation['identity']['revision_id'],
                'branch': branch_name, 'branch_rank': rank, 'raw_score': score,
                'score_direction': 'lower' if lexical else 'higher', 'observed': observation,
            })
        branches[branch_name] = candidates
    return branches


def _select_fused(branches, chunks_by_id, token_count, trace):
    ranked = rrf(branches)
    pages = {(row['document_id'], row['page_number']): row['page_text'] for row in chunks_by_id.values()}
    selected, decisions, evidence_tokens = select_spans(ranked, pages, token_count)
    if trace is None:
        return selected, []
    trace['evidence_tokens'] = evidence_tokens
    trace['branch_candidates'] = {
        name: [{'chunk_id': c['chunk_id'], 'rank': c['branch_rank'], 'raw_score': c['raw_score']} for c in candidates]
        for name, candidates in branches.items()
    }
    # select_spans produces one decision for each candidate in rank order.
    observations = [{**row['observed'], **decision, 'fused_score': row['fused_score']}
                    for row, decision in zip(ranked, decisions, strict=True)]
    return selected, observations


def _search(store, question, ids, mode, encoder, trace, snapshot=None, priority_question=None,
            allow_single_term=False, dialogue=False):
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
        current_terms = query_terms
        if priority_question is not None:
            current_terms = lexical_tokens(priority_question, index_info['lexical'], query=True)
            query_terms = current_terms + [term for term in query_terms if term not in current_terms]
        query_terms = query_terms[:MAX_QUERY_TERMS]
        focus = priority_question or question
        literal_policy = _literal_policy(focus, query_terms, index_info['lexical']) if mode == 'lexical' else None
        identifier = (_compound_identifier(focus, query_terms, index_info['lexical'])
                      if mode == 'lexical' else None)
        editions = mode == 'lexical' and _has_editions(connection, ids, params)
        # Scope constrains the SQL. Its spelling must not change relevance.
        # Never rescue a missing identifier by its suffix or a generic word.
        allow_single_term = bool(allow_single_term and mode == 'lexical'
                                 and literal_policy['state'] == 'none'
                                 and not any(c.isdigit() for c in focus))
        # A reference consisting of a single Chinese character may have no
        # bigrams. In that case its entire searchable content is the subject.
        weak_terms = query_terms if dialogue and not current_terms else current_terms
        fallback_terms = set(weak_terms[:MAX_QUERY_TERMS]) if allow_single_term else set()
        hits_by_branch = {}
        if mode != 'dense':
            hits = _ranked_hits(connection, query_terms, scope, params, identifier=identifier,
                                editions=editions, question=focus,
                                focus_terms=current_terms[:MAX_QUERY_TERMS] if dialogue else ())
            hits_by_branch['lexical'] = _include_unindexed_symbols(connection, hits, scope, params, literal_policy)
        if mode != 'lexical':
            hits_by_branch['dense'] = _dense_hits(connection, ids, params, scope, index_info['embedding'],
                                                  encoder, query_vector)
        chunks_by_id = _candidate_evidence(connection, hits_by_branch)
    if trace is not None:
        config = retrieval_spec(store.chunking, mode=mode, selection=store.selection,
                                lexical=index_info['lexical'], active_chunking=index_info['chunking'])
        if fallback_terms:
            config['single_term_fallback'] = 'first_per_visible_document_if_no_strong_current_match'
        if dialogue:
            config['dialogue'] = 'joint_then_first_current_and_subject'
        if identifier or editions:
            priorities = (['complete_identifier_first'] if identifier else []) + (
                ['requested_version_first', 'first_match_per_document'] if editions else [])
            config['ordering'] = priorities + config['ordering']
            config['branches']['lexical']['ordering'] = config['ordering']
        if any(score is None for _, score in hits_by_branch.get('lexical', ())):
            config['ordering'] = config['literal_policy']['legacy_completion_order']
            config['branches']['lexical'] = {
                'algorithm': 'sqlite_fts5_bm25_with_legacy_literal_completion',
                'ordering': config['ordering'],
            }
        trace.update(config=config, config_sha256=fingerprint(config), index_id=index_info['index_id'],
                     snapshot_scope='single_active_index_sql_read_transaction', lexical_mode=index_info['lexical'],
                     query_terms=query_terms, query_input_tokens=query_token_counts, ready_document_count=ready_count,
                     literal_policy=literal_policy)
    if mode == 'lexical' and not query_terms and not (literal_policy or {}).get('check_source'):
        return result([], clarification=True)

    # 3. 核验来源后按分支策略选原文。混合检索中同一块共享身份，保留各自的排名和分数。
    branches = _verified_branches(hits_by_branch, chunks_by_id, index_info['index_id'])
    if mode == 'lexical':
        selected_evidence, observations = select_lexical(
            branches['lexical'], query_terms, index_info['lexical'], store.selection,
            literal_policy=literal_policy, identifier=identifier, fallback_terms=fallback_terms, dialogue=dialogue)
    else:
        selected_evidence, observations = _select_fused(branches, chunks_by_id, encoder.token_count, trace)

    # 4. 返回前复查删除状态；trace 只记录本次选择，引文仍来自已选原文块。
    if store.has_deleted_documents({row['document_id'] for row in selected_evidence}):
        raise ServiceError(409, 'SOURCE_REVOKED', '来源已删除，请重新查询。')
    if trace is not None:
        trace['candidates'] = observations
        selection_fields = {'decision', 'citation_id', 'overlap_terms', 'effective_overlap_terms',
                            'literal_match', 'identifier_match', 'quote_range', 'single_term_fallback'}
        candidate_snapshot = [{key: value for key, value in observation.items() if key not in selection_fields}
                              for observation in observations]
        trace['candidate_snapshot_sha256'] = fingerprint(candidate_snapshot)
    return result(selected_evidence)


def select_lexical(candidates, tokens, lexical, policy, *, literal_policy=None, identifier=None,
                   fallback_terms=frozenset(), dialogue=False):
    """Apply the narrow literal exception, then retain complementary full quotes."""
    selected, observed = [], []
    related = {}
    subject = {}
    active_literal = literal_policy is not None and literal_policy['state'] == 'active'
    minimum = 2 if active_literal else min(2, len(tokens))
    pattern = _whole_name(identifier[0]) if identifier else None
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
        if identifier:
            exact = bool(pattern.search(candidate['text']))
            if not exact:
                overlap.difference_update(identifier[1])
            literal_match |= exact
            observation.update(identifier_match=exact, effective_overlap_terms=sorted(overlap))
        # An unindexed symbol still counts as a term. A collapsed numeric
        # base cannot supply the digit exception.
        # A one-term focus can stand on its own, just as it would if queried
        # without the history or an agent's extra description of the gap.
        complete_focus = bool(fallback_terms) and fallback_terms <= overlap
        if not literal_match and not complete_focus and len(overlap) < minimum:
            has_numeric_term = any(any(character.isdigit() for character in term) for term in overlap)
            if not has_numeric_term:
                observation['decision'] = 'insufficient_term_overlap'
                if fallback_terms.intersection(overlap) and len(related) < MAX_CITATIONS:
                    related.setdefault(candidate['document_id'], candidate)
                elif dialogue and fallback_terms and overlap and len(subject) < MAX_CITATIONS:
                    subject.setdefault(candidate['document_id'], candidate)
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
    # Strong matches can cover only one side of a follow-up. Fill the gap
    # before assigning citation numbers. Tool queries have no dialogue subject.
    covered = {term for c in selected for term in c['observed']['overlap_terms']}
    weak = [] if covered & fallback_terms else list(related.values())
    if subject and not (covered - fallback_terms):
        if selected or weak:
            weak.insert(0 if selected else 1, next(iter(subject.values())))
        else:
            weak = list(subject.values())
    if dialogue and weak and selected:
        selected.insert(1, weak.pop(0))
        selected[1]['observed']['single_term_fallback'] = True
        if len(selected) > MAX_CITATIONS:
            selected.pop()['observed']['decision'] = 'displaced_by_followup'
    for candidate in weak[:MAX_CITATIONS - len(selected)]:
        candidate['observed']['single_term_fallback'] = True
        selected.append(candidate)
    for number, candidate in enumerate(selected, 1):
        candidate['observed'].update(decision='selected', citation_id=number)
    return selected, observed
