"""One active SQLite index. Build in memory; replace all derived rows in one commit."""
import hashlib
import json
import re
import sqlite3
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


def rebuild(store, document_ids=None, *, encoder=None, splitter=None, lexical=None, _legacy_scoped_override=False):
    """The index rebuild entry point; no staging, publish or resume phase.

    The local server owns its process lock; the offline CLI takes that same lock.
    The in-process exclusive gate immediately rejects busy document/query work.
    A failed attempt leaves the last committed index and document states intact.
    """
    try:
        with store.gate.exclusive():
            return _rebuild(store, document_ids, encoder, splitter, lexical, _legacy_scoped_override)
    except DocumentBusy:
        raise ServiceError(409, 'DOCUMENT_BUSY', '已有文档操作或查询，请完成后重试索引。') from None
    except (sqlite3.Error, OSError, MemoryError) as error:
        raise ServiceError(503, 'INDEX_BUILD_FAILED', '索引未完成，原资料与上次已提交索引保留，可手动重试。') from error


def _rebuild(store, document_ids, encoder, splitter, lexical, legacy_scoped_override):
    # 阶段一：读取并验证来源快照；document_ids 只限定重新切分的文档。
    if document_ids is not None:
        document_ids = [str(UUID(value)) for value in document_ids]
    with store.connection() as connection:
        connection.execute('BEGIN')
        active = connection.execute('SELECT index_id,lexical FROM index_metadata WHERE singleton=1').fetchone()
        active_mode = active['lexical'] if active['index_id'] is not None else None
        if lexical is None:
            lexical = store.lexical if active_mode is None else active_mode
        if lexical not in ('tf', 'legacy_unique', 'tf_technical'):
            raise ValueError('Unknown lexical mode')
        eligible_document_ids = {r[0] for r in connection.execute("""SELECT document_id FROM documents d
            WHERE status='parsed' AND NOT EXISTS(SELECT 1 FROM document_deletions x WHERE x.document_id=d.document_id)""")}
        rechunk_document_ids = set(document_ids) if document_ids is not None else eligible_document_ids
        if not rechunk_document_ids:
            raise ServiceError(409, 'NO_PARSED_DOCUMENTS', '请先上传并解析文档。')
        if not rechunk_document_ids <= eligible_document_ids:
            for document_id in sorted(rechunk_document_ids - eligible_document_ids):
                if connection.execute('SELECT 1 FROM document_deletions WHERE document_id=?',(document_id,)).fetchone():
                    raise ServiceError(410, 'DOCUMENT_DELETED', '文档已删除或删除待完成，不能建立索引。', document_id)
                if not connection.execute('SELECT 1 FROM documents WHERE document_id=?',(document_id,)).fetchone():
                    raise ServiceError(404, 'DOCUMENT_NOT_FOUND', '文档不存在。', document_id)
            raise ServiceError(409, 'DOCUMENT_NOT_PARSED', '指定文档未解析。')
        if document_ids is not None and active_mode is not None and lexical != active_mode and not legacy_scoped_override:
            raise ServiceError(409, 'LEXICAL_MODE_REQUIRES_FULL_REBUILD', '切换词法模式需要全库重建，请去掉 --document 后重试。')
        existing_chunks = [dict(r) for r in connection.execute('SELECT * FROM chunks ORDER BY chunk_id')]
        page_text_by_source = {(r['document_id'], r['page_number']): r['text'] for r in connection.execute('SELECT * FROM pages')}
    # 阶段二：保留其他合格文档的旧块，只重新切分选中的文档。
    existing_document_order = list(dict.fromkeys(row['document_id'] for row in existing_chunks))
    document_order = {
        document_id: i for i, document_id in enumerate(
            existing_document_order + sorted(rechunk_document_ids - set(existing_document_order)))
    }
    snapshot_chunks = [row for row in existing_chunks
                       if row['document_id'] not in rechunk_document_ids
                       and row['document_id'] in eligible_document_ids]
    requested_chunking_spec = splitter.spec if splitter else store.chunking.as_dict()
    for document_id in sorted(rechunk_document_ids):
        for (page_document_id, page_number), text in sorted(page_text_by_source.items()):
            if page_document_id != document_id:
                continue
            pieces = splitter.split(text) if splitter else page_chunks(text, store.chunking.size, store.chunking.overlap)
            for start, end, piece in pieces:
                if not 0 <= start < end <= len(text) or text[start:end] != piece:
                    raise ValueError('Splitter produced invalid source offsets')
                snapshot_chunks.append({
                    'document_id': document_id, 'page_number': page_number,
                    'start_offset': start, 'end_offset': end, 'text': piece,
                    'chunking_spec_json': canonical_json(requested_chunking_spec),
                })
    # 同一模式保留未选中文档的持久词项；全库重建或旧版离线任务显式切换模式才重新分词。
    snapshot_chunks.sort(key=lambda row: (document_order[row['document_id']], row['page_number'], row['start_offset'], row['end_offset']))
    for i, row in enumerate(snapshot_chunks, 1):
        if 'search_terms' not in row or lexical != active_mode:
            row['search_terms'] = ' '.join(lexical_tokens(row['text'], lexical))
        row.update(chunk_id=i, vector=None, vector_sha256=None)
    chunking_profiles = sorted({row['chunking_spec_json'] or canonical_json({'algorithm': 'legacy-unrecorded'}) for row in snapshot_chunks})
    snapshot_chunking = json.loads(chunking_profiles[0]) if len(chunking_profiles) == 1 else {
        'algorithm': 'mixed-per-document', 'profiles': [json.loads(profile) for profile in chunking_profiles]}
    embedding_spec = None
    if encoder is not None:
        matrix, input_token_counts = encoder.encode([row['text'] for row in snapshot_chunks], 'document')
        validate_vectors(matrix, len(snapshot_chunks))
        if len(input_token_counts) != len(snapshot_chunks) or any(type(n) is not int or not 1 <= n <= 512 for n in input_token_counts):
            raise ServiceError(503, 'EMBEDDING_ALIGNMENT', '编码数量或完整输入长度不符合约定。')
        for row, vector in zip(snapshot_chunks, matrix):
            raw = vector.tobytes()
            row.update(vector=raw, vector_sha256=hashlib.sha256(raw).hexdigest())
        embedding_spec = {'fingerprint': encoder.fingerprint, 'contract': encoder.contract}
    # 阶段四：在同一写事务内复核来源并替换派生数据；异常时不提交。
    index_id = uuid4().hex
    with store.connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        # Never reinstall a deleted source, even if an unsupported external writer
        # changed the database while computation was outside the transaction.
        for row in snapshot_chunks:
            source = connection.execute('''SELECT p.text FROM pages p JOIN documents d USING(document_id)
                WHERE p.document_id=? AND p.page_number=? AND d.status='parsed'
                AND NOT EXISTS(SELECT 1 FROM document_deletions x WHERE x.document_id=p.document_id)''',
                (row['document_id'], row['page_number'])).fetchone()
            if source is None or source[0][row['start_offset']:row['end_offset']] != row['text']:
                raise ServiceError(409, 'SOURCE_CHANGED', '来源已变化，未替换索引，请重新构建。')
        connection.execute('DELETE FROM chunks_fts')
        connection.execute('DELETE FROM chunks')
        connection.executemany('''INSERT INTO chunks(chunk_id,document_id,page_number,start_offset,end_offset,text,
            search_terms,chunking_spec_json,vector,vector_sha256) VALUES(?,?,?,?,?,?,?,?,?,?)''',
            [tuple(row[k] for k in ('chunk_id','document_id','page_number','start_offset','end_offset','text',
                                    'search_terms','chunking_spec_json','vector','vector_sha256')) for row in snapshot_chunks])
        connection.executemany('INSERT INTO chunks_fts(rowid,search_terms) VALUES(?,?)',
                               [(row['chunk_id'],row['search_terms']) for row in snapshot_chunks])
        connection.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')")
        connection.execute('UPDATE index_metadata SET index_id=?,lexical=?,chunking_spec_json=?,embedding_spec_json=? WHERE singleton=1',
                           (index_id, lexical, canonical_json(snapshot_chunking), canonical_json(embedding_spec) if embedding_spec else None))
        for document_id in rechunk_document_ids:
            connection.execute("UPDATE documents SET index_status='ready',index_error=NULL WHERE document_id=?", (document_id,))
            connection.execute('UPDATE document_evidence SET chunking_spec_json=? WHERE document_id=?', (canonical_json(requested_chunking_spec),document_id))
    return {'index_id': index_id, 'chunk_count': len(snapshot_chunks), 'vector_state': 'ready' if embedding_spec is not None and snapshot_chunks else 'index_missing'}
