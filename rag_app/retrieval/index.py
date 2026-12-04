"""One active SQLite index. Build in memory; replace all derived rows in one commit."""
import hashlib
import json
import re
import sqlite3
from itertools import groupby
from operator import itemgetter
from uuid import UUID, uuid4

from ..config import ChunkingSpec
from ..documents.evidence import canonical_json
from ..documents.processing import lexical_tokens, page_chunks
from ..errors import ServiceError
from ..lifecycle import DocumentBusy
from .embedding import validate_vectors


def initialize(connection):
    """Migrate the active lexical projection; never read originals or encode texts.

    Legacy vector artifacts require an explicit conversion, not silent loss.
    """
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'index_metadata' in tables:
        return
    if not connection.in_transaction:
        connection.execute('BEGIN IMMEDIATE')
    if 'vector_artifacts' in tables and connection.execute("SELECT 1 FROM vector_artifacts WHERE state='ready' LIMIT 1").fetchone():
        raise ServiceError(409, 'LEGACY_VECTOR_CONVERSION_REQUIRED', '旧向量索引需显式转换，未修改资料。')
    manifest, identifier = {}, None
    if 'index_active' in tables:
        active = connection.execute('SELECT generation_id FROM index_active WHERE singleton=1').fetchone()
        identifier = active[0] if active else None
        row = connection.execute('SELECT manifest_json FROM index_generations WHERE generation_id=?', (identifier,)).fetchone()
        manifest = json.loads(row[0]) if row else {}
    connection.execute('ALTER TABLE chunks ADD COLUMN search_terms TEXT NOT NULL DEFAULT \'\'')
    connection.execute('ALTER TABLE chunks ADD COLUMN chunking_spec_json TEXT')
    connection.execute('ALTER TABLE chunks ADD COLUMN vector BLOB')
    connection.execute('ALTER TABLE chunks ADD COLUMN vector_sha256 TEXT')
    connection.execute('''UPDATE chunks SET search_terms=COALESCE(
        (SELECT search_terms FROM chunks_fts WHERE rowid=chunks.chunk_id),''),
        chunking_spec_json=(SELECT chunking_spec_json FROM document_evidence WHERE document_id=chunks.document_id)''')
    connection.execute('''CREATE TABLE index_metadata(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), index_id TEXT,
        lexical TEXT NOT NULL, chunking_spec_json TEXT NOT NULL, embedding_spec_json TEXT)''')
    connection.execute('INSERT INTO index_metadata VALUES(1,?,?,?,NULL)',
                       (identifier, manifest.get('lexical', 'tf'), canonical_json(manifest.get('chunking') or ChunkingSpec().as_dict())))
    # Only derived legacy tables are removed. Documents, pages, evidence and
    # deletion intents are authoritative and remain untouched.
    for table in sorted(tables):
        if re.fullmatch(r'fts_generation_[0-9a-f]{32}', table):
            connection.execute(f'DROP TABLE {table}')
    for table in ('embedding_owners', 'embedding_cache', 'vector_artifacts', 'generation_chunks', 'index_active', 'index_generations'):
        if table in tables:
            connection.execute(f'DROP TABLE {table}')


def metadata(connection):
    row = connection.execute('SELECT * FROM index_metadata WHERE singleton=1').fetchone()
    return {'index_id': row['index_id'], 'lexical': row['lexical'],
            'chunking': json.loads(row['chunking_spec_json']),
            'embedding': row['embedding_spec_json']}


def load_vectors(rows, spec, encoder=None):
    """Validate persisted vector bytes at their single storage boundary."""
    if spec is None:
        raise ServiceError(409, 'VECTOR_INDEX_UNAVAILABLE', '当前索引没有向量，请显式准备。')
    try:
        spec = json.loads(spec)
        if not isinstance(spec, dict) or not isinstance(spec.get('fingerprint'), str) or not isinstance(spec.get('contract'), dict):
            raise ValueError('Malformed vector configuration')
    except (ValueError, TypeError) as error:
        raise ServiceError(503, 'VECTOR_METADATA_INVALID', '向量配置损坏，请离线重建；词法仍可用。') from error
    if encoder is not None and spec['fingerprint'] != encoder.fingerprint:
        raise ServiceError(409, 'EMBEDDING_SPEC_MISMATCH', '查询与文档编码规范不一致。')
    import numpy as np
    vectors = []
    for row in rows:
        raw = row['vector']
        if not isinstance(raw, bytes) or len(raw) != 512 * 4 or hashlib.sha256(raw).hexdigest() != row['vector_sha256']:
            raise ServiceError(503, 'VECTOR_DATA_INVALID', '持久向量损坏，请离线重建索引。')
        vectors.append(np.frombuffer(raw, dtype=np.float32))
    matrix = np.stack(vectors) if vectors else np.empty((0, 512), dtype=np.float32)
    return validate_vectors(matrix, len(rows))


