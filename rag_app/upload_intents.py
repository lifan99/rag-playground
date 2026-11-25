"""Opt-in upload receipts and a knowledge-database indexing outbox.

Parsing remains synchronous. Only newly committed live intents auto-publish;
an old missing receipt is uncertain and is never automatically executed again.
"""
from contextlib import contextmanager
import hashlib
import json
import re
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from .documents.records import document_id, now
from .errors import ServiceError
from .job_payload import matches_http_job
from .jobs import JobConflict, _decode_payload
from .lifecycle import DocumentBusy

STATES = {'receiving', 'parse_failed', 'upload_interrupted', 'pending', 'publishing',
          'published', 'dispatch_uncertain', 'needs_review', 'deleted'}
PARSED_STATES = {'pending', 'publishing', 'published', 'dispatch_uncertain'}
STORED_STATES = PARSED_STATES | {'needs_review'}
COLUMNS = ('request_id', 'document_id', 'job_id', 'policy_version', 'request_fingerprint',
           'source_revision_id', 'state', 'error_code', 'created_at', 'updated_at')
COLUMN_SCHEMA = (
    (0, 'request_id', 'TEXT', 0, None, 1),
    (1, 'document_id', 'TEXT', 1, None, 0),
    (2, 'job_id', 'TEXT', 1, None, 0),
    (3, 'policy_version', 'INTEGER', 1, None, 0),
    (4, 'request_fingerprint', 'TEXT', 0, None, 0),
    (5, 'source_revision_id', 'TEXT', 0, None, 0),
    (6, 'state', 'TEXT', 1, None, 0),
    (7, 'error_code', 'TEXT', 0, None, 0),
    (8, 'created_at', 'TEXT', 1, None, 0),
    (9, 'updated_at', 'TEXT', 1, None, 0),
)
SCHEMA = """CREATE TABLE upload_intents (
 request_id TEXT PRIMARY KEY,
 document_id TEXT NOT NULL UNIQUE,
 job_id TEXT NOT NULL UNIQUE,
 policy_version INTEGER NOT NULL CHECK(policy_version=1),
 request_fingerprint TEXT,
 source_revision_id TEXT,
 state TEXT NOT NULL CHECK(state IN ('receiving','parse_failed','upload_interrupted',
   'pending','publishing','published','dispatch_uncertain','needs_review','deleted')),
 error_code TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 CHECK((state='deleted' AND request_fingerprint IS NULL AND source_revision_id IS NULL)
   OR (state<>'deleted' AND request_fingerprint IS NOT NULL))
)"""


def canonical_request_id(value):
    try:
        if not isinstance(value, str):
            raise ValueError('UUID must be text')
        return UUID(value).hex
    except (ValueError, TypeError, AttributeError):
        raise ServiceError(422, 'INVALID_REQUEST', '上传请求 ID 必须是 UUID。') from None


def index_job_id(ident):
    # 同一上传请求始终对应同一任务 ID，响应丢失后的核对不能生成第二份任务。
    return uuid5(NAMESPACE_URL, 'rag-playground/upload-index/v1/' + ident).hex


def fingerprint(content, filename, source_url, version):
    # Keep this v1 identity stable for retries of persisted upload receipts.
    # The queue payload records how its lexical mode is resolved at execution.
    value = {'version': 1, 'source_sha256': hashlib.sha256(content).hexdigest(), 'byte_size': len(content),
             'filename': filename, 'source_url': source_url, 'document_version': version,
             'operation': 'rebuild', 'lexical': 'tf', 'max_attempts': 3}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def schema_present(connection):
    found = connection.execute("SELECT type FROM sqlite_master WHERE name='upload_intents'").fetchone()
    if found is None:
        return False
    columns = connection.execute('PRAGMA table_info(upload_intents)').fetchall()
    unique = set()
    for index in connection.execute('PRAGMA index_list(upload_intents)'):
        if index['unique'] and not index['partial']:
            # Names come from SQLite metadata, never interpolate them into SQL.
            names = connection.execute('SELECT name FROM pragma_index_info(?) ORDER BY seqno', (index['name'],)).fetchall()
            unique.add(tuple(row[0] for row in names))
    if (found[0] != 'table' or tuple(tuple(row) for row in columns) != COLUMN_SCHEMA
            or not {('request_id',), ('document_id',), ('job_id',)} <= unique):
        raise ServiceError(503, 'UPLOAD_INTENT_SCHEMA_INVALID', '上传回执结构不可用，请先核对数据。')
    return True


