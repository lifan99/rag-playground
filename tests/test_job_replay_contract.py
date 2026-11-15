"""Replay at the HTTP/queue boundary, using disposable SQLite and synthetic PDFs."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from rag_app.api import create_app
from rag_app.documents.records import now
from rag_app.errors import ServiceError
from rag_app.job_worker import ServiceJobWorker
from rag_app.jobs import JobConflict, JobQueue, _execute
from tests.fixtures import pdf_bytes


class HttpReplayContractTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix='rag-replay-contract-'))
        self.root = Path(temporary)
        # Exercise real routes/SQLite without allowing a background rebuild to
        # race the receipt assertions. No service socket or provider is used.
        release = threading.Event()
        self.enterContext(patch.object(ServiceJobWorker, '_run', lambda worker: release.wait(8)))
        self.app = create_app(self.root, background_jobs=True)
        self.client = self.enterContext(TestClient(self.app))
        self.addCleanup(release.set)  # Release before TestClient closes/joins its worker.
        self.worker = self.app.state.job_worker
        self.queue = self.worker.queue
        self.document = self.app.state.store.ingest(pdf_bytes(['ZX768 synthetic index replay']), 'synthetic.pdf')['document_id']
        self.request = str(uuid4())

    def post(self, request=None, document=None):
        return self.client.post('/documents/' + (document or self.document) + '/index-jobs',
                                json={'request_id': request or self.request})

    def accepted(self):
        response = self.post()
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def row(self, ident):
        from rag_app.db import connect
        with connect(self.queue.db) as connection:
            return tuple(connection.execute('SELECT * FROM jobs WHERE job_id=?', (ident,)).fetchone())

    def change(self, ident, **values):
        from rag_app.db import connect
        with connect(self.queue.db) as connection:
            for column, value in values.items():
                assert column in {'payload_json', 'origin', 'max_attempts'}
                connection.execute(f'UPDATE jobs SET {column}=? WHERE job_id=?', (value, ident))

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()['error']['code'], code)

    def test_replay_normalizes_uuid_forms_and_does_not_notify_or_read_source(self):
        original = self.accepted()
        before = self.row(original['job_id'])
        with patch.object(self.app.state.store, 'get', side_effect=AssertionError('replay must not read source')), \
             patch.object(self.worker, 'status', side_effect=AssertionError('replay must not check worker')), \
             patch.object(self.worker, 'notify') as notify:
            response = self.post(self.request.replace('-', '').upper(), self.document.upper())
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json(), original)
        self.assertEqual(self.row(original['job_id']), before)
        notify.assert_not_called()

    def test_deleted_source_and_failed_worker_do_not_block_existing_receipt(self):
        original = self.accepted()
        response = self.client.request('DELETE', '/documents/' + self.document, json={})
        self.assertEqual(response.status_code, 200, response.text)
        before = self.row(original['job_id'])
        with patch.object(self.worker, 'status', return_value={'state':'failed'}):
            self.assertEqual(self.post().json(), original)
            self.assert_error(self.post(str(uuid4())), 503, 'JOB_WORKER_UNAVAILABLE')
        self.assert_error(self.post(str(uuid4())), 410, 'DOCUMENT_DELETED')
        self.assertEqual(self.row(original['job_id']), before)

    def test_conflicting_replay_precedes_source_and_worker_checks(self):
        original = self.accepted()
        before = self.row(original['job_id'])
        with patch.object(self.app.state.store, 'get', side_effect=AssertionError('conflict must not read source')), \
             patch.object(self.worker, 'status', side_effect=AssertionError('conflict must precede worker status')):
            self.assert_error(self.post(document=str(uuid4())), 409, 'JOB_CONFLICT')
        self.assertEqual(self.row(original['job_id']), before)

    def test_replay_requires_strict_version_shape_origin_and_attempt_policy(self):
        original = self.accepted()
        payload = original['payload']
        variants = [{'payload_json': json.dumps({**payload, 'version': version})} for version in (True, 1.0, '1', None)]
        variants += [{'payload_json': raw} for raw in ('{', 'null', '[]')]
        variants += [{'payload_json': json.dumps(value)} for value in (
            {**payload, 'extra': 0}, {**payload, 'lexical': 'legacy_unique'},
            {**payload, 'document_ids': None}, {**payload, 'operation': 'other'})]
        variants += [{'origin':'offline'}] + [{'max_attempts': count} for count in (1, 2, 4, 5)]
        for changes in variants:
            with self.subTest(changes=changes):
                self.change(original['job_id'], payload_json=json.dumps(payload), origin='http', max_attempts=3)
                self.change(original['job_id'], **changes)
                before = self.row(original['job_id'])
                self.assert_error(self.post(), 409, 'JOB_CONFLICT')
                self.assertEqual(self.row(original['job_id']), before)

    def test_http_semantic_replay_and_enqueue_serialized_comparison_remain_distinct(self):
        original = self.accepted()
        raw = json.dumps(dict(reversed(list(original['payload'].items()))), indent=2)
        self.change(original['job_id'], payload_json=raw)
        before = self.row(original['job_id'])
        self.assertEqual(self.post().json(), original)
        with self.assertRaises(JobConflict):
            self.queue.enqueue([self.document], request_id=self.request)
        self.assertEqual(self.row(original['job_id']), before)

    def test_new_requests_check_worker_then_source_without_creating_jobs(self):
        with patch.object(self.worker, 'status', return_value={'state':'failed'}), \
             patch.object(self.app.state.store, 'get', side_effect=AssertionError('worker check must precede source')):
            self.assert_error(self.post(), 503, 'JOB_WORKER_UNAVAILABLE')
        self.assert_error(self.post(document=str(uuid4())), 404, 'DOCUMENT_NOT_FOUND')
        received = str(uuid4())
        with self.app.state.store.connection() as connection:
            connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)",
                               (received, 'synthetic.pdf', 0, now(), now()))
        self.assert_error(self.post(document=received), 409, 'DOCUMENT_NOT_PARSED')
        self.assertEqual(self.queue.list(), [])

    def test_failed_or_cancelled_receipts_are_readonly_and_do_not_reset_retry_limits(self):
        original = self.accepted()
        ident = original['job_id']
        for attempt in (1, 2, 3):
            claim = self.queue._claim(origin='http')
            self.assertEqual(claim[0], ident)
            with self.assertRaises(JobConflict):
                self.queue._finish(ident, 'not-the-owner', result={})
            self.queue._finish(ident, claim[1], error_code='SYNTHETIC_FAILURE')
            before = self.row(ident)
            repeated = self.post()
            self.assertEqual(repeated.status_code, 202, repeated.text)
            self.assertEqual((repeated.json()['state'], repeated.json()['attempts']), ('failed', attempt))
            self.assertEqual(self.row(ident), before)
            if attempt < 3:
                self.queue.retry(ident)
        with self.assertRaises(JobConflict):
            self.queue.retry(ident)
        self.request = str(uuid4())
        cancelled = self.accepted()
        self.queue.cancel(cancelled['job_id'])
        before = self.row(cancelled['job_id'])
        self.assertEqual(self.post().json()['state'], 'cancelled')
        self.assertEqual(self.row(cancelled['job_id']), before)

    def test_http_body_remains_strict_and_never_creates_an_offline_job(self):
        for body in ({}, {'request_id': True}, {'request_id': 1}, {'request_id':'bad'},
                     {'request_id':self.request, 'lexical':'tf'}, {'request_id':self.request, 'max_attempts':3}):
            with self.subTest(body=body):
                response = self.client.post('/documents/' + self.document + '/index-jobs', json=body)
                self.assert_error(response, 422, 'INVALID_REQUEST')
        self.assertEqual(self.queue.list(), [])


class QueueReplayBoundaryTests(unittest.TestCase):
    def test_http_constraints_do_not_narrow_offline_scopes_or_modes(self):
        with tempfile.TemporaryDirectory(prefix='rag-replay-queue-') as temporary:
            queue = JobQueue(Path(temporary))
            queue.initialize()
            a, b, request = str(uuid4()), str(uuid4()), str(uuid4())
            for mode in ('tf', 'legacy_unique', 'tf_technical'):
                for scope in (None, [a, b, a.upper()]):
                    job = queue.enqueue(scope, lexical=mode, max_attempts=5)
                    self.assertEqual(job['origin'], 'offline')
                    self.assertEqual(job['payload']['document_ids'], sorted([a, b]) if scope else None)
            for kwargs in ({'document_ids':None}, {'document_ids':[]}, {'document_ids':[a,b]},
                           {'document_ids':[a], 'lexical':'legacy_unique'}, {'document_ids':[a], 'max_attempts':2}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    queue.enqueue(request_id=request, **kwargs)
            for limit in (True, 3.0, '3', 0, 6):
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    queue.enqueue([a], max_attempts=limit)
            job = queue.enqueue([a.upper(), a], request_id=request.upper())
            self.assertEqual((job['origin'], job['max_attempts']), ('http', 3))
            self.assertEqual(queue.enqueue([a], request_id=request), job)

    def test_persisted_payload_validation_stays_at_the_execution_boundary(self):
        payload = {'version':1, 'operation':'rebuild', 'document_ids':None, 'lexical':'tf'}
        bad = [{**payload, 'version':version} for version in (True, 1.0, '1', None)]
        bad += [{**payload, 'document_ids':scope} for scope in ([], 'all', ['invalid'])]
        bad += [{**payload, 'extra':1}, None, []]
        with patch('rag_app.jobs.rebuild') as rebuild:
            for value in bad:
                with self.subTest(value=value), self.assertRaises(ServiceError) as error:
                    _execute(object(), value)
                self.assertEqual(error.exception.code, 'JOB_PAYLOAD_INVALID')
            rebuild.assert_not_called()


if __name__ == '__main__':
    unittest.main()