def status(store, encoder=None):
    with store.connection() as connection:
        connection.execute('BEGIN')
        result = metadata(connection)
        rows = connection.execute('SELECT vector,vector_sha256 FROM chunks ORDER BY chunk_id').fetchall()
    vector = {'state': 'index_missing', 'error_code': None}
    if result['embedding'] is not None and rows:
        try:
            load_vectors(rows, result['embedding'], encoder)
            vector['state'] = 'ready'
        except ServiceError as error:
            vector.update(state='unavailable', error_code=error.code)
    return {key: result[key] for key in ('index_id', 'lexical', 'chunking')} | {'vector': vector}


def rebuild(store, document_ids=None, *, encoder=None, splitter=None, lexical=None, _legacy_scoped_override=False, preserve_vectors=False):
    """The index rebuild entry point; no staging, publish or resume phase.

    The local server owns its process lock; the offline CLI takes that same lock.
    The in-process exclusive gate immediately rejects busy document/query work.
    A failed attempt leaves the last committed index and document states intact.
    """
    try:
        with store.gate.exclusive():
            return _rebuild(store, document_ids, encoder, splitter, lexical, _legacy_scoped_override, preserve_vectors)
    except DocumentBusy:
        raise ServiceError(409, 'DOCUMENT_BUSY', '已有文档操作或查询，请完成后重试索引。') from None
    except (sqlite3.Error, OSError, MemoryError) as error:
        raise ServiceError(503, 'INDEX_BUILD_FAILED', '索引未完成，原资料与上次已提交索引保留，可手动重试。') from error


def _rebuild(store, document_ids, encoder, splitter, lexical, legacy_scoped_override, preserve_vectors):
    requested = None if document_ids is None else {str(UUID(value)) for value in document_ids}
    with store.connection() as connection:
        connection.execute('BEGIN')
        active = connection.execute('SELECT index_id,lexical,embedding_spec_json FROM index_metadata WHERE singleton=1').fetchone()
        active_mode = active['lexical'] if active['index_id'] is not None else None
        if lexical is None:
            lexical = active_mode if active_mode is not None else store.lexical
        if lexical not in ('tf', 'legacy_unique', 'tf_technical'):
            raise ValueError('Unknown lexical mode')
        selected, retained = _document_scope(connection, requested)
        if preserve_vectors and active['embedding_spec_json'] is not None:
            raise ServiceError(409, 'VECTOR_INDEX_PRESERVED',
                               '已保留现有向量索引。请在检索管理中显式重建以纳入文档。')
        if requested is not None and active_mode is not None and lexical != active_mode and not legacy_scoped_override:
            raise ServiceError(409, 'LEXICAL_MODE_REQUIRES_FULL_REBUILD', '切换词法模式需要全库重建，请去掉 --document 后重试。')

        # 旧文档继续沿用其在索引中的先后次序，新文档按 ID 排在末尾。
        order = connection.execute('SELECT document_id FROM chunks GROUP BY document_id ORDER BY MIN(chunk_id)')
        document_rank = {row[0]: rank for rank, row in enumerate(order)}
        chunks = [dict(row) for row in connection.execute('''SELECT document_id,page_number,start_offset,
            end_offset,text,search_terms,chunking_spec_json FROM chunks
            WHERE document_id IN (SELECT value FROM json_each(?)) ORDER BY chunk_id''', (json.dumps(sorted(retained)),))]
        # Pre-multiformat archives can be rebuilt before Store.initialize adds source_units.
        has_source_units = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_units'"
        ).fetchone() is not None
        unit_kind = "json_extract(u.unit_json, '$.kind')" if has_source_units else "NULL"
        units_join = "LEFT JOIN source_units u USING (document_id,page_number)" if has_source_units else ""
        pages = connection.execute(f'''SELECT p.document_id,p.page_number,p.text,{unit_kind}
            FROM pages p {units_join}
            WHERE p.document_id IN (SELECT value FROM json_each(?)) ORDER BY p.document_id,p.page_number''',
            (json.dumps(sorted(selected)),)).fetchall()

    chunking_json = canonical_json(splitter.spec if splitter else store.chunking.as_dict())
    for document_id, page_number, text, source_kind in pages:
        pieces = splitter.split(text) if splitter else page_chunks(text, store.chunking.size, store.chunking.overlap)
        if source_kind == 'table' and text:
            pieces = list(pieces)
            if pieces != [(0, len(text), text)]:
                raise ServiceError(422, 'TABLE_CHUNK_TOO_SMALL',
                                   '当前切块大小无法保留完整表头和数据，请增大切块大小。')
        for start, end, piece in pieces:
            if not 0 <= start < end <= len(text) or text[start:end] != piece:
                raise ValueError('Splitter produced invalid source offsets')
            chunks.append(dict(document_id=document_id, page_number=page_number, start_offset=start,
                               end_offset=end, text=piece, chunking_spec_json=chunking_json))

    chunks.sort(key=lambda row: (document_rank.get(row['document_id'], len(document_rank)), row['document_id'],
                                 row['page_number'], row['start_offset'], row['end_offset']))
    for chunk_id, row in enumerate(chunks, 1):
        if 'search_terms' not in row or lexical != active_mode:
            row['search_terms'] = ' '.join(lexical_tokens(row['text'], lexical))
        row.update(chunk_id=chunk_id, vector=None, vector_sha256=None)

    profiles = sorted({row['chunking_spec_json'] or canonical_json({'algorithm': 'legacy-unrecorded'}) for row in chunks})
    index_chunking = json.loads(profiles[0]) if len(profiles) == 1 else {
        'algorithm': 'mixed-per-document', 'profiles': [json.loads(profile) for profile in profiles]}

    # 编码规范属于整份索引。提供编码器时重算全部块，不提供时整份索引回到词法。
    embedding_json = _encode_chunks(chunks, encoder) if encoder is not None else None
    index_id = uuid4().hex
    with store.connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        _replace_chunks(connection, chunks)
        connection.execute('UPDATE index_metadata SET index_id=?,lexical=?,chunking_spec_json=?,embedding_spec_json=? WHERE singleton=1',
                           (index_id, lexical, canonical_json(index_chunking), embedding_json))
        for document_id in selected:
            connection.execute("UPDATE documents SET index_status='ready',index_error=NULL WHERE document_id=?", (document_id,))
            connection.execute('UPDATE document_evidence SET chunking_spec_json=? WHERE document_id=?', (chunking_json, document_id))
    return {'index_id': index_id, 'chunk_count': len(chunks),
            'vector_state': 'ready' if embedding_json is not None and chunks else 'index_missing'}