def migrate_review_state(connection):
    """Extend the original v1 state constraint inside initialize's write transaction."""
    sql = connection.execute("SELECT sql FROM sqlite_master WHERE name='upload_intents'").fetchone()[0]
    check = re.search(r"(?i)\bCHECK\s*\(\s*state\s+IN\s*\(([^()]+)\)\s*\)", sql)
    if check is None or "'needs_review'" in check.group(1):
        return
    # Rebuild only the state constraint. Keep the ledger's other constraints and
    # restore explicit indexes and triggers after copying the existing rows.
    extended = sql[:check.end(1)] + ",'needs_review'" + sql[check.end(1):]
    objects = connection.execute("""SELECT sql FROM sqlite_master WHERE tbl_name='upload_intents'
        AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY rowid""").fetchall()
    connection.execute('CREATE TEMP TABLE saved_upload_intents AS SELECT * FROM upload_intents')
    connection.execute('DROP TABLE upload_intents')
    connection.execute(extended)
    connection.execute('INSERT INTO upload_intents SELECT * FROM temp.saved_upload_intents')
    connection.execute('DROP TABLE temp.saved_upload_intents')
    for row in objects:
        connection.execute(row[0])


def maintain_on_initialize(connection):
    """Called under service ownership even when durable creation is disabled."""
    if not validate_existing(connection):
        return
    connection.execute("""UPDATE upload_intents SET state='deleted',request_fingerprint=NULL,
        source_revision_id=NULL,error_code='DOCUMENT_DELETED',updated_at=?
        WHERE state<>'deleted' AND EXISTS(SELECT 1 FROM document_deletions d
            WHERE d.document_id=upload_intents.document_id)""", (now(),))
    connection.execute("""UPDATE upload_intents SET state='upload_interrupted',
        error_code='UPLOAD_INTERRUPTED',updated_at=? WHERE state='receiving'""", (now(),))


def tombstone(connection, ident):
    if validate_existing(connection):
        connection.execute("""UPDATE upload_intents SET state='deleted',request_fingerprint=NULL,
            source_revision_id=NULL,error_code='DOCUMENT_DELETED',updated_at=? WHERE document_id=?""", (now(), ident))


@contextmanager
def readonly(path):
    path = Path(path)
    if path.is_symlink():
        raise sqlite3.DatabaseError('Database symlink rejected')
    # 查询和重放只核对既有记录；数据库缺失时不能顺手创建一份空账本。
    connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.1)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def validate_row(raw):
    row = dict(raw)
    try:
        if (canonical_request_id(row['request_id']) != row['request_id']
                or document_id(row['document_id']) != row['document_id']
                or row['job_id'] != index_job_id(row['request_id'])
                or type(row['policy_version']) is not int or row['policy_version'] != 1
                or row['state'] not in STATES):
            raise ValueError('Invalid identity or state')
        for field in ('request_fingerprint', 'source_revision_id'):
            value = row[field]
            if value is not None:
                prefix = 'rev1:' if field == 'source_revision_id' else ''
                if (not isinstance(value, str) or not value.startswith(prefix) or len(value) != len(prefix) + 64
                        or any(ch not in '0123456789abcdef' for ch in value[len(prefix):])):
                    raise ValueError('Invalid fingerprint')
        if row['state'] == 'deleted':
            if row['request_fingerprint'] is not None or row['source_revision_id'] is not None:
                raise ValueError('Deleted receipt was not scrubbed')
        elif row['request_fingerprint'] is None:
            raise ValueError('Missing request fingerprint')
        if row['state'] in STORED_STATES and row['source_revision_id'] is None:
            raise ValueError('Missing source revision')
    except (KeyError, ValueError, TypeError, ServiceError):
        raise ServiceError(503, 'UPLOAD_INTENT_INVALID', '上传回执内容不可用，请先核对数据。') from None
    return row


def validate_existing(connection):
    """Validate optional receipt ownership before any recovery file mutation.

    This establishes schema/policy/identifier validity, not cross-ledger
    freshness or completeness of a restored snapshot.
    """
    if not schema_present(connection):
        return False
    for row in connection.execute('SELECT * FROM upload_intents'):
        validate_row(row)
    return True


