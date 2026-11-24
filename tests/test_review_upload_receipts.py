"""Durable receipts for locally generated, image-only source documents."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.jobs import JobQueue
from rag_app.upload_intents import UploadIntents
from tests import test_recovery_audit as audit_fixture
from tests.fixtures import pdf_bytes
from tests.test_multiformat_ingestion import scan_pdf
from tests.test_upload_intent_audit import SCHEMA as LEGACY_RECEIPT_SCHEMA


class ReviewReceiptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root)
        self.store.initialize()
        self.queue = JobQueue(self.root)
        self.queue.initialize()
        self.notify = Mock()
        self.intents = UploadIntents(self.store, enabled=True, queue=self.queue, notify=self.notify)
        self.request = uuid4().hex
        self.scan = scan_pdf(include_text=False)

    def upload(self, intents):
        return intents.ingest(self.scan, 'scan.pdf', None, 'v1', self.request)

    def test_review_receipt_survives_restart_without_publishing_and_is_scrubbed_on_delete(self):
        self.intents.initialize()
        receipt = self.upload(self.intents)
        self.assertEqual((receipt['state'], receipt['upload_state'], receipt['dispatch_state']),
                         ('needs_review', 'needs_review', 'not_ready'))
        self.assertIsNone(receipt['job'])
        self.assertIsNone(receipt['error_code'])
        self.notify.assert_not_called()
        ident = receipt['document_id']
        original = self.store.originals / (ident + '.pdf')
        self.assertEqual(original.read_bytes(), self.scan)
        page = self.store.page(ident, 1)
        self.assertEqual((page['text'], page['source_unit']['quality']), ('', 'needs_ocr'))
        self.assertEqual(self.store.get(ident)['provenance']['document_version'], 'v1')
        with self.store.connection() as conn:
            revision, from_receipt = conn.execute(
                'SELECT e.revision_id,i.source_revision_id FROM document_evidence e '
                'JOIN upload_intents i USING(document_id) WHERE document_id=?', (ident,)).fetchone()
            self.assertIsNotNone(revision)
            self.assertEqual(revision, from_receipt)
        self.assertFalse(self.store.get(ident)['queryable'])
        restored = Store(self.root)
        restored.initialize()
        intents = UploadIntents(restored, enabled=True, queue=self.queue, notify=self.notify)
        intents.initialize()
        intents.recover()
        intents.publish_pending()
        with patch.object(restored, 'ingest', side_effect=AssertionError('replay must not parse again')):
            self.assertEqual(receipt, self.upload(intents))
        self.assertEqual(intents.list()['items'], [receipt])
        with self.assertRaises(ServiceError) as caught:
            intents.dispatch(self.request, confirmed_uncertainty=True)
        self.assertEqual((caught.exception.http_status, caught.exception.code), (409, 'DOCUMENT_NEEDS_REVIEW'))
        self.assertEqual(self.queue.list(), [])
        self.notify.assert_not_called()
        restored.delete(ident, lambda *_: None)
        self.assertFalse(original.exists())
        self.assertEqual(intents.get(self.request)['state'], 'deleted')
        with self.assertRaises(ServiceError) as caught:
            self.upload(intents)
        self.assertEqual(caught.exception.http_status, 410)
        with restored.connection() as conn:
            self.assertEqual(tuple(conn.execute(
                'SELECT request_fingerprint,source_revision_id FROM upload_intents').fetchone()), (None, None))

    def test_migrate_legacy_state_constraint_preserves_rows_indexes_and_replay(self):
        with self.store.connection() as conn:
            conn.executescript(LEGACY_RECEIPT_SCHEMA)
            conn.execute('CREATE INDEX source_revision_lookup ON upload_intents(source_revision_id)')
            conn.execute('CREATE TABLE receipt_events(request_id TEXT REFERENCES upload_intents(request_id) '
                         'ON DELETE CASCADE)')
            conn.execute('CREATE TRIGGER observe_receipt AFTER INSERT ON upload_intents BEGIN '
                         'INSERT INTO receipt_events VALUES(NEW.request_id); END')
        request = uuid4().hex
        text = pdf_bytes(['Legacy source.'])
        receipt = self.intents.ingest(text, 'legacy.pdf', request_id=request)
        self.intents.initialize()
        self.intents.initialize()
        self.assertEqual(self.intents.ingest(text, 'legacy.pdf', request_id=request), receipt)
        with self.store.connection() as conn:
            indexes = {r['name'] for r in conn.execute('PRAGMA index_list(upload_intents)')}
            self.assertIn('upload_intents_pending', indexes)
            self.assertIn('source_revision_lookup', indexes)
        self.assertEqual(self.upload(self.intents)['state'], 'needs_review')
        with self.store.connection() as conn:
            events = [row[0] for row in conn.execute('SELECT request_id FROM receipt_events ORDER BY rowid')]
            self.assertEqual(events, [request, self.request])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_lost_review_commit_acknowledgement_preserves_original_and_revision(self):
        self.intents.initialize()
        connect = self.store.connection
        injected = []

        @contextmanager
        def lose_ack_after_storage():
            with connect() as conn:
                yield conn
                committed_review = conn.in_transaction and conn.execute(
                    "SELECT 1 FROM upload_intents WHERE request_id=? AND state='needs_review'",
                    (self.request,)).fetchone()
            if committed_review and not injected:
                injected.append(True)
                raise sqlite3.OperationalError('synthetic lost commit acknowledgement')

        with (patch.object(self.store, 'connection', lose_ack_after_storage),
              patch.object(self.store, '_cleanup_failed_upload', wraps=self.store._cleanup_failed_upload) as cleanup):
            receipt = self.upload(self.intents)
            cleanup.assert_not_called()
        self.assertTrue(injected)
        self.assertEqual(receipt['state'], 'needs_review')
        self.assertEqual((self.store.originals / (receipt['document_id'] + '.pdf')).read_bytes(), self.scan)
        self.assertEqual(self.queue.list(), [])

    def test_snapshot_review_receipt_accepts_matching_revision_and_flags_unexpected_job(self):
        fixture = audit_fixture.RecoveryAuditTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        intents = UploadIntents(fixture.store, enabled=True, queue=fixture.queue)
        intents.initialize()
        receipt = self.upload(intents)
        first = fixture.inspect(fixture.snapshot())
        self.assertEqual(first['components']['upload_intents']['states'], {'needs_review': 1})
        self.assertFalse(any(code.startswith('UPLOAD_INTENT_') for code in fixture.codes(first)),
                         fixture.codes(first))
        fixture.queue.enqueue([receipt['document_id']], request_id=receipt['job_id'])
        second = fixture.inspect(fixture.snapshot())
        self.assertIn('UPLOAD_INTENT_JOB_BEFORE_READY', fixture.codes(second))