def _document_scope(connection, requested):
    eligible = {row[0] for row in connection.execute("""SELECT document_id FROM documents d WHERE status='parsed'
        AND NOT EXISTS(SELECT 1 FROM document_deletions x WHERE x.document_id=d.document_id)""")}
    selected = eligible if requested is None else requested
    if not selected:
        raise ServiceError(409, 'NO_PARSED_DOCUMENTS', '请先上传并解析文档。')
    missing = selected - eligible
    for document_id in sorted(missing):
        if connection.execute('SELECT 1 FROM document_deletions WHERE document_id=?', (document_id,)).fetchone():
            raise ServiceError(410, 'DOCUMENT_DELETED', '文档已删除或删除待完成，不能建立索引。', document_id)
        if not connection.execute('SELECT 1 FROM documents WHERE document_id=?', (document_id,)).fetchone():
            raise ServiceError(404, 'DOCUMENT_NOT_FOUND', '文档不存在。', document_id)
    if missing:
        raise ServiceError(409, 'DOCUMENT_NOT_PARSED', '指定文档未解析。')
    return selected, eligible - selected


def _encode_chunks(chunks, encoder):
    matrix, input_token_counts = encoder.encode([row['text'] for row in chunks], 'document')
    validate_vectors(matrix, len(chunks))
    if len(input_token_counts) != len(chunks) or any(type(n) is not int or not 1 <= n <= 512 for n in input_token_counts):
        raise ServiceError(503, 'EMBEDDING_ALIGNMENT', '编码数量或完整输入长度不符合约定。')
    for row, vector in zip(chunks, matrix):
        raw = vector.tobytes()
        row.update(vector=raw, vector_sha256=hashlib.sha256(raw).hexdigest())
    return canonical_json({'fingerprint': encoder.fingerprint, 'contract': encoder.contract})


def _replace_chunks(connection, chunks):
    # 写事务内逐页复核来源。块已按文档和页排序，同页所有偏移共享一次原文读取。
    for page_key, spans in groupby(chunks, key=itemgetter('document_id', 'page_number')):
        source = connection.execute('''SELECT p.text FROM pages p JOIN documents d USING(document_id)
            WHERE p.document_id=? AND p.page_number=? AND d.status='parsed'
            AND NOT EXISTS(SELECT 1 FROM document_deletions x WHERE x.document_id=p.document_id)''', page_key).fetchone()
        if source is None or any(source[0][row['start_offset']:row['end_offset']] != row['text'] for row in spans):
            raise ServiceError(409, 'SOURCE_CHANGED', '来源已变化，未替换索引，请重新构建。')

    connection.execute('DELETE FROM chunks_fts')
    connection.execute('DELETE FROM chunks')
    connection.executemany('''INSERT INTO chunks(chunk_id,document_id,page_number,start_offset,end_offset,
        text,search_terms,chunking_spec_json,vector,vector_sha256)
        VALUES(:chunk_id,:document_id,:page_number,:start_offset,:end_offset,:text,:search_terms,
               :chunking_spec_json,:vector,:vector_sha256)''', chunks)
    connection.execute('INSERT INTO chunks_fts(rowid,search_terms) SELECT chunk_id,search_terms FROM chunks ORDER BY chunk_id')
    connection.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')")