class Reservation:
    """Store hook for the two transactions; never opens a jobs connection."""
    def __init__(self, owner, row):
        self.owner, self.request_id, self.document_id = owner, row['request_id'], row['document_id']

    def parsed(self, connection, revision):
        self._store_revision(connection, revision, 'pending')

    def needs_review(self, connection, revision):
        self._store_revision(connection, revision, 'needs_review')

    def _store_revision(self, connection, revision, state):
        changed = connection.execute("""UPDATE upload_intents SET state=?,source_revision_id=?,
            error_code=NULL,updated_at=? WHERE request_id=? AND state='receiving'""",
            (state, revision, now(), self.request_id)).rowcount
        if changed != 1:
            raise ServiceError(409, 'UPLOAD_REQUEST_CONFLICT', '上传回执已变化，不能提交解析结果。', self.document_id)

    def failed(self, connection, code):
        connection.execute("""UPDATE upload_intents SET state='parse_failed',error_code=?,updated_at=?
            WHERE request_id=? AND state='receiving'""", (code, now(), self.request_id))

    def committed(self):
        """Only a fresh coherent read can authorize cleanup after commit error."""
        try:
            with readonly(self.owner.store.db) as connection:
                connection.execute('BEGIN')
                raw = connection.execute('SELECT * FROM upload_intents WHERE request_id=?', (self.request_id,)).fetchone()
                row = validate_row(raw) if raw is not None else None
                doc = connection.execute('SELECT status FROM documents WHERE document_id=?', (self.document_id,)).fetchone()
                evidence = connection.execute('SELECT revision_id FROM document_evidence WHERE document_id=?', (self.document_id,)).fetchone()
                pages = connection.execute('SELECT count(*) FROM pages WHERE document_id=?', (self.document_id,)).fetchone()[0]
                if row and doc and evidence and pages and evidence[0] == row['source_revision_id']:
                    if ((doc[0] == 'parsed' and row['state'] in PARSED_STATES)
                            or doc[0] == row['state'] == 'needs_review'):
                        return True
                if row and doc and doc[0] == 'received' and row['state'] == 'receiving' and evidence is None and pages == 0:
                    return False
        except (sqlite3.Error, OSError, ServiceError):
            pass
        raise ServiceError(503, 'UPLOAD_COMMIT_UNCERTAIN', '解析提交结果未确认，原件与回执已保留，请按请求 ID 核对。', self.document_id)


