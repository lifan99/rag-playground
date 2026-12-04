"""Durable-upload HTTP contracts with synthetic PDFs and real local lock leases."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from starlette.requests import Request

from rag_app.api import EmptyBody, create_app
from rag_app.db import connect
from rag_app.documents import records
from rag_app.errors import ServiceError
from rag_app.lifecycle import DocumentBusy
from rag_app.retrieval import index as retrieval_index
from tests.fixtures import pdf_bytes


def wait_for(check, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        threading.Event().wait(0.01)
    raise AssertionError('Bounded synthetic import wait expired')


async def wait_async(check, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        await asyncio.sleep(0.005)
    raise AssertionError('Bounded synthetic async import wait expired')


class DurableImportAPITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='rag-import-api-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.content = pdf_bytes(['ZX768 synthetic durable import and recovery.'])

    def app(self, **kwargs):
        return create_app(self.root, generation_enabled=False, **kwargs)

    def enabled_app(self, **kwargs):
        return self.app(background_jobs=True, durable_imports=True, **kwargs)

    def upload(self, client, request_id, *, content=None, filename='synthetic.pdf', **fields):
        return client.post('/document-imports',
                           files={'file': (filename, self.content if content is None else content, 'application/pdf')},
                           data={'request_id': request_id, **fields})

    def receipt(self, client, request_id):
        response = client.get('/upload-requests/' + request_id)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def finished(self, client, request_id):
        def completed():
            receipt = self.receipt(client, request_id)
            job = receipt.get('job')
            return receipt if job and job['state'] in ('succeeded', 'failed', 'interrupted', 'cancelled') else None
        return wait_for(completed)

    def count_documents(self, app):
        with app.state.store.connection() as connection:
            return connection.execute('SELECT count(*) FROM documents').fetchone()[0]

    def assert_no_optional_table(self, app):
        with app.state.store.connection() as connection:
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='upload_intents'").fetchone())

    def lock_held(self):
        with (self.root / '.local-service.lock').open('a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def endpoint(self, app, path, method='POST'):
        return next(route.endpoint for route in app.routes
                    if getattr(route, 'path', None) == path and method in route.methods)

    def multipart_request(self, path, fields=None):
        encoded = httpx.Request('POST', 'http://testserver' + path,
                                files={'file': ('synthetic.pdf', self.content)}, data=fields)
        body = encoded.read()
        async def receive():
            return {'type': 'http.request', 'body': body, 'more_body': False}
        return Request({'type': 'http', 'method': 'POST', 'path': path,
                        'headers': [(name.lower(), value) for name, value in encoded.headers.raw]}, receive)

    def pause_actual_call(self, original, entered, release):
        def call(*arguments, **keywords):
            entered.set()
            if not release.wait(8):
                raise AssertionError('Bounded synthetic actual-writer wait expired')
            return original(*arguments, **keywords)
        return call

    async def cancel_owned_write(self, app, invoke, entered, release, *, prepare=None, gate_held=False,
                                 shutdown_waits=False, cancel_shutdown=False, expect_process_lock=True):
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        closed, pending, shutdown = False, None, None
        try:
            if prepare is not None:
                prepared = prepare()
                if asyncio.iscoroutine(prepared):
                    await prepared
            pending = asyncio.create_task(invoke())
            await wait_async(entered.is_set)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            if shutdown_waits:
                shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
                # Shutdown sets closing before its first wait; the new delete
                # must be rejected without touching an existing source.
                await asyncio.sleep(0)
                with self.assertRaises(ServiceError) as denied:
                    await invoke()
                self.assertEqual(denied.exception.code, 'SERVICE_STOPPING')
                self.assertFalse(shutdown.done())
                self.assertIsNotNone(app.state.conversations.saver)
                if expect_process_lock:
                    self.assertTrue(self.lock_held())
                if gate_held:
                    with self.assertRaises(DocumentBusy):
                        with app.state.store.gate.exclusive():
                            pass
                if cancel_shutdown:
                    shutdown.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(shutdown.done())
                    self.assertIsNotNone(app.state.conversations.saver)
                release.set()
                try:
                    await asyncio.wait_for(asyncio.shield(shutdown), 8)
                except asyncio.CancelledError:
                    if not cancel_shutdown:
                        raise
                self.assertEqual(shutdown.cancelled(), cancel_shutdown)
            else:
                await lifespan.__aexit__(None, None, None)
                self.assertIsNone(app.state.job_worker._lock_file)
                self.assertTrue(self.lock_held())
                if gate_held:
                    with self.assertRaises(DocumentBusy):
                        with app.state.store.gate.exclusive():
                            pass
                release.set()
            closed = True
            await wait_async(lambda: not self.lock_held())
        finally:
            release.set()
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            elif pending is not None and not pending.cancelled():
                pending.exception()
            if not closed:
                if shutdown is not None:
                    with suppress(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(shutdown), 8)
                else:
                    await lifespan.__aexit__(None, None, None)
            await wait_async(lambda: not self.lock_held())

    def test_default_compatibility_and_disabled_reads_do_not_create_optional_storage(self):
        with self.assertRaises(ValueError):
            self.app(durable_imports=True)
        self.assertEqual(list(self.root.iterdir()), [])
        app = self.app()
        ident = str(uuid4())
        with TestClient(app) as client:
            health = client.get('/health').json()['jobs']
            self.assertFalse(health['enabled'])
            self.assertFalse(health['durable_imports'])
            self.assertFalse(health['upload_receipts_available'])
            legacy = client.post('/documents', files={'file': ('legacy.pdf', self.content, 'application/pdf')})
            self.assertEqual(legacy.status_code, 201, legacy.text)
            self.assertEqual(legacy.json()['status'], 'parsed')
            self.assertFalse(legacy.json()['queryable'])
            self.assertEqual(client.get('/upload-requests').json(), {'items': [], 'total': 0, 'limit': 20, 'offset': 0})
            self.assertEqual(client.get('/upload-requests/' + ident).status_code, 404)
            disabled = self.upload(client, ident)
            self.assertEqual((disabled.status_code, disabled.json()['error']['code']), (503, 'JOBS_DISABLED'))
            dispatch = client.post('/upload-requests/' + ident + '/dispatch', json={'confirm_uncertain': True})
            self.assertEqual((dispatch.status_code, dispatch.json()['error']['code']), (503, 'JOBS_DISABLED'))
            self.assertEqual(self.count_documents(app), 1)
            self.assert_no_optional_table(app)
            self.assertFalse((self.root / 'jobs.sqlite3').exists())

    def test_background_jobs_alone_does_not_enable_or_backfill_imports(self):
        app = self.app(background_jobs=True)
        with TestClient(app) as client:
            document = client.post('/documents', files={'file': ('legacy.pdf', self.content, 'application/pdf')})
            self.assertEqual(document.status_code, 201)
            self.assertEqual(self.upload(client, str(uuid4())).status_code, 503)
            self.assert_no_optional_table(app)
            self.assertEqual(client.get('/upload-requests').json()['total'], 0)
        enabled = self.enabled_app()
        with TestClient(enabled) as client:
            self.assertTrue(client.get('/health').json()['jobs']['upload_receipts_available'])
            self.assertEqual(client.get('/upload-requests').json()['items'], [])
            self.assertFalse(client.get('/documents/' + document.json()['document_id']).json()['queryable'])

    def test_durable_first_index_and_replay_preserve_active_vectors(self):
        from tests.test_retrieval_api import FakeEncoder, assert_vector_page
        encoder = FakeEncoder()
        app = self.enabled_app(embedding_encoder=encoder)
        with TestClient(app) as client:
            initial = self.upload(client, str(uuid4())).json()
            first = self.finished(client, initial['request_id'])['document_id']
            generation = client.post('/retrieval/index', json={}).json()['index_id']
            request = str(uuid4())
            raw = pdf_bytes(['beta synthetic queue upload'])
            accepted = self.upload(client, request, content=raw)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            receipt = self.finished(client, request)
            job = receipt['job']
            self.assertEqual((job['state'], job['error_code']), ('failed', 'VECTOR_INDEX_PRESERVED'))
            self.assertEqual(self.upload(client, request, content=raw).json(), receipt)
            second = receipt['document_id']
            replay = client.post(f'/documents/{second}/index-jobs', json={'request_id': job['job_id']})
            self.assertEqual(replay.json()['job_id'], job['job_id'])
            doc = client.get(f'/documents/{second}').json()
            self.assertEqual((doc['status'], doc['index_status'], doc['queryable']), ('parsed', 'not_indexed', False))
            self.assertEqual(client.get(f'/documents/{second}/file').content, raw)
            assert_vector_page(self, client, encoder, first, generation)

    def test_combined_upload_receipt_and_source_metadata_are_separate(self):
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client:
            response = self.upload(client, ident, source_url='https://example.org/private-marker', document_version='private-version')
            self.assertEqual(response.status_code, 202, response.text)
            first = response.json()
            self.assertEqual(first['request_id'], ident.replace('-', ''))
            self.assertNotEqual(first['job_id'], first['request_id'])
            self.assertEqual(first['upload_state'], 'parsed')
            for value in ('synthetic.pdf', 'private-marker', 'private-version', 'ZX768', 'request_fingerprint', 'source_revision_id'):
                self.assertNotIn(value, response.text)
            completed = self.finished(client, ident)
            self.assertEqual((completed['dispatch_state'], completed['job']['state'], completed['job']['attempts']),
                             ('accepted', 'succeeded', 1))
            document = client.get('/documents/' + first['document_id']).json()
            self.assertTrue(document['queryable'])
            self.assertEqual(document['provenance']['document_version'], 'private-version')
            repeated = self.upload(client, ident, source_url='https://example.org/private-marker', document_version='private-version')
            self.assertEqual(repeated.status_code, 202)
            self.assertEqual(repeated.json(), completed)
            self.assertEqual(self.count_documents(app), 1)
            self.assertEqual(len(client.get('/jobs').json()['items']), 1)

    def test_same_key_concurrent_upload_parses_once_and_progress_is_readable(self):
        entered, release = threading.Event(), threading.Event()
        original = records.parse_pdf
        calls = []
        def blocked(path):
            calls.append(path)
            entered.set()
            if not release.wait(8):
                raise AssertionError('Bounded synthetic parser wait expired')
            return original(path)
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client, patch.object(records, 'parse_pdf', side_effect=blocked):
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(self.upload, client, ident)
                try:
                    self.assertTrue(entered.wait(5))
                    receiving = self.receipt(client, ident)
                    self.assertEqual(receiving['upload_state'], 'receiving')
                    duplicate = self.upload(client, ident)
                    self.assertEqual(duplicate.status_code, 202, duplicate.text)
                    self.assertEqual(duplicate.json()['document_id'], receiving['document_id'])
                    self.assertEqual(duplicate.json()['upload_state'], 'receiving')
                    self.assertEqual(client.get('/upload-requests').json()['total'], 1)
                    self.assertEqual(self.count_documents(app), 1)
                finally:
                    release.set()
                self.assertEqual(pending.result(timeout=8).status_code, 202)
            self.assertEqual(self.finished(client, ident)['job']['attempts'], 1)
            self.assertEqual(len(calls), 1)

    def test_normalization_replays_same_fingerprint_and_changed_inputs_conflict(self):
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client:
            first = self.upload(client, ident, filename='../synthetic.pdf', source_url=' https://example.org/source ', document_version=' v1 ')
            self.assertEqual(first.status_code, 202, first.text)
            self.finished(client, ident)
            normal = self.upload(client, ident.replace('-', '').upper(), source_url='https://example.org/source', document_version='v1')
            self.assertEqual(normal.status_code, 202, normal.text)
            for changes in ({'content': self.content + b'\n'}, {'filename': 'other.pdf'}, {'source_url': 'https://example.org/other'}, {'document_version': 'v2'}):
                options = {'source_url': 'https://example.org/source', 'document_version': 'v1', **changes}
                with self.subTest(changes=tuple(changes)):
                    conflict = self.upload(client, ident, **options)
                    self.assertEqual((conflict.status_code, conflict.json()['error']['code']), (409, 'UPLOAD_REQUEST_CONFLICT'))
            self.assertEqual(self.count_documents(app), 1)

    def test_multipart_field_and_provenance_rules_match_legacy_upload(self):
        app = self.enabled_app()
        with TestClient(app) as client:
            cases = [
                ([('file', ('valid.pdf', self.content)), ('request_id', (None, 'bad'))], 422),
                ([('file', ('valid.pdf', self.content))], 422),
                ([('file', ('valid.pdf', self.content)), ('request_id', (None, str(uuid4()))), ('request_id', (None, str(uuid4())))], 422),
                ([('file', ('valid.pdf', self.content)), ('request_id', (None, str(uuid4()))), ('unknown', (None, 'x'))], 422),
                ([('file', ('valid.exe', self.content)), ('request_id', (None, str(uuid4())))], 415),
                ([('file', ('valid.pdf', self.content)), ('file', ('again.pdf', self.content)), ('request_id', (None, str(uuid4())))], 422),
                ([('file', ('valid.pdf', self.content)), ('request_id', (None, str(uuid4()))), ('source_url', (None, 'https://name:secret@example.org'))], 422),
                ([('file', ('valid.pdf', self.content)), ('request_id', (None, str(uuid4()))), ('document_version', (None, 'x' * 101))], 422),
                ([('file', ('valid.pdf', self.content)), ('request_id', (None, str(uuid4()))), ('source_url', (None, 'https://example.org')), ('source_url', (None, 'https://example.org'))], 422),
            ]
            for fields, status in cases:
                with self.subTest(status=status, fields=[field[0] for field in fields]):
                    response = client.post('/document-imports', files=fields)
                    self.assertEqual(response.status_code, status, response.text)
            self.assertEqual(self.count_documents(app), 0)
            self.assertEqual(client.get('/upload-requests').json()['total'], 0)
            legacy = client.post('/documents', files={'file': ('legacy.pdf', self.content)}, data={'request_id': str(uuid4())})
            self.assertEqual(legacy.status_code, 422)

    def test_upload_size_media_type_origin_and_body_limits_remain_enforced(self):
        app = self.enabled_app(max_file_bytes=len(self.content))
        with TestClient(app) as client:
            self.assertEqual(self.upload(client, str(uuid4())).status_code, 202)
            self.assertEqual(self.upload(client, str(uuid4()), content=self.content + b'x').status_code, 413)
            self.assertEqual(client.post('/document-imports', json={'request_id': str(uuid4())}).status_code, 415)
            origin = client.post('/document-imports', headers={'Origin': 'https://example.org'}, files={'file': ('x.pdf', self.content)}, data={'request_id': str(uuid4())})
            self.assertEqual((origin.status_code, origin.json()['error']['code']), (403, 'ORIGIN_NOT_ALLOWED'))
            host = client.get('/upload-requests', headers={'Host': 'example.org'})
            self.assertEqual((host.status_code, host.json()['error']['code']), (403, 'LOCAL_ONLY'))
            excess = client.post('/document-imports', headers={'Content-Type': 'multipart/form-data; boundary=test', 'Content-Length': str(len(self.content) + 65537)}, content=b'')
            self.assertEqual(excess.status_code, 413)
            self.assertEqual(self.count_documents(app), 1)

    def test_progress_routes_bypass_document_gate_and_have_bounded_pagination(self):
        app = self.enabled_app()
        with TestClient(app) as client:
            ids = [str(uuid4()) for _ in range(3)]
            for ident in ids:
                self.assertEqual(self.upload(client, ident).status_code, 202)
                self.finished(client, ident)
            with app.state.store.gate.exclusive():
                self.assertEqual(client.get('/upload-requests/' + ids[0]).status_code, 200)
                page = client.get('/upload-requests?limit=1&offset=1&newest_first=true')
                self.assertEqual(page.status_code, 200, page.text)
                self.assertEqual(page.json()['total'], 3)
                self.assertEqual(page.json()['items'][0]['request_id'], ids[1].replace('-', ''))
                self.assertEqual(client.get('/documents').status_code, 409)
            for query in ('limit=0', 'limit=101', 'offset=-1', 'unknown=true', 'newest_first=bad'):
                self.assertEqual(client.get('/upload-requests?' + query).status_code, 422)
            self.assertEqual(client.get('/upload-requests/bad').status_code, 422)
            self.assertEqual(client.post('/upload-requests/bad/dispatch', json={'confirm_uncertain': True}).status_code, 422)

    def test_disabled_existing_replay_reads_missing_job_history_without_creating_it(self):
        ident = str(uuid4())
        with TestClient(self.enabled_app()) as client:
            self.assertEqual(self.upload(client, ident).status_code, 202)
            original = self.finished(client, ident)
        (self.root / 'jobs.sqlite3').unlink()
        app = self.app()
        with TestClient(app) as client:
            baseline = sha256(app.state.store.db.read_bytes()).hexdigest()
            health = client.get('/health').json()['jobs']
            self.assertFalse(health['durable_imports'])
            self.assertTrue(health['upload_receipts_available'])
            read = self.receipt(client, ident)
            self.assertEqual((read['request_id'], read['document_id'], read['job_id']),
                             (original['request_id'], original['document_id'], original['job_id']))
            self.assertIsNone(read['job'])
            self.assertEqual(read['job_lookup'], 'missing')
            replay = self.upload(client, ident)
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json(), read)
            self.assertEqual(client.get('/upload-requests').json()['total'], 1)
            self.assertEqual(client.post('/upload-requests/' + ident + '/dispatch', json={'confirm_uncertain': True}).status_code, 503)
            self.assertEqual(self.upload(client, str(uuid4())).status_code, 503)
            self.assertEqual(sha256(app.state.store.db.read_bytes()).hexdigest(), baseline)
            self.assertFalse((self.root / 'jobs.sqlite3').exists())
            self.assertEqual(self.count_documents(app), 1)

    def test_failed_worker_rejects_new_import_before_document_allocation_but_allows_replay(self):
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client:
            self.assertEqual(self.upload(client, ident).status_code, 202)
            self.finished(client, ident)
            with patch.object(app.state.job_worker, 'status', return_value={'state': 'failed', 'active_job_id': None, 'error_code': 'OperationalError'}):
                failed = self.upload(client, str(uuid4()))
                self.assertEqual((failed.status_code, failed.json()['error']['code']), (503, 'JOB_WORKER_UNAVAILABLE'))
                self.assertEqual(self.upload(client, ident).status_code, 202)
                self.assertEqual(client.get('/upload-requests/' + ident).status_code, 200)
            self.assertEqual(self.count_documents(app), 1)

    def test_published_but_missing_job_history_cannot_be_dispatched_as_new_work(self):
        ident = str(uuid4())
        with TestClient(self.enabled_app()) as client:
            self.assertEqual(self.upload(client, ident).status_code, 202)
            original = self.finished(client, ident)
        (self.root / 'jobs.sqlite3').unlink()
        with TestClient(self.enabled_app()) as client:
            missing = self.receipt(client, ident)
            self.assertEqual(missing['dispatch_state'], 'blocked')
            self.assertIsNone(missing['job'])
            self.assertEqual(self.upload(client, ident).status_code, 202)
            rejected = client.post('/upload-requests/' + ident + '/dispatch', json={'confirm_uncertain': True})
            self.assertEqual((rejected.status_code, rejected.json()['error']['code']), (409, 'JOB_RECEIPT_MISSING'))
            self.assertEqual(client.get('/jobs').json()['items'], [])
            self.assertTrue(client.get('/documents/' + original['document_id']).json()['queryable'])

    def test_new_import_during_exclusive_document_operation_is_rejected_without_reservation(self):
        app = self.enabled_app()
        with TestClient(app) as client:
            with app.state.store.gate.exclusive():
                response = self.upload(client, str(uuid4()))
                self.assertEqual((response.status_code, response.json()['error']['code']), (409, 'DOCUMENT_BUSY'))
            self.assertEqual(client.get('/upload-requests').json()['items'], [])
            self.assertEqual(self.count_documents(app), 0)

    def test_deleted_receipt_is_scrubbed_and_same_key_cannot_resurrect_source(self):
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client:
            self.assertEqual(self.upload(client, ident).status_code, 202)
            receipt = self.finished(client, ident)
            deletion = client.request('DELETE', '/documents/' + receipt['document_id'], json={})
            self.assertEqual(deletion.status_code, 200, deletion.text)
            deleted = self.receipt(client, ident)
            self.assertEqual((deleted['state'], deleted['upload_state'], deleted['dispatch_state']), ('deleted', 'deleted', 'deleted'))
            self.assertIsNone(deleted['job'])
            for content in (self.content, b'other bytes'):
                replay = self.upload(client, ident, content=content)
                self.assertEqual((replay.status_code, replay.json()['error']['code']), (410, 'DOCUMENT_DELETED'))
            dispatch = client.post('/upload-requests/' + ident + '/dispatch', json={'confirm_uncertain': True})
            self.assertEqual(dispatch.status_code, 410)
            with app.state.store.connection() as connection:
                row = connection.execute('SELECT request_fingerprint,source_revision_id FROM upload_intents WHERE request_id=?', (ident.replace('-', ''),)).fetchone()
                self.assertEqual(tuple(row), (None, None))
            self.assertFalse((self.root / 'originals' / (receipt['document_id'] + '.pdf')).exists())
            self.assertEqual(self.count_documents(app), 0)

    def test_dispatch_requires_literal_confirmation_even_for_existing_receipts(self):
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client:
            self.assertEqual(self.upload(client, ident).status_code, 202)
            original = self.finished(client, ident)
            for body in ({}, {'confirm_uncertain': False}, {'confirm_uncertain': 'true'}, {'confirm_uncertain': 1}, {'confirm_uncertain': None}, {'confirm_uncertain': True, 'extra': 1}):
                with self.subTest(body=body):
                    self.assertEqual(client.post('/upload-requests/' + ident + '/dispatch', json=body).status_code, 422)
            accepted = client.post('/upload-requests/' + ident + '/dispatch', json={'confirm_uncertain': True})
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()['job'], original['job'])

    def test_failed_parse_receipt_replay_does_not_reparse_or_enqueue(self):
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client, patch.object(records, 'parse_pdf', wraps=records.parse_pdf) as parser:
            failed = self.upload(client, ident, content=b'not a PDF')
            self.assertEqual((failed.status_code, failed.json()['error']['code']), (422, 'PARSE_FAILED'))
            stored = self.receipt(client, ident)
            self.assertEqual((stored['state'], stored['upload_state'], stored['dispatch_state']),
                             ('parse_failed', 'failed', 'not_ready'))
            self.assertIsNone(stored['job'])
            replay = self.upload(client, ident, content=b'not a PDF')
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json(), stored)
            self.assertEqual(parser.call_count, 1)
            self.assertEqual(client.get('/jobs').json()['items'], [])
            self.assertEqual(self.count_documents(app), 1)

    def test_failed_index_is_not_retried_by_upload_or_dispatch_replay(self):
        app = self.enabled_app()
        ident = str(uuid4())
        with TestClient(app) as client:
            with app.state.store.connection() as connection:
                connection.execute("CREATE TRIGGER reject_import_index BEFORE INSERT ON chunks BEGIN SELECT RAISE(FAIL, 'synthetic'); END")
            self.assertEqual(self.upload(client, ident).status_code, 202)
            failed = self.finished(client, ident)
            self.assertEqual((failed['job']['state'], failed['job']['attempts']), ('failed', 1))
            with app.state.store.connection() as connection:
                connection.execute('DROP TRIGGER reject_import_index')
            self.assertEqual(self.upload(client, ident).json()['job'], failed['job'])
            dispatched = client.post('/upload-requests/' + ident + '/dispatch', json={'confirm_uncertain': True})
            self.assertEqual(dispatched.status_code, 200, dispatched.text)
            self.assertEqual(dispatched.json()['job'], failed['job'])
            retried = client.post('/jobs/' + failed['job_id'] + '/retry', json={})
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual((self.finished(client, ident)['job']['state'], self.receipt(client, ident)['job']['attempts']), ('succeeded', 2))

    def test_lost_accepted_http_response_is_reconciled_without_another_upload(self):
        app = self.enabled_app()
        ident = str(uuid4())
        posts, dropped = [], []
        async def lose_response(scope, receive, send):
            if scope.get('method') == 'POST' and scope.get('path') == '/document-imports':
                posts.append(1)
                async def disconnected(message):
                    if message['type'] == 'http.response.start':
                        dropped.append(message['status'])
                        raise ConnectionResetError('synthetic accepted response loss')
                    await send(message)
                return await app(scope, receive, disconnected)
            return await app(scope, receive, send)
        async def scenario():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=lose_response), base_url='http://testserver') as client:
                    with self.assertRaises(Exception):
                        await client.post('/document-imports', files={'file': ('synthetic.pdf', self.content)}, data={'request_id': ident})
                    response = await client.get('/upload-requests/' + ident)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()['request_id'], ident.replace('-', ''))
                    self.assertEqual(response.json()['upload_state'], 'parsed')
                    self.assertEqual(self.count_documents(app), 1)
                    self.assertEqual(posts, [1])
                    self.assertEqual(dropped[0], 202)
        asyncio.run(scenario())

    def test_raw_route_cancellation_and_lifespan_shutdown_keep_live_parser_lock(self):
        app = self.enabled_app()
        ident = str(uuid4())
        entered, release = threading.Event(), threading.Event()
        original = records.parse_pdf
        def blocked(path):
            entered.set()
            if not release.wait(8):
                raise AssertionError('Bounded synthetic parser wait expired')
            return original(path)
        endpoint = next(route.endpoint for route in app.routes if getattr(route, 'path', None) == '/document-imports')
        encoded = httpx.Request('POST', 'http://testserver/document-imports', files={'file': ('synthetic.pdf', self.content)}, data={'request_id': ident})
        body = encoded.read()
        async def receive():
            return {'type': 'http.request', 'body': body, 'more_body': False}
        scope = {'type': 'http', 'method': 'POST', 'path': '/document-imports',
                 'headers': [(name.lower(), value) for name, value in encoded.headers.raw]}
        async def scenario():
            lifespan = app.router.lifespan_context(app)
            await lifespan.__aenter__()
            closed, pending = False, None
            try:
                pending = asyncio.create_task(endpoint(Request(scope, receive)))
                await wait_async(entered.is_set)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                await lifespan.__aexit__(None, None, None)
                closed = True
                self.assertIsNone(app.state.job_worker._lock_file)
                self.assertTrue(self.lock_held())
                with self.assertRaises(DocumentBusy):
                    with app.state.store.gate.exclusive():
                        pass
                other = self.enabled_app()
                with self.assertRaises(ServiceError) as denied:
                    async with other.router.lifespan_context(other):
                        self.fail('Another owner entered during live parser cancellation')
                self.assertEqual(denied.exception.code, 'LOCAL_SERVICE_RUNNING')
                release.set()
                await wait_async(lambda: not self.lock_held())
                saved = app.state.upload_intents.get(ident)
                self.assertEqual(saved['upload_state'], 'parsed')
                self.assertEqual(saved['dispatch_state'], 'pending')
                self.assertTrue((self.root / 'originals' / (saved['document_id'] + '.pdf')).exists())
            finally:
                release.set()
                if pending is not None and not pending.done():
                    pending.cancel()
                    with suppress(asyncio.CancelledError):
                        await pending
                elif pending is not None and not pending.cancelled():
                    pending.exception()
                if not closed:
                    await lifespan.__aexit__(None, None, None)
                await wait_async(lambda: not self.lock_held())
        with patch.object(records, 'parse_pdf', side_effect=blocked):
            asyncio.run(scenario())
        with TestClient(self.enabled_app()) as client:
            recovered = self.receipt(client, ident)
            self.assertEqual(recovered['dispatch_state'], 'uncertain')
            self.assertIsNone(recovered['job'])
            self.assertEqual(client.get('/jobs').json()['items'], [])
            accepted = client.post('/upload-requests/' + ident + '/dispatch', json={'confirm_uncertain': True})
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(self.finished(client, ident)['job']['attempts'], 1)

    def test_legacy_upload_cancellation_keeps_lock_and_gate_without_enabling_intents(self):
        app = self.app(background_jobs=True)
        entered, release = threading.Event(), threading.Event()
        endpoint = self.endpoint(app, '/documents')
        request = self.multipart_request('/documents')
        with patch.object(records, 'parse_pdf', side_effect=self.pause_actual_call(records.parse_pdf, entered, release)):
            asyncio.run(self.cancel_owned_write(app, lambda: endpoint(request), entered, release, gate_held=True))
        documents = app.state.store.list(20, 0, None)['items']
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]['status'], 'parsed')
        self.assertFalse(documents[0]['queryable'])
        self.assert_no_optional_table(app)

    def test_sync_rebuild_cancellation_retains_actual_exclusive_gate_and_lock(self):
        app = self.app(background_jobs=True)
        entered, release = threading.Event(), threading.Event()
        document = {}
        def prepare():
            document.update(app.state.store.ingest(self.content, 'synthetic.pdf'))
        endpoint = self.endpoint(app, '/documents/{ident}/index')
        with patch.object(retrieval_index, '_rebuild', side_effect=self.pause_actual_call(retrieval_index._rebuild, entered, release)):
            asyncio.run(self.cancel_owned_write(app, lambda: endpoint(document['document_id'], EmptyBody()),
                                               entered, release, prepare=prepare, gate_held=True))
        self.assertTrue(app.state.store.get(document['document_id'])['queryable'])

    def test_document_delete_cancellation_keeps_lock_through_archive_purge_and_file_removal(self):
        self.check_delete_shutdown()

    def test_delete_shutdown_cancellation_still_drains_before_closing_conversations(self):
        self.check_delete_shutdown(cancel_shutdown=True)

    def test_default_delete_shutdown_also_keeps_conversation_dependency_alive(self):
        self.check_delete_shutdown(background_jobs=False)

    def test_cancelled_delete_failure_is_logged_pending_and_recovered_on_restart(self):
        self.check_delete_shutdown(purge_error=True)

    def check_delete_shutdown(self, *, background_jobs=True, cancel_shutdown=False, purge_error=False):
        app = self.app(background_jobs=background_jobs)
        entered, release = threading.Event(), threading.Event()
        document, chat = {}, {}
        owner = str(uuid4())
        async def prepare():
            document.update(app.state.store.ingest(self.content, 'synthetic.pdf'))
            chat.update(await app.state.conversations.create(owner, {
                'document_ids': [document['document_id']], 'retrieval_mode': 'lexical',
                'generation_strategy': 'fixed'}))
            await app.state.conversations.append(owner, chat, 'SYNTHETIC_DELETE_QUESTION', result={
                'outcome': 'answered', 'answer': 'SYNTHETIC_DELETE_ANSWER',
                'citations': [{'document_id': document['document_id'], 'page_number': 1,
                               'quote': 'SYNTHETIC_DELETE_QUOTE'}], 'follow_up_questions': []})
        endpoint = self.endpoint(app, '/documents/{ident}', 'DELETE')
        archive = app.state.traces
        paused = self.pause_actual_call(archive.purge_document, entered, release)
        def purge(ident):
            paused(ident)
            if purge_error:
                raise OSError('synthetic archive failure')
        with patch.object(archive, 'purge_document', side_effect=purge):
            if purge_error:
                with self.assertLogs('rag_app.documents.records', level='ERROR') as captured:
                    asyncio.run(self.cancel_owned_write(app, lambda: endpoint(document['document_id'], EmptyBody()),
                        entered, release, prepare=prepare, gate_held=True, shutdown_waits=True))
                self.assertIn('operation=delete_finish', '\n'.join(captured.output))
            else:
                asyncio.run(self.cancel_owned_write(app, lambda: endpoint(document['document_id'], EmptyBody()),
                    entered, release, prepare=prepare, gate_held=True, shutdown_waits=True,
                    cancel_shutdown=cancel_shutdown, expect_process_lock=background_jobs))
        self.assertIsNone(app.state.conversations.saver)
        ident = document['document_id']
        original = self.root / 'originals' / (ident + '.pdf')
        self.assertEqual(app.state.store.deletion_status(ident)['state'], 'pending' if purge_error else 'complete')
        self.assertEqual(original.exists(), purge_error)
        self.assertTrue(app.state.store.has_deleted_documents({ident}))
        with app.state.store.connection() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM pages WHERE document_id=?', (ident,)).fetchone()[0], 0)

        async def committed_history():
            # Read the committed checkpoint without Conversations.open(): its
            # startup invalidation could otherwise conceal a missed live purge.
            import aiosqlite
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
            from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
            async with aiosqlite.connect(app.state.conversations.path) as connection:
                saver = AsyncSqliteSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
                checkpoint = await saver.aget_tuple(app.state.conversations.config(owner, chat['id']))
                return checkpoint.checkpoint['channel_values']['conversation']
        committed = asyncio.run(committed_history())
        self.assertEqual(committed['turns'][0]['status'], 'completed' if purge_error else 'source_invalid')
        if not purge_error:
            self.assertIsNone(committed['turns'][0]['result'])
            for marker in ('SYNTHETIC_DELETE_QUESTION', 'SYNTHETIC_DELETE_ANSWER', 'SYNTHETIC_DELETE_QUOTE'):
                self.assertNotIn(marker, json.dumps(committed))

        # Reopen the actual SQLite saver, not a mock. Startup recovery must not
        # restore the source or leave associated chat content visible.
        restarted = self.app(background_jobs=background_jobs)
        with TestClient(restarted) as client:
            self.assertEqual(restarted.state.store.deletion_status(ident)['state'], 'complete')
            self.assertFalse(original.exists())
            client.cookies.set('rag_conversation_owner', owner)
            saved = client.get('/conversations/' + chat['id']).json()
            self.assertEqual(saved['turns'][0]['status'], 'source_invalid')
            self.assertIsNone(saved['turns'][0]['result'])
            self.assertEqual(saved['turns'][0]['sources'], [])
            for marker in ('SYNTHETIC_DELETE_QUESTION', 'SYNTHETIC_DELETE_ANSWER', 'SYNTHETIC_DELETE_QUOTE'):
                self.assertNotIn(marker, json.dumps(saved))

    def test_cancelled_ledger_mutation_keeps_ownership_until_actual_write_returns(self):
        app = self.app(background_jobs=True)
        entered, release = threading.Event(), threading.Event()
        job = {}
        queue = app.state.job_worker.queue
        def prepare():
            document = app.state.store.ingest(self.content, 'synthetic.pdf')
            job.update(queue.enqueue([document['document_id']], request_id=str(uuid4())))
        endpoint = self.endpoint(app, '/jobs/{ident}/cancel')
        with patch.object(queue, '_claim', return_value=None), patch.object(queue, 'cancel', side_effect=self.pause_actual_call(queue.cancel, entered, release)):
            asyncio.run(self.cancel_owned_write(app, lambda: endpoint(job['job_id'], EmptyBody()),
                                               entered, release, prepare=prepare))
        self.assertEqual(queue.get(job['job_id'])['state'], 'cancelled')

    def test_existing_index_job_replay_is_read_only_when_new_leases_are_unavailable(self):
        app = self.app(background_jobs=True)
        request_id = str(uuid4())
        with TestClient(app) as client:
            document = client.post('/documents', files={'file': ('synthetic.pdf', self.content)}).json()
            response = client.post('/documents/' + document['document_id'] + '/index-jobs', json={'request_id': request_id})
            self.assertEqual(response.status_code, 202, response.text)
            job_id = response.json()['job_id']
            wait_for(lambda: app.state.job_worker.queue.get(job_id)['state'] == 'succeeded')
            original = app.state.job_worker.queue.get(job_id)
            with patch.object(app.state.job_worker, 'acquire_lease', side_effect=ServiceError(503, 'JOB_WORKER_UNAVAILABLE', 'synthetic closing')) as acquire:
                repeated = client.post('/documents/' + document['document_id'] + '/index-jobs', json={'request_id': request_id})
                self.assertEqual(repeated.status_code, 202, repeated.text)
                self.assertEqual(repeated.json(), original)
                conflict = client.post('/documents/' + str(uuid4()) + '/index-jobs', json={'request_id': request_id})
                self.assertEqual(conflict.status_code, 409)
                with connect(app.state.job_worker.queue.db) as connection:
                    invalid = dict(original['payload'], version=True)
                    connection.execute('UPDATE jobs SET payload_json=? WHERE job_id=?', (json.dumps(invalid), job_id))
                malformed = client.post('/documents/' + document['document_id'] + '/index-jobs', json={'request_id': request_id})
                self.assertEqual(malformed.status_code, 409)
                acquire.assert_not_called()

    def test_trace_timeout_keeps_process_lock_until_actual_archive_write_finishes(self):
        app = self.app(background_jobs=True)
        entered, release = threading.Event(), threading.Event()
        client = TestClient(app)
        client.__enter__()
        closed = False
        archive = app.state.traces
        try:
            with patch.object(archive, 'save', side_effect=self.pause_actual_call(archive.save, entered, release)):
                response = client.post('/search', json={'question': 'ZX768 synthetic'})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(entered.is_set())
                self.assertEqual(response.headers['X-Trace-Status'], 'unconfirmed')
                client.__exit__(None, None, None)
                closed = True
                self.assertTrue(self.lock_held())
                release.set()
                wait_for(lambda: not self.lock_held())
            self.assertIsNotNone(archive.read(response.headers['X-Trace-ID']))
        finally:
            release.set()
            if not closed:
                client.__exit__(None, None, None)
            wait_for(lambda: not self.lock_held())

    def test_trace_lease_rejection_keeps_query_response_and_fixed_diagnostics(self):
        app = self.app(background_jobs=True)
        with TestClient(app) as client:
            error = ServiceError(503, 'JOB_WORKER_UNAVAILABLE', 'private diagnostic /synthetic/secret')
            with patch.object(app.state.job_worker, 'acquire_lease', side_effect=error):
                with self.assertLogs('rag_app.tracing', level='WARNING') as captured:
                    response = client.post('/search', json={'question': 'ZX768 synthetic'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['X-Trace-Status'], 'unconfirmed')
            self.assertIn('exception_type=ServiceError', ' '.join(captured.output))
            self.assertNotIn('secret', ' '.join(captured.output))
            self.assertNotIn('private diagnostic', ' '.join(captured.output))


if __name__ == '__main__':
    unittest.main()
