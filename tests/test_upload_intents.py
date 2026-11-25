"""Core durable-import contracts using temporary synthetic PDFs and SQLite only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from rag_app.documents.records import Store, now
from rag_app.errors import ServiceError
from rag_app.job_worker import ServiceJobWorker
from rag_app.jobs import JobConflict, JobQueue, work
from rag_app.retrieval.index import rebuild, status
from rag_app.retrieval.search import search
from rag_app.upload_intents import UploadIntents
from tests.fixtures import pdf_bytes


def wait_for(check, seconds=10):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        value = check()
        if value:
            return value
        threading.Event().wait(.01)
    raise AssertionError('Synthetic durable-import worker did not finish before its deadline')


class UploadIntentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='rag-upload-intents-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(self.root)
        self.store.initialize()
        self.queue = JobQueue(self.root)
        self.queue.initialize()
        self.notify = Mock()
        self.intents = UploadIntents(self.store, enabled=True, queue=self.queue, notify=self.notify)
        self.intents.initialize()
        self.content = pdf_bytes(['ZXINT428 synthetic upload intent'])
        self.filename = 'synthetic-private-name.pdf'
        self.source_url = 'https://synthetic.invalid/private-source'
        self.version = 'private-version-marker'

    def ingest(self, request=None, **changes):
        values = {'content': self.content, 'filename': self.filename,
                  'source_url': self.source_url, 'version': self.version,
                  'request_id': request or uuid4().hex}
        values.update(changes)
        return self.intents.ingest(**values)

    def row(self, request):
        with self.store.connection() as connection:
            row = connection.execute('SELECT * FROM upload_intents WHERE request_id=?', (UUID(request).hex,)).fetchone()
            return dict(row) if row else None

    def document_count(self):
        with self.store.connection() as connection:
            return connection.execute('SELECT count(*) FROM documents').fetchone()[0]

    def assert_error(self, code, call, status=None):
        with self.assertRaises(ServiceError) as caught:
            call()
        self.assertEqual(caught.exception.code, code)
        if status is not None:
            self.assertEqual(caught.exception.http_status, status)

    def assert_parsed_intent(self, receipt):
        document = self.store.get(receipt['document_id'])
        self.assertEqual(document['status'], 'parsed')
        self.assertIn('ZXINT428', self.store.page(receipt['document_id'], 1)['text'])
        self.assertEqual((self.store.originals / (receipt['document_id'] + '.pdf')).read_bytes(), self.content)
        with self.store.connection() as connection:
            evidence = connection.execute('SELECT revision_id FROM document_evidence WHERE document_id=?',
                                          (receipt['document_id'],)).fetchone()
        self.assertIsNotNone(evidence)
        self.assertEqual(self.row(receipt['request_id'])['source_revision_id'], evidence[0])

    def test_startup_rejects_incompatible_optional_schema_before_original_cleanup(self):
        document = str(uuid4())
        timestamp = now()
        with self.store.connection() as connection:
            connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)",
                               (document, 'synthetic.pdf', len(self.content), timestamp, timestamp))
            connection.execute('ALTER TABLE upload_intents ADD COLUMN unsupported TEXT')
        original = self.store.originals / (document + '.pdf')
        original.write_bytes(self.content)
        self.assert_error('UPLOAD_INTENT_SCHEMA_INVALID', Store(self.root).initialize, 503)
        self.assertEqual(original.read_bytes(), self.content)
        with self.store.connection() as connection:
            self.assertEqual(connection.execute('SELECT status FROM documents WHERE document_id=?', (document,)).fetchone()[0], 'received')

    def test_startup_rejects_receipt_policy_and_identity_before_recovery(self):
        from rag_app.upload_intents import index_job_id
        for corruption in ('policy_version', 'job_id', 'request_id'):
            with self.subTest(corruption=corruption):
                request, document, timestamp = uuid4().hex, str(uuid4()), now()
                with self.store.connection() as connection:
                    connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)",
                                       (document, 'synthetic.pdf', len(self.content), timestamp, timestamp))
                    connection.execute('INSERT INTO upload_intents VALUES(?,?,?,?,?,?,?,?,?,?)',
                                       (request, document, index_job_id(request), 1, 'a'*64, None, 'receiving', None, timestamp, timestamp))
                    connection.execute('PRAGMA ignore_check_constraints=ON')
                    value = 99 if corruption == 'policy_version' else uuid4().hex if corruption == 'job_id' else 'invalid-request'
                    connection.execute('UPDATE upload_intents SET ' + corruption + '=? WHERE document_id=?', (value, document))
                original = self.store.originals / (document + '.pdf')
                original.write_bytes(self.content)
                self.assert_error('UPLOAD_INTENT_INVALID', Store(self.root).initialize, 503)
                self.assertEqual(original.read_bytes(), self.content)
                with self.store.connection() as connection:
                    self.assertEqual(connection.execute('SELECT status FROM documents WHERE document_id=?', (document,)).fetchone()[0], 'received')
                    self.assertEqual(connection.execute('SELECT state FROM upload_intents WHERE document_id=?', (document,)).fetchone()[0], 'receiving')
                    connection.execute('DELETE FROM upload_intents WHERE document_id=?', (document,))
                    connection.execute('DELETE FROM documents WHERE document_id=?', (document,))
                original.unlink()

    def test_startup_rejects_empty_receipt_affinity_mismatch_before_cleanup(self):
        from rag_app.upload_intents import SCHEMA
        for before, after in (('policy_version INTEGER', 'policy_version TEXT'),
                              ('request_id TEXT', 'request_id NUMERIC')):
            with self.subTest(column=before):
                document, timestamp = str(uuid4()), now()
                with self.store.connection() as connection:
                    connection.execute('DROP TABLE upload_intents')
                    connection.execute(SCHEMA.replace(before, after))
                    connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)",
                                       (document, 'synthetic.pdf', len(self.content), timestamp, timestamp))
                original = self.store.originals / (document + '.pdf')
                original.write_bytes(self.content)
                self.assert_error('UPLOAD_INTENT_SCHEMA_INVALID', Store(self.root).initialize, 503)
                self.assertEqual(original.read_bytes(), self.content)
                with self.store.connection() as connection:
                    self.assertEqual(connection.execute('SELECT status FROM documents WHERE document_id=?', (document,)).fetchone()[0], 'received')
                    self.assertEqual(connection.execute('SELECT count(*) FROM upload_intents').fetchone()[0], 0)
                    connection.execute('DELETE FROM documents WHERE document_id=?', (document,))
                original.unlink()

    def test_startup_rejects_partial_document_uniqueness_before_cleanup(self):
        from rag_app.upload_intents import SCHEMA
        document, timestamp = str(uuid4()), now()
        with self.store.connection() as connection:
            connection.execute('DROP TABLE upload_intents')
            connection.execute(SCHEMA.replace('document_id TEXT NOT NULL UNIQUE', 'document_id TEXT NOT NULL'))
            connection.execute("CREATE UNIQUE INDEX partial_doc_identity ON upload_intents(document_id) WHERE state='pending'")
            connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)",
                               (document, 'synthetic.pdf', len(self.content), timestamp, timestamp))
        original = self.store.originals / (document + '.pdf')
        original.write_bytes(self.content)
        self.assert_error('UPLOAD_INTENT_SCHEMA_INVALID', Store(self.root).initialize, 503)
        self.assertEqual(original.read_bytes(), self.content)
        with self.store.connection() as connection:
            self.assertEqual(connection.execute('SELECT status FROM documents WHERE document_id=?', (document,)).fetchone()[0], 'received')

    def test_disabled_construction_and_missing_reads_create_nothing(self):
        root = self.root / 'absent-store'
        disabled = UploadIntents(Store(root))
        self.assertFalse(root.exists())
        request = uuid4().hex
        self.assert_error('UPLOAD_REQUEST_NOT_FOUND', lambda: disabled.get(request), 404)
        self.assertEqual(disabled.list(), {'items': [], 'total': 0, 'limit': 20, 'offset': 0})
        self.assertIsNone(disabled.replay(self.content, self.filename, None, None, request))
        self.assert_error('JOBS_DISABLED', lambda: disabled.ingest(self.content, self.filename, None, None, request), 503)
        self.assertFalse(root.exists())

    def test_legacy_disabled_reads_do_not_add_optional_schema_or_jobs(self):
        root = self.root / 'legacy'
        store = Store(root)
        store.initialize()
        disabled = UploadIntents(store)
        self.assertEqual(disabled.list()['items'], [])
        self.assert_error('UPLOAD_REQUEST_NOT_FOUND', lambda: disabled.get(uuid4().hex), 404)
        with store.connection() as connection:
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='upload_intents'").fetchone())
        self.assertFalse((root / 'jobs.sqlite3').exists())

    def test_parsed_intent_has_stable_identity_and_private_receipt(self):
        request = str(uuid4())
        receipt = self.ingest(request)
        self.assertEqual(receipt['request_id'], UUID(request).hex)
        self.assertEqual(str(UUID(receipt['document_id'])), receipt['document_id'])
        self.assertEqual(receipt['job_id'], uuid5(NAMESPACE_URL, 'rag-playground/upload-index/v1/' + UUID(request).hex).hex)
        self.assertEqual((receipt['state'], receipt['upload_state'], receipt['dispatch_state']), ('pending', 'parsed', 'pending'))
        self.assertEqual(self.queue.list(), [])
        self.assert_parsed_intent(receipt)
        serialized = json.dumps(receipt)
        for private in (self.filename, self.source_url, self.version, 'ZXINT428', 'request_fingerprint', 'source_revision_id'):
            self.assertNotIn(private, serialized)
        with patch('rag_app.documents.records.parse_pdf', side_effect=AssertionError('replay must not parse')):
            replayed = self.ingest(request.upper())
        self.assertEqual(replayed, receipt)
        self.assertEqual(self.document_count(), 1)

    def test_same_key_concurrent_uploads_reserve_once_and_never_reparse(self):
        import rag_app.documents.records as records
        entered, release = threading.Event(), threading.Event()
        real_parse = records.parse_pdf
        request = uuid4().hex

        def blocked_parse(path):
            entered.set()
            if not release.wait(8):
                raise RuntimeError('Synthetic parser release timed out')
            return real_parse(path)

        with patch.object(records, 'parse_pdf', side_effect=blocked_parse) as parser:
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(self.ingest, request)
                try:
                    self.assertTrue(entered.wait(5))
                    second = executor.submit(self.ingest, request).result(timeout=5)
                    self.assertEqual((second['state'], second['upload_state']), ('receiving', 'receiving'))
                    self.assertEqual(self.document_count(), 1)
                finally:
                    release.set()
                completed = first.result(timeout=5)
            self.assertEqual(parser.call_count, 1)
        self.assertEqual(second['document_id'], completed['document_id'])
        self.assertEqual(second['job_id'], completed['job_id'])
        self.assert_parsed_intent(completed)

    def test_same_key_changed_bytes_or_metadata_conflicts_without_new_document(self):
        request = uuid4().hex
        receipt = self.ingest(request)
        for change in ({'content': pdf_bytes(['other synthetic text'])}, {'filename': 'other.pdf'},
                       {'source_url': 'https://synthetic.invalid/other'}, {'version': 'other'}):
            with self.subTest(change=next(iter(change))):
                self.assert_error('UPLOAD_REQUEST_CONFLICT', lambda: self.ingest(request, **change), 409)
        self.assertEqual(self.document_count(), 1)
        self.assert_parsed_intent(receipt)

    def test_parse_failure_receipt_is_replayable_without_reparsing(self):
        request, empty_pdf = uuid4().hex, pdf_bytes([''])
        with self.assertRaises(ServiceError) as caught:
            self.ingest(request, content=empty_pdf)
        self.assertEqual(caught.exception.http_status, 422)
        failed = self.intents.get(request)
        self.assertEqual((failed['state'], failed['upload_state'], failed['dispatch_state']),
                         ('parse_failed', 'failed', 'not_ready'))
        with patch('rag_app.documents.records.parse_pdf', side_effect=AssertionError('failed replay must not parse')):
            repeated = UploadIntents(self.store).ingest(empty_pdf, self.filename, self.source_url, self.version, request)
        self.assertEqual(repeated, failed)
        self.assertEqual(self.document_count(), 1)
        self.assertEqual(self.queue.list(), [])

    def test_receipt_list_is_bounded_and_can_show_newest_first(self):
        receipts = [self.ingest() for _ in range(3)]
        first = self.intents.list(limit=1, newest_first=True)
        second = self.intents.list(limit=1, offset=1, newest_first=True)
        self.assertEqual((first['total'], first['limit'], first['offset']), (3, 1, 0))
        self.assertEqual(first['items'][0]['request_id'], receipts[2]['request_id'])
        self.assertEqual(second['items'][0]['request_id'], receipts[1]['request_id'])
        self.assertEqual(self.intents.list(limit=1)['items'][0]['request_id'], receipts[0]['request_id'])
        self.assertNotIn('request_fingerprint', json.dumps(first))

    def test_failed_reservation_rolls_back_document_and_receipt_together(self):
        with self.store.connection() as connection:
            connection.execute("CREATE TRIGGER reject_intent BEFORE INSERT ON upload_intents BEGIN SELECT RAISE(FAIL, 'synthetic reservation'); END")
        request = uuid4().hex
        with self.assertRaises(ServiceError):
            self.ingest(request)
        self.assertEqual(self.document_count(), 0)
        self.assertIsNone(self.row(request))
        self.assertEqual(list(self.store.originals.iterdir()), [])

    def test_failed_pending_transition_cannot_leave_committed_parsed_content(self):
        with self.store.connection() as connection:
            connection.execute("CREATE TRIGGER reject_pending BEFORE UPDATE ON upload_intents WHEN NEW.state='pending' BEGIN SELECT RAISE(FAIL, 'synthetic parse commit'); END")
        request = uuid4().hex
        with self.assertRaises(ServiceError):
            self.ingest(request)
        with self.store.connection() as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM pages').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT count(*) FROM document_evidence').fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM documents WHERE status='parsed'").fetchone()[0], 0)
        self.assertNotEqual(self.row(request)['state'], 'pending')
        self.assertEqual(self.queue.list(), [])

    def test_disabled_existing_replay_is_readonly_even_without_jobs_database(self):
        receipt = self.ingest()
        before = self.row(receipt['request_id'])
        self.queue.db.unlink()
        disabled = UploadIntents(self.store)
        self.notify.reset_mock()
        with patch('rag_app.documents.records.parse_pdf', side_effect=AssertionError('disabled replay must not parse')):
            fetched = disabled.get(receipt['request_id'])
            listed = disabled.list()
            replayed = disabled.replay(self.content, self.filename, self.source_url, self.version, receipt['request_id'])
            repeated = disabled.ingest(self.content, self.filename, self.source_url, self.version, receipt['request_id'])
        for result in (fetched, replayed, repeated, listed['items'][0]):
            self.assertEqual((result['request_id'], result['document_id'], result['job_id']),
                             (receipt['request_id'], receipt['document_id'], receipt['job_id']))
            self.assertIsNone(result['job'])
        self.assertEqual(self.row(receipt['request_id']), before)
        self.assertFalse(self.queue.db.exists())
        self.notify.assert_not_called()
        self.assert_error('JOBS_DISABLED', lambda: disabled.dispatch(receipt['request_id'], confirmed_uncertainty=True), 503)

    def test_delete_scrubs_receipt_and_same_key_never_resurrects(self):
        receipt = self.ingest()
        self.store.delete(receipt['document_id'], lambda _: None)
        raw = self.row(receipt['request_id'])
        self.assertEqual(raw['state'], 'deleted')
        self.assertIsNone(raw['request_fingerprint'])
        self.assertIsNone(raw['source_revision_id'])
        deleted = UploadIntents(self.store).get(receipt['request_id'])
        self.assertEqual((deleted['upload_state'], deleted['dispatch_state']), ('deleted', 'deleted'))
        self.assert_error('DOCUMENT_DELETED', lambda: self.ingest(receipt['request_id']), 410)
        self.assert_error('DOCUMENT_DELETED', lambda: self.ingest(receipt['request_id'], content=pdf_bytes(['different'])), 410)
        self.assert_error('DOCUMENT_DELETED', lambda: self.intents.dispatch(receipt['request_id'], confirmed_uncertainty=True), 410)
        self.assertEqual(self.document_count(), 0)
        self.assertEqual(self.queue.list(), [])
        self.assertFalse((self.store.originals / (receipt['document_id'] + '.pdf')).exists())

    def test_tombstone_and_receipt_scrub_roll_back_together(self):
        receipt = self.ingest()
        with self.store.connection() as connection:
            connection.execute("CREATE TRIGGER reject_deleted_intent BEFORE UPDATE ON upload_intents WHEN NEW.state='deleted' BEGIN SELECT RAISE(FAIL, 'synthetic scrub'); END")
        with self.assertRaises(ServiceError):
            self.store.delete(receipt['document_id'], lambda _: None)
        self.assert_error('DELETION_NOT_FOUND', lambda: self.store.deletion_status(receipt['document_id']), 404)
        self.assertEqual(self.row(receipt['request_id'])['state'], 'pending')
        self.assertIsNotNone(self.row(receipt['request_id'])['request_fingerprint'])
        self.assert_parsed_intent(receipt)

    def test_restart_does_not_publish_missing_history_without_literal_confirmation(self):
        receipt = self.ingest()
        with (patch.object(self.queue, 'enqueue', side_effect=AssertionError('recovery must not enqueue')),
              patch.object(self.queue, 'retry', side_effect=AssertionError('recovery must not retry'))):
            self.intents.recover()
        uncertain = self.intents.get(receipt['request_id'])
        self.assertEqual((uncertain['state'], uncertain['dispatch_state']), ('dispatch_uncertain', 'uncertain'))
        self.intents.publish_pending(limit=1)
        self.assertEqual(self.queue.list(), [])
        for confirmation in (False, None, 1, 'true'):
            with self.subTest(confirmation=confirmation):
                self.assert_error('UPLOAD_CONFIRMATION_REQUIRED',
                                  lambda: self.intents.dispatch(receipt['request_id'], confirmed_uncertainty=confirmation), 409)
        published = self.intents.dispatch(receipt['request_id'], confirmed_uncertainty=True)
        self.assertEqual(published['dispatch_state'], 'accepted')
        self.assertEqual(published['job']['job_id'], receipt['job_id'])
        self.assertEqual((published['job']['state'], published['job']['attempts']), ('queued', 0))
        self.assertEqual(len(self.queue.list()), 1)

    def test_existing_failed_or_interrupted_job_is_never_retried_by_recovery_or_dispatch(self):
        for outcome in ('failed', 'interrupted'):
            with self.subTest(outcome=outcome):
                receipt = self.ingest()
                self.intents.dispatch(receipt['request_id'])
                claim = self.queue._claim(origin='http')
                self.assertEqual(claim[0], receipt['job_id'])
                if outcome == 'failed':
                    self.queue._finish(claim[0], claim[1], error_code='SYNTHETIC_FAILURE')
                else:
                    self.queue._recover()
                original = self.queue.get(receipt['job_id'])
                with patch.object(self.queue, 'retry', side_effect=AssertionError('execution retry must stay explicit')):
                    self.intents.recover()
                    observed = self.intents.dispatch(receipt['request_id'], confirmed_uncertainty=True)
                self.assertEqual(observed['job'], original)
                self.assertEqual((observed['job']['state'], observed['job']['attempts']), (outcome, 1))

    def test_published_receipt_with_lost_jobs_history_is_blocked(self):
        receipt = self.ingest()
        self.intents.dispatch(receipt['request_id'])
        with sqlite3.connect(self.queue.db) as connection:
            connection.execute('DELETE FROM jobs WHERE job_id=?', (receipt['job_id'],))
        self.intents.recover()
        self.assert_error('JOB_RECEIPT_MISSING',
                          lambda: self.intents.dispatch(receipt['request_id'], confirmed_uncertainty=True), 409)
        self.intents.publish_pending(limit=1)
        self.assertEqual(self.queue.list(), [])
        self.assert_parsed_intent(receipt)

    def test_held_durable_jobs_inherit_the_execution_time_mode_and_replay(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                receipt = self.ingest(content=pdf_bytes(['The command accepts --x.']))
                request, document, ident = (receipt[key] for key in ('request_id', 'document_id', 'job_id'))
                rebuild(self.store, lexical='tf')
                self.intents.dispatch(request)
                if legacy:
                    old = {'version': 1, 'operation': 'rebuild', 'document_ids': [document], 'lexical': 'tf'}
                    with sqlite3.connect(self.queue.db) as connection:
                        connection.execute('UPDATE jobs SET payload_json=? WHERE job_id=?', (json.dumps(old), ident))
                rebuild(self.store, lexical='tf_technical')
                self.assertEqual(self.intents.get(request)['dispatch_state'], 'accepted')
                self.assertEqual(self.queue.replay_http(document, ident)['state'], 'queued')
                self.assertEqual(self.queue.enqueue([document], request_id=ident)['job_id'], ident)
                if legacy:
                    with sqlite3.connect(self.queue.db) as connection:
                        connection.execute('UPDATE jobs SET payload_json=? WHERE job_id=?', (json.dumps(old, indent=2), ident))
                    self.assertEqual(self.queue.replay_http(document, ident)['state'], 'queued')
                    self.assertEqual(self.intents.get(request)['dispatch_state'], 'accepted')
                    with self.assertRaises(JobConflict):
                        self.queue.enqueue([document], request_id=ident)
                self.assertEqual(work(self.queue)['jobs'][0]['state'], 'succeeded')
                self.assertEqual(self.intents.dispatch(request)['job']['attempts'], 1)
                self.assertEqual(status(self.store)['lexical'], 'tf_technical')
                self.assertTrue(search(self.store, '--x', [document])['citations'])

    def test_malformed_http_policy_is_rejected_by_receipt_replay_and_execution(self):
        for changes, attempts in (({'version': 1.0}, 3), ({'version': True}, 3),
                                  ({'version': 2.0, 'lexical': 'active'}, 3), ({'extra': 0}, 3),
                                  ({'lexical': 'tf_technical'}, 3), ({'document_ids': None}, 3), ({}, 4)):
            with self.subTest(changes=changes, attempts=attempts):
                receipt = self.ingest()
                request, document, ident = (receipt[key] for key in ('request_id', 'document_id', 'job_id'))
                self.intents.dispatch(request)
                payload = {'version': 1, 'operation': 'rebuild', 'document_ids': [document], 'lexical': 'tf', **changes}
                with sqlite3.connect(self.queue.db) as connection:
                    connection.execute('UPDATE jobs SET payload_json=?,max_attempts=? WHERE job_id=?',
                                       (json.dumps(payload), attempts, ident))
                result = self.intents.get(request)
                failed = work(self.queue)['jobs'][0]
                self.assertEqual((result['dispatch_state'], result['job_lookup'], result['error_code']),
                                 ('blocked', 'conflict', 'JOB_CONFLICT'))
                with self.assertRaises(JobConflict):
                    self.queue.replay_http(document, ident)
                self.assertEqual((failed['state'], failed['error_code']), ('failed', 'JOB_PAYLOAD_INVALID'))
                self.assertIsNone(status(self.store)['index_id'])

    def test_lost_publishing_transition_commit_ack_remains_manually_recoverable(self):
        receipt = self.ingest()
        original_connection = self.store.connection
        injected = []

        @contextmanager
        def connection():
            publishing = False
            with original_connection() as active:
                yield active
                if active.in_transaction:
                    raw = active.execute('SELECT state FROM upload_intents WHERE request_id=?', (receipt['request_id'],)).fetchone()
                    publishing = raw is not None and raw[0] == 'publishing'
            if publishing and not injected:
                injected.append(True)
                raise sqlite3.OperationalError('synthetic acknowledgement lost after publishing commit')

        with patch.object(self.store, 'connection', connection), patch.object(self.queue, 'enqueue', wraps=self.queue.enqueue) as enqueue:
            uncertain = self.intents.dispatch(receipt['request_id'])
            enqueue.assert_not_called()
        self.assertEqual(injected, [True])
        self.assertEqual((uncertain['state'], uncertain['dispatch_state']), ('dispatch_uncertain', 'uncertain'))
        self.assertEqual(self.queue.list(), [])
        self.intents.publish_pending()
        self.assertEqual(self.queue.list(), [])
        self.assert_error('UPLOAD_CONFIRMATION_REQUIRED', lambda: self.intents.dispatch(receipt['request_id']), 409)
        accepted = self.intents.dispatch(receipt['request_id'], confirmed_uncertainty=True)
        self.assertEqual((accepted['job_id'], accepted['job']['attempts']), (receipt['job_id'], 0))
        self.assertEqual(len(self.queue.list()), 1)
        self.assert_parsed_intent(receipt)

    def test_failed_publication_cas_does_not_demote_another_dispatcher(self):
        receipt = self.ingest()
        original_job = self.intents._job

        def another_dispatcher(row):
            result = original_job(row)
            # Simulate a stale initial row after a competing owner acquired the
            # publishing state; failed CAS must not grant us that ownership.
            with self.store.connection() as connection:
                connection.execute("UPDATE upload_intents SET state='publishing',updated_at=? WHERE request_id=?",
                                   ('other-owner', receipt['request_id']))
            return result

        with patch.object(self.intents, '_job', another_dispatcher), patch.object(self.intents, '_uncertain') as uncertain:
            self.assert_error('UPLOAD_DISPATCH_BUSY', lambda: self.intents.dispatch(receipt['request_id']), 409)
            uncertain.assert_not_called()
        self.assertEqual(self.row(receipt['request_id'])['state'], 'publishing')
        self.assertEqual(self.row(receipt['request_id'])['updated_at'], 'other-owner')
        self.assertEqual(self.queue.list(), [])

    def test_publication_ack_failure_preserves_parsed_source_and_original_job(self):
        receipt = self.ingest()
        with self.store.connection() as connection:
            connection.execute("CREATE TRIGGER reject_publish_ack BEFORE UPDATE ON upload_intents WHEN NEW.state='published' BEGIN SELECT RAISE(FAIL, 'synthetic publish acknowledgement'); END")
        with patch.object(self.store, '_cleanup_failed_upload', side_effect=AssertionError('publication cannot clean parsed uploads')):
            try:
                self.intents.dispatch(receipt['request_id'])
            except ServiceError:
                pass
        self.assert_parsed_intent(receipt)
        original = self.queue.get(receipt['job_id'])
        self.assertEqual((original['state'], original['attempts']), ('queued', 0))
        observed = self.intents.get(receipt['request_id'])
        self.assertEqual((observed['dispatch_state'], observed['job']), ('accepted', original))
        with self.store.connection() as connection:
            connection.execute('DROP TRIGGER reject_publish_ack')
        with (patch.object(self.queue, 'enqueue', side_effect=AssertionError('reconcile the existing receipt')),
              patch.object(self.queue, 'retry', side_effect=AssertionError('do not retry execution'))):
            self.intents.recover()
        self.assertEqual(self.intents.get(receipt['request_id'])['job'], original)
        self.assertEqual(len(self.queue.list()), 1)

    @contextmanager
    def lost_parse_commit_ack(self, request, *, unreadable=False):
        original_connection, original_connect = self.store.connection, sqlite3.connect
        state = {'injected': False, 'deny_reads': False}

        @contextmanager
        def connection():
            committed_pending = False
            with original_connection() as active:
                yield active
                if active.in_transaction:
                    row = active.execute('SELECT state FROM upload_intents WHERE request_id=?', (request,)).fetchone()
                    committed_pending = row is not None and row[0] == 'pending'
            if committed_pending and not state['injected']:
                state.update(injected=True, deny_reads=unreadable)
                raise sqlite3.OperationalError('synthetic acknowledgement lost after parse commit')

        def connect(*args, **kwargs):
            if state['deny_reads']:
                raise sqlite3.OperationalError('synthetic outcome reads unavailable')
            return original_connect(*args, **kwargs)

        with patch.object(self.store, 'connection', connection), patch('sqlite3.connect', side_effect=connect):
            yield state

    def test_lost_parse_commit_ack_never_deletes_jointly_committed_source(self):
        request = uuid4().hex
        with patch.object(self.store, '_cleanup_failed_upload', wraps=self.store._cleanup_failed_upload) as cleanup:
            with self.lost_parse_commit_ack(request) as fault:
                try:
                    self.ingest(request)
                except ServiceError:
                    pass
            self.assertTrue(fault['injected'])
            cleanup.assert_not_called()
        receipt = self.intents.get(request)
        self.assertEqual((receipt['state'], receipt['upload_state']), ('pending', 'parsed'))
        self.assert_parsed_intent(receipt)
        self.assertEqual(self.queue.list(), [])

    def test_unreadable_parse_commit_outcome_keeps_original_and_committed_rows(self):
        request = uuid4().hex
        with patch.object(self.store, '_cleanup_failed_upload', wraps=self.store._cleanup_failed_upload) as cleanup:
            with self.lost_parse_commit_ack(request, unreadable=True) as fault:
                with self.assertRaises(ServiceError) as caught:
                    self.ingest(request)
                self.assertGreaterEqual(caught.exception.http_status, 500)
            self.assertTrue(fault['injected'])
            cleanup.assert_not_called()
        self.assert_parsed_intent(self.intents.get(request))
        self.assertEqual(self.document_count(), 1)

    def test_source_revision_mismatch_blocks_dispatch_without_new_job(self):
        receipt = self.ingest()
        with self.store.connection() as connection:
            connection.execute('UPDATE document_evidence SET revision_id=? WHERE document_id=?', ('0' * 64, receipt['document_id']))
        with self.assertRaises(ServiceError):
            self.intents.dispatch(receipt['request_id'], confirmed_uncertainty=True)
        self.assertEqual(self.queue.list(), [])
        self.assertTrue((self.store.originals / (receipt['document_id'] + '.pdf')).exists())

    def test_disabled_store_startup_maintains_interrupted_upload_receipt(self):
        request, document = uuid4().hex, str(uuid4())
        job = uuid5(NAMESPACE_URL, 'rag-playground/upload-index/v1/' + request).hex
        stamp = now()
        with self.store.connection() as connection:
            connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)",
                               (document, 'synthetic.pdf', 8, stamp, stamp))
            connection.execute("INSERT INTO upload_intents VALUES(?,?,?,1,?,NULL,'receiving',NULL,?,?)",
                               (request, document, job, 'a' * 64, stamp, stamp))
        original = self.store.originals / (document + '.pdf')
        original.write_bytes(b'synthetic interrupted original')
        self.queue.db.unlink()
        reopened = Store(self.root)
        reopened.initialize()
        receipt = UploadIntents(reopened).get(request)
        self.assertEqual((receipt['state'], receipt['upload_state']), ('upload_interrupted', 'interrupted'))
        self.assertFalse(original.exists())
        self.assertFalse(self.queue.db.exists())

    def test_worker_publishes_new_pending_intent_without_handler_dispatch(self):
        root = self.root / 'worker-owned'
        store = Store(root)
        with ServiceJobWorker(store, durable_imports=True) as worker:
            store.initialize()
            worker.start()
            # A wake-up is only an optimization: lose it and rely on the
            # existing worker's bounded periodic outbox scan.
            with patch.object(worker._wake, 'set', return_value=None):
                receipt = worker.upload_intents.ingest(self.content, self.filename, None, None, uuid4().hex,
                                                       lease=worker.acquire_lease())

                def completed():
                    current = worker.upload_intents.get(receipt['request_id'])
                    return current if current['job'] and current['job']['state'] == 'succeeded' else None

                final = wait_for(completed)
            self.assertEqual(final['job_id'], receipt['job_id'])
            self.assertEqual(final['job']['attempts'], 1)
            self.assertTrue(store.get(receipt['document_id'])['queryable'])
            self.assertEqual(len(worker.queue.list()), 1)
        self.assertFalse(worker._thread.is_alive())


if __name__ == '__main__':
    unittest.main()