class UploadIntents:
    def __init__(self, store, *, enabled=False, queue=None, notify=None):
        self.store, self.enabled, self.queue, self.notify = store, bool(enabled), queue, notify
        if self.enabled and queue is None:
            raise ValueError('Enabled upload intents require the owned service queue')

    def initialize(self):
        self._enabled()
        with self.store.connection() as connection:
            # SQLite's table rebuild must not run ON DELETE actions in referring
            # tables. This connection is dedicated to schema initialization.
            connection.execute('PRAGMA foreign_keys=OFF')
            connection.execute('BEGIN IMMEDIATE')
            if not validate_existing(connection):
                connection.execute(SCHEMA)
                connection.execute('CREATE INDEX upload_intents_pending ON upload_intents(state,created_at,request_id)')
            else:
                migrate_review_state(connection)

    def recover(self):
        # 两个数据库没有共同事务；重启后 pending/publishing 都可能已入队甚至执行。
        # 先标记结果不确定，后续核对原任务，不能让后台线程直接再次投递。
        self._enabled()
        with self.store.connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if validate_existing(connection):
                connection.execute("""UPDATE upload_intents SET state='dispatch_uncertain',
                    error_code='UPLOAD_DISPATCH_UNCERTAIN',updated_at=? WHERE state IN ('pending','publishing')""", (now(),))

    def _enabled(self):
        if not self.enabled:
            raise ServiceError(503, 'JOBS_DISABLED', '持久上传任务未启用；已有回执仍可查询。')

    def available(self):
        if not self.store.db.exists() and not self.store.db.is_symlink():
            return False
        try:
            with readonly(self.store.db) as connection:
                return schema_present(connection)
        except (sqlite3.Error, OSError):
            raise ServiceError(503, 'UPLOAD_RECEIPT_UNAVAILABLE', '上传回执暂时无法读取。') from None

    def _row(self, ident, *, missing_ok=False):
        ident = canonical_request_id(ident)
        raw = None
        try:
            if self.available():
                with readonly(self.store.db) as connection:
                    raw = connection.execute('SELECT * FROM upload_intents WHERE request_id=?', (ident,)).fetchone()
        except (sqlite3.Error, OSError):
            raise ServiceError(503, 'UPLOAD_RECEIPT_UNAVAILABLE', '上传回执暂时无法读取。') from None
        if raw is None:
            if missing_ok:
                return None
            raise ServiceError(404, 'UPLOAD_REQUEST_NOT_FOUND', '尚未查到此上传请求。')
        return validate_row(raw)

    def _job(self, row):
        path = self.store.root / 'jobs.sqlite3'
        if not path.exists() and not path.is_symlink():
            return None, 'missing'
        try:
            with readonly(path) as connection:
                raw = connection.execute('SELECT * FROM jobs WHERE job_id=?', (row['job_id'],)).fetchone()
            if raw is None:
                return None, 'missing'
            job = dict(raw)
            job.pop('claim_token')
            payload = _decode_payload(job.pop('payload_json'))
            if not matches_http_job(payload, job['origin'], job['max_attempts'], row['document_id']):
                return None, 'conflict'
            job['payload'] = payload
            encoded = job.pop('result_json')
            result = _decode_payload(encoded) if encoded is not None else None
            job['result'] = result if isinstance(result, dict) else None
            if encoded is not None and not isinstance(result, dict):
                job['result_error'] = 'JOB_RESULT_INVALID'
            return job, 'present'
        except (sqlite3.Error, OSError, KeyError, TypeError):
            return None, 'unavailable'

    def _receipt(self, row):
        # 上传状态不能单独证明入队成功；还要核对任务账本中的 ID、参数与任务来源。
        state = row['state']
        upload = 'parsed' if state in PARSED_STATES else {'receiving': 'receiving', 'parse_failed': 'failed',
                 'upload_interrupted': 'interrupted', 'needs_review': 'needs_review', 'deleted': 'deleted'}[state]
        job, lookup = (None, 'missing') if state == 'deleted' else self._job(row)
        dispatch = {'pending': 'pending', 'publishing': 'publishing', 'published': 'uncertain',
                    'dispatch_uncertain': 'uncertain', 'deleted': 'deleted'}.get(state, 'not_ready')
        error = row['error_code']
        if state in PARSED_STATES:
            if job is not None:
                dispatch, error = 'accepted', None
            elif lookup == 'conflict':
                dispatch, error = 'blocked', 'JOB_CONFLICT'
            elif state == 'published' and lookup == 'missing':
                dispatch, error = 'blocked', 'JOB_RECEIPT_MISSING'
            elif lookup == 'unavailable':
                dispatch, error = 'uncertain', 'JOB_RECEIPT_UNAVAILABLE'
        return {key: row[key] for key in ('request_id', 'document_id', 'job_id', 'policy_version', 'state', 'created_at', 'updated_at')} | {
            'upload_state': upload, 'dispatch_state': dispatch, 'error_code': error, 'job': job, 'job_lookup': lookup}

    def get(self, ident):
        return self._receipt(self._row(ident))

    def list(self, *, limit=20, offset=0, newest_first=False):
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0 or type(newest_first) is not bool:
            raise ServiceError(422, 'INVALID_REQUEST', '上传回执分页参数无效。')
        if not self.available():
            return {'items': [], 'total': 0, 'limit': limit, 'offset': offset}
        try:
            with readonly(self.store.db) as connection:
                connection.execute('BEGIN')
                total = connection.execute('SELECT count(*) FROM upload_intents').fetchone()[0]
                order = 'created_at DESC,request_id DESC' if newest_first else 'created_at,request_id'
                rows = connection.execute('SELECT * FROM upload_intents ORDER BY ' + order + ' LIMIT ? OFFSET ?', (limit, offset)).fetchall()
            return {'items': [self._receipt(validate_row(row)) for row in rows], 'total': total, 'limit': limit, 'offset': offset}
        except (sqlite3.Error, OSError):
            raise ServiceError(503, 'UPLOAD_RECEIPT_UNAVAILABLE', '上传回执暂时无法读取。') from None

    def _match(self, row, expected):
        if row['state'] == 'deleted':
            raise ServiceError(410, 'DOCUMENT_DELETED', '此上传请求对应的文档已删除，不能重新创建。', row['document_id'])
        if row['request_fingerprint'] != expected:
            raise ServiceError(409, 'UPLOAD_REQUEST_CONFLICT', '上传请求 ID 已用于不同文件或参数。', row['document_id'])

    def replay(self, content, filename, source_url, version, ident):
        row = self._row(ident, missing_ok=True)
        if row is None:
            return None
        self._match(row, fingerprint(content, filename, source_url, version))
        return self._receipt(row)

    def ingest(self, content, filename, source_url=None, version=None, request_id=None, *, lease=None):
        try:
            ident = canonical_request_id(request_id)
            # 已有请求先返回原回执；功能关闭也不妨碍核对，重放本身不重试解析或索引。
            existing = self.replay(content, filename, source_url, version, ident)
            if existing is not None:
                return existing
            self._enabled()
            digest = fingerprint(content, filename, source_url, version)
            with self.store.gate.operation():
                with self.store.connection() as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    if not schema_present(connection):
                        raise ServiceError(503, 'UPLOAD_INTENT_SCHEMA_INVALID', '上传回执尚未初始化。')
                    # 前面的只读检查与本事务之间可能有并发上传，必须在写锁内再次确认归属。
                    raw = connection.execute('SELECT * FROM upload_intents WHERE request_id=?', (ident,)).fetchone()
                    if raw is not None:
                        row = validate_row(raw)
                        self._match(row, digest)
                        reserved = False
                    else:
                        doc, timestamp = str(uuid4()), now()
                        connection.execute("""INSERT INTO documents(document_id,original_filename,byte_size,status,
                            source_url,document_version,created_at,updated_at) VALUES(?,?,?,'received',?,?,?,?)""",
                            (doc, filename, len(content), source_url, version, timestamp, timestamp))
                        row = dict(zip(COLUMNS, (ident, doc, index_job_id(ident), 1, digest, None, 'receiving', None, timestamp, timestamp)))
                        connection.execute('INSERT INTO upload_intents VALUES(?,?,?,?,?,?,?,?,?,?)', tuple(row[key] for key in COLUMNS))
                        reserved = True
                if not reserved:
                    return self._receipt(row)
                reservation = Reservation(self, row)
                try:
                    self.store.ingest(content, filename, source_url, version, _intent=reservation)
                except ServiceError:
                    # A post-commit result read is not an ingestion rollback.
                    committed = self._row(ident)
                    if committed['state'] not in STORED_STATES:
                        raise
                receipt = self.get(ident)
                if receipt['state'] == 'pending' and self.notify is not None:
                    self.notify()
                return receipt
        except DocumentBusy:
            raise ServiceError(409, 'DOCUMENT_BUSY', '已有文档操作，请稍后用相同上传请求 ID 核对。') from None
        except sqlite3.Error:
            raise ServiceError(503, 'UPLOAD_RECEIPT_UNAVAILABLE', '上传提交结果未确认，请用相同请求 ID 核对。') from None
        finally:
            if lease is not None:
                lease.close()

    def _source(self, connection, row):
        if connection.execute('SELECT 1 FROM document_deletions WHERE document_id=?', (row['document_id'],)).fetchone():
            raise ServiceError(410, 'DOCUMENT_DELETED', '文档已删除，不能发布索引任务。', row['document_id'])
        current = connection.execute('''SELECT d.status,e.revision_id FROM documents d
            LEFT JOIN document_evidence e USING(document_id) WHERE d.document_id=?''', (row['document_id'],)).fetchone()
        if current is None or current['status'] != 'parsed' or current['revision_id'] != row['source_revision_id']:
            raise ServiceError(409, 'UPLOAD_SOURCE_CHANGED', '上传来源状态与回执不一致，不能发布任务。', row['document_id'])

    def _uncertain(self, ident, code, publishing_at):
        with self.store.connection() as connection:
            connection.execute("""UPDATE upload_intents SET state='dispatch_uncertain',error_code=?,updated_at=?
                WHERE request_id=? AND state='publishing' AND updated_at=?""", (code, now(), ident, publishing_at))

    def _dispatch(self, ident, confirmed):
        self._enabled()
        ident = canonical_request_id(ident)
        with self.store.gate.operation():
            row = self._row(ident)
            if row['state'] == 'deleted':
                raise ServiceError(410, 'DOCUMENT_DELETED', '文档已删除。', row['document_id'])
            if row['state'] == 'needs_review':
                raise ServiceError(409, 'DOCUMENT_NEEDS_REVIEW', '文档待复核，无法发布索引任务。', row['document_id'])
            if row['state'] not in PARSED_STATES:
                raise ServiceError(409, 'DOCUMENT_NOT_PARSED', '上传尚未解析成功，不能发布任务。', row['document_id'])
            job, lookup = self._job(row)
            if job is not None:
                with self.store.connection() as connection:
                    connection.execute("""UPDATE upload_intents SET state='published',error_code=NULL,updated_at=?
                        WHERE request_id=? AND state IN ('pending','publishing','dispatch_uncertain')""", (now(), ident))
                return self.get(ident)
            if lookup in ('conflict', 'unavailable'):
                raise ServiceError(409 if lookup == 'conflict' else 503, 'JOB_CONFLICT' if lookup == 'conflict' else 'JOB_RECEIPT_UNAVAILABLE', '任务回执未确认，不能重新发布。', row['document_id'])
            if row['state'] == 'published':
                raise ServiceError(409, 'JOB_RECEIPT_MISSING', '已接受任务的历史缺失，请先恢复或核对任务记录。', row['document_id'])
            if row['state'] == 'publishing':
                raise ServiceError(409, 'UPLOAD_DISPATCH_BUSY', '正在发布此任务，请先刷新回执。', row['document_id'])
            if row['state'] == 'dispatch_uncertain' and confirmed is not True:
                raise ServiceError(409, 'UPLOAD_CONFIRMATION_REQUIRED', '先前任务可能已执行；确认再次清空全部向量索引后才能重新发布。', row['document_id'])
            changed, publishing_at = 0, now()
            try:
                with self.store.connection() as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    self._source(connection, row)
                    changed = connection.execute("""UPDATE upload_intents SET state='publishing',error_code=NULL,updated_at=?
                        WHERE request_id=? AND state=?""", (publishing_at, ident, row['state'])).rowcount
                    if changed != 1:
                        raise ServiceError(409, 'UPLOAD_DISPATCH_BUSY', '上传回执已变化，请刷新核对。', row['document_id'])
                # 先提交 publishing，再写独立的任务库；中间断开时靠固定任务 ID 核对，
                # 不能把入队异常一概解释为任务尚未执行。
                self.queue.enqueue([row['document_id']], request_id=row['job_id'])
                with self.store.connection() as connection:
                    connection.execute("""UPDATE upload_intents SET state='published',error_code=NULL,updated_at=?
                        WHERE request_id=? AND state='publishing'""", (now(), ident))
            except (sqlite3.Error, OSError, JobConflict, ServiceError):
                if changed != 1:
                    raise
                # 提交确认也可能丢失；只能更新本次成功抢占、时间戳匹配的 publishing 记录，
                # 不能覆盖另一次投递已经取得的所有权。
                self._uncertain(ident, 'UPLOAD_DISPATCH_UNCERTAIN', publishing_at)
            if self.notify is not None:
                self.notify()
            return self.get(ident)

    def dispatch(self, ident, *, confirmed_uncertainty=False, lease=None):
        try:
            return self._dispatch(ident, confirmed_uncertainty)
        except DocumentBusy:
            raise ServiceError(409, 'DOCUMENT_BUSY', '索引或删除正在进行，请稍后核对上传回执。') from None
        except sqlite3.Error:
            raise ServiceError(503, 'UPLOAD_DISPATCH_UNCERTAIN', '任务发布结果未确认，请按原请求 ID 核对。') from None
        finally:
            if lease is not None:
                lease.close()

    def publish_pending(self, *, limit=1):
        self._enabled()
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid publication limit')
        with self.store.connection() as connection:
            rows = connection.execute("SELECT request_id FROM upload_intents WHERE state='pending' ORDER BY created_at,request_id LIMIT ?", (limit,)).fetchall()
        for row in rows:
            try:
                self._dispatch(row[0], False)
            except DocumentBusy:
                return
            except ServiceError as error:
                if error.code == 'DOCUMENT_BUSY':
                    return
                # A terminal/mismatched source cannot spin forever as pending.
                with self.store.connection() as connection:
                    connection.execute("""UPDATE upload_intents SET state='dispatch_uncertain',error_code=?,updated_at=?
                        WHERE request_id=? AND state='pending'""", (error.code, now(), row[0]))
