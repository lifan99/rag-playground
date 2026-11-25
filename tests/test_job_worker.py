"""Real service-thread and SQLite tests using only isolated synthetic documents."""
from concurrent.futures import ThreadPoolExecutor
import asyncio
import fcntl
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from rag_app.api import create_app
from rag_app.documents.records import Store, now
from rag_app.errors import ServiceError
from rag_app.jobs import JobConflict, JobQueue, work
from rag_app.job_worker import ServiceJobWorker
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes


def wait_for(check, seconds=8):
    until = time.monotonic()+seconds
    while time.monotonic() < until:
        result = check()
        if result:
            return result
        threading.Event().wait(0.01)
    raise AssertionError('Timed out waiting for bounded synthetic worker')


class ServiceJobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='rag-service-jobs-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def upload(self, client):
        response = client.post('/documents', files={'file': ('synthetic.pdf', pdf_bytes(['ZX768 synthetic recovery']), 'application/pdf')})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(response.json()['queryable'])
        return response.json()['document_id']

    def enqueue(self, client, document, request=None):
        response = client.post('/documents/'+document+'/index-jobs', json={'request_id': request or str(uuid4())})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def finished(self, client, ident):
        def ready():
            response = client.get('/jobs/'+ident)
            self.assertEqual(response.status_code, 200, response.text)
            value = response.json()
            return value if value['state'] in ('succeeded', 'failed', 'interrupted', 'cancelled') else None
        return wait_for(ready)

    def test_default_does_not_initialize_queue_or_change_upload_contract(self):
        with TestClient(create_app(self.root)) as client:
            self.assertFalse(client.get('/health').json()['jobs']['enabled'])
            document = self.upload(client)
            response = client.post('/documents/'+document+'/index-jobs', json={'request_id': str(uuid4())})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['error']['code'], 'JOBS_DISABLED')
            self.assertFalse((self.root/'jobs.sqlite3').exists())

    def test_single_document_http_index_preserves_technical_search_after_reopen(self):
        for background in (False, True):
            with self.subTest(background=background):
                root = self.root / str(background)
                store = Store(root)
                store.initialize()
                old = store.ingest(pdf_bytes(['The command accepts --x.']), 'old.pdf')['document_id']
                rebuild(store, lexical='tf_technical')
                with TestClient(create_app(root, background_jobs=background)) as client:
                    added = self.upload(client)
                    if background:
                        job = self.enqueue(client, added)
                        self.assertEqual(self.finished(client, job['job_id'])['state'], 'succeeded')
                    else:
                        self.assertEqual(client.post(f'/documents/{added}/index', json={}).status_code, 200)
                    self.assertEqual(client.get('/retrieval/status').json()['lexical'], 'tf_technical')
                    answer = client.post('/search', json={'question': '--x', 'document_ids': [old]}).json()
                    self.assertEqual([c['document_id'] for c in answer['citations']], [old])

    def test_upload_to_job_to_search_and_idempotency_after_completion(self):
        app = create_app(self.root, background_jobs=True)
        request = str(uuid4())
        with TestClient(app) as client:
            document = self.upload(client)
            job = self.enqueue(client, document, request)
            final = self.finished(client, job['job_id'])
            self.assertEqual((final['state'], final['attempts'], final['origin']), ('succeeded', 1, 'http'))
            repeated = self.enqueue(client, document, request)
            self.assertEqual(repeated, final)
            self.assertEqual(len(client.get('/jobs').json()['items']), 1)
            evidence = client.post('/search', json={'question': 'ZX768', 'document_ids': [document]}).json()
            self.assertTrue(evidence['citations'])
            deleted = client.request('DELETE', '/documents/'+document, json={})
            self.assertEqual(deleted.status_code, 200)
            self.assertEqual(self.enqueue(client, document, request)['job_id'], job['job_id'])
            new = client.post('/documents/'+document+'/index-jobs', json={'request_id': str(uuid4())})
            self.assertEqual(new.status_code, 410)
            self.assertEqual(client.get('/jobs/'+job['job_id']).status_code, 200)

    def test_concurrent_duplicate_enqueue_has_one_durable_intent(self):
        app = create_app(self.root, background_jobs=True)
        with TestClient(app) as client:
            document = self.upload(client)
            request = str(uuid4())
            # Keep requests idle of indexing until all duplicates have arrived.
            with app.state.store.gate.operation():
                with ThreadPoolExecutor(max_workers=4) as executor:
                    results = list(executor.map(lambda _: self.enqueue(client, document, request), range(4)))
                self.assertEqual(len({result['job_id'] for result in results}), 1)
            done = self.finished(client, results[0]['job_id'])
            self.assertEqual(done['attempts'], 1)
            self.assertEqual(len(app.state.job_worker.queue.list()), 1)

    def test_request_id_conflict_and_invalid_fields_are_explicit(self):
        app = create_app(self.root, background_jobs=True)
        with TestClient(app) as client:
            first, second = self.upload(client), self.upload(client)
            request = str(uuid4())
            with app.state.store.gate.operation():
                self.enqueue(client, first, request)
                conflict = client.post('/documents/'+second+'/index-jobs', json={'request_id': request})
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json()['error']['code'], 'JOB_CONFLICT')
                for body in ({}, {'request_id': 'bad'}, {'request_id': request, 'lexical': 'other'}):
                    self.assertEqual(client.post('/documents/'+first+'/index-jobs', json=body).status_code, 422)
            self.assertEqual(client.get('/jobs?limit=101').status_code, 422)
            self.assertEqual(client.get('/jobs?unknown=1').status_code, 422)

    def test_gate_busy_defers_without_consuming_attempt_or_reinitializing_uploads(self):
        app = create_app(self.root, background_jobs=True)
        deferred = threading.Event()
        with TestClient(app) as client:
            document = self.upload(client)
            queue = app.state.job_worker.queue
            original = queue._defer_busy
            def observe(*args):
                value = original(*args)
                deferred.set()
                return value
            received = str(uuid4())
            original_file = self.root/'originals'/(received+'.pdf')
            with app.state.store.gate.operation(), patch.object(queue, '_defer_busy', side_effect=observe):
                with app.state.store.connection() as connection:
                    connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)",
                                       (received, 'in-progress.pdf', 8, now(), now()))
                original_file.write_bytes(b'sentinel')
                job = self.enqueue(client, document)
                self.assertTrue(deferred.wait(5))
                self.assertEqual(queue.get(job['job_id'])['attempts'], 0)
            self.assertEqual(self.finished(client, job['job_id'])['state'], 'succeeded')
            self.assertEqual(original_file.read_bytes(), b'sentinel')
            with app.state.store.connection() as connection:
                self.assertEqual(connection.execute('SELECT status FROM documents WHERE document_id=?', (received,)).fetchone()[0], 'received')

    def test_service_ignores_offline_jobs_and_excludes_other_workers(self):
        queue = JobQueue(self.root)
        queue.initialize()
        offline = queue.enqueue()
        app = create_app(self.root, background_jobs=True)
        with TestClient(app) as client:
            document = self.upload(client)
            job = self.enqueue(client, document)
            self.assertEqual(self.finished(client, job['job_id'])['state'], 'succeeded')
            self.assertEqual(queue.get(offline['job_id'])['state'], 'queued')
            self.assertEqual(client.get('/jobs/'+offline['job_id']).status_code, 404)
            self.assertEqual(len(client.get('/jobs').json()['items']), 1)
            with self.assertRaises(ServiceError) as error:
                work(queue)
            self.assertEqual(error.exception.code, 'LOCAL_SERVICE_RUNNING')
        self.assertEqual(work(queue)['jobs'][0]['job_id'], offline['job_id'])

    def test_cancel_and_delete_pending_jobs_preserve_originals_and_tombstones(self):
        release = threading.Event()
        original_run = ServiceJobWorker._run
        def paused(worker):
            release.wait(8)
            original_run(worker)
        with patch.object(ServiceJobWorker, '_run', paused):
            with TestClient(create_app(self.root, background_jobs=True)) as client:
                try:
                    kept, deleted = self.upload(client), self.upload(client)
                    cancelled = self.enqueue(client, kept)
                    revoked = self.enqueue(client, deleted)
                    result = client.post('/jobs/'+cancelled['job_id']+'/cancel', json={})
                    self.assertEqual(result.json()['state'], 'cancelled')
                    self.assertTrue((self.root/'originals'/(kept+'.pdf')).exists())
                    self.assertEqual(client.request('DELETE', '/documents/'+deleted, json={}).status_code, 200)
                finally:
                    release.set()
                final = self.finished(client, revoked['job_id'])
                self.assertEqual((final['state'], final['error_code']), ('failed', 'DOCUMENT_DELETED'))
                self.assertEqual(client.get('/jobs/'+cancelled['job_id']).json()['attempts'], 0)
                self.assertFalse((self.root/'originals'/(deleted+'.pdf')).exists())

    def test_lock_is_held_until_real_worker_exits_during_shutdown(self):
        entered, release = threading.Event(), threading.Event()
        import rag_app.jobs as jobs
        original_execute = jobs._execute
        def blocked(*args):
            entered.set()
            if not release.wait(8):
                raise RuntimeError('synthetic bounded wait expired')
            return original_execute(*args)
        app = create_app(self.root, background_jobs=True)
        client = TestClient(app)
        with patch('rag_app.jobs._execute', side_effect=blocked):
            client.__enter__()
            document = self.upload(client)
            job = self.enqueue(client, document)
            self.assertTrue(entered.wait(5))
            self.assertEqual(client.get('/jobs/'+job['job_id']).json()['state'], 'running')
            self.assertEqual(client.post('/jobs/'+job['job_id']+'/cancel', json={}).status_code, 409)
            with ThreadPoolExecutor(max_workers=1) as executor:
                closing = executor.submit(client.__exit__, None, None, None)
                try:
                    with (self.root/'.local-service.lock').open('a') as lock:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertFalse(closing.done())
                finally:
                    release.set()
                closing.result(timeout=8)
        self.assertFalse(app.state.job_worker._thread.is_alive())
        with (self.root/'.local-service.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(app.state.job_worker.queue.get(job['job_id'])['state'], 'succeeded')

    def test_rejected_conversation_store_prevents_worker_start_and_releases_lock(self):
        app = create_app(self.root, background_jobs=True)
        (self.root/'conversations.sqlite3').symlink_to(self.root/'absent')
        with self.assertRaisesRegex(RuntimeError, 'symlink'):
            with TestClient(app):
                self.fail('Service accepted requests without checking saved history')
        self.assertIsNone(app.state.job_worker._thread)
        with ServiceJobWorker(app.state.store):
            pass

    def test_startup_recovery_is_owned_and_never_automatically_retries(self):
        queue = JobQueue(self.root)
        queue.initialize()
        job = queue.enqueue([str(uuid4())], request_id=str(uuid4()))
        queue._claim(origin='http')
        with TestClient(create_app(self.root, background_jobs=True)) as client:
            result = client.get('/jobs/'+job['job_id']).json()
            self.assertEqual((result['state'], result['attempts']), ('interrupted', 1))
            self.assertEqual(result['error_code'], 'WORKER_INTERRUPTED')
            retried = client.post('/jobs/'+job['job_id']+'/retry', json={})
            self.assertEqual(retried.status_code, 200)
            self.assertEqual(self.finished(client, job['job_id'])['attempts'], 2)

    def test_legacy_queue_adds_origin_without_changing_existing_task(self):
        queue = JobQueue(self.root)
        queue.initialize()
        job = queue.enqueue()
        with sqlite3.connect(queue.db) as connection:
            connection.execute('ALTER TABLE jobs DROP COLUMN origin')
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(lambda _: JobQueue(self.root).initialize(), range(4)))
        self.assertEqual(queue.get(job['job_id']), job)

    def test_failed_worker_still_returns_existing_enqueue_receipt(self):
        app = create_app(self.root, background_jobs=True)
        request = str(uuid4())
        with TestClient(app) as client:
            document = self.upload(client)
            job = self.enqueue(client, document, request)
            self.finished(client, job['job_id'])
            with patch.object(app.state.job_worker, 'status', return_value={'state': 'failed', 'error_code': 'OperationalError'}):
                self.assertEqual(self.enqueue(client, document, request)['state'], 'succeeded')
                response = client.post('/documents/'+document+'/index-jobs', json={'request_id': str(uuid4())})
                self.assertEqual(response.status_code, 503)

    def test_job_list_pagination_can_show_newest_without_hiding_tracked_receipts(self):
        app = create_app(self.root, background_jobs=True)
        with TestClient(app) as client:
            document = self.upload(client)
            with app.state.store.gate.operation():
                jobs = [self.enqueue(client, document) for _ in range(3)]
                first = client.get('/jobs?limit=1&newest_first=true').json()['items']
                second = client.get('/jobs?limit=1&offset=1&newest_first=true').json()['items']
                self.assertEqual(first[0]['job_id'], jobs[2]['job_id'])
                self.assertEqual(second[0]['job_id'], jobs[1]['job_id'])
                self.assertEqual(client.get('/jobs/'+jobs[0]['job_id']).status_code, 200)

    def test_startup_cancellation_does_not_abandon_initializer_or_process_lock(self):
        app = create_app(self.root, background_jobs=True)
        original_initialize = app.state.store.initialize
        initialized = threading.Event()
        lock_checks = []
        def initialize_and_cancel():
            task = asyncio.current_task()
            # Cancellation is requested during initialization itself; the
            # initializer must finish while ownership is still exclusive.
            asyncio.get_running_loop().call_soon(task.cancel)
            with (self.root/'.local-service.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_checks.append('held')
                else:
                    lock_checks.append('lost')
            original_initialize()
            initialized.set()
        async def start():
            async with app.router.lifespan_context(app):
                await asyncio.sleep(0)
        with patch.object(app.state.store, 'initialize', side_effect=initialize_and_cancel):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(start())
        self.assertTrue(initialized.is_set())
        self.assertEqual(lock_checks, ['held'])
        self.assertIsNone(app.state.job_worker._thread)
        with (self.root/'.local-service.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_committed_index_with_failed_job_receipt_stops_worker_and_requires_recovery(self):
        app = create_app(self.root, background_jobs=True)
        request = str(uuid4())
        with TestClient(app) as client:
            document = self.upload(client)
            queue = app.state.job_worker.queue
            with patch.object(queue, '_finish', side_effect=sqlite3.OperationalError('synthetic receipt write failed')):
                job = self.enqueue(client, document, request)
                wait_for(lambda: app.state.job_worker.status()['state'] == 'failed')
            current = client.get('/documents/'+document).json()
            self.assertTrue(current['queryable'])
            unconfirmed = client.get('/jobs/'+job['job_id']).json()
            self.assertEqual(unconfirmed['state'], 'running')
            self.assertIsNone(unconfirmed['result'])
            self.assertEqual(self.enqueue(client, document, request)['state'], 'running')
            self.assertEqual(app.state.job_worker.status()['error_code'], 'OperationalError')
        restarted = create_app(self.root, background_jobs=True)
        with TestClient(restarted) as client:
            recovered = client.get('/jobs/'+job['job_id']).json()
            self.assertEqual((recovered['state'], recovered['attempts']), ('interrupted', 1))
            self.assertTrue(client.get('/documents/'+document).json()['queryable'])
            self.assertEqual(client.post('/jobs/'+job['job_id']+'/retry', json={}).status_code, 200)
            finished = self.finished(client, job['job_id'])
            self.assertEqual((finished['state'], finished['attempts']), ('succeeded', 2))

    def test_failure_preserves_prior_index_and_retry_is_manual(self):
        app = create_app(self.root, background_jobs=True)
        with TestClient(app) as client:
            document = self.upload(client)
            first = self.enqueue(client, document)
            self.assertEqual(self.finished(client, first['job_id'])['state'], 'succeeded')
            before = client.get('/retrieval/status').json()['index_id']
            with app.state.store.connection() as connection:
                connection.execute("CREATE TRIGGER reject_background BEFORE INSERT ON chunks BEGIN SELECT RAISE(FAIL, 'synthetic'); END")
            job = self.enqueue(client, document)
            failed = self.finished(client, job['job_id'])
            self.assertEqual((failed['state'], failed['error_code'], failed['attempts']), ('failed', 'INDEX_BUILD_FAILED', 1))
            self.assertEqual(client.get('/retrieval/status').json()['index_id'], before)
            self.assertTrue(client.get('/documents/'+document).json()['queryable'])
            with app.state.store.connection() as connection:
                connection.execute('DROP TRIGGER reject_background')
            self.assertEqual(client.get('/jobs/'+job['job_id']).json()['state'], 'failed')
            self.assertEqual(client.post('/jobs/'+job['job_id']+'/retry', json={}).status_code, 200)
            self.assertEqual(self.finished(client, job['job_id'])['attempts'], 2)


if __name__ == '__main__':
    unittest.main()
