"""Default-launcher ownership with real flock leases and disposable writers.

These tests use in-process ASGI only. Real server/signal probes belong outside
the offline suite; no model, external service, or existing data is required.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from starlette.requests import Request

from rag_app.api import create_app
from rag_app.documents import records
from rag_app.lifecycle import DocumentBusy
from rag_app.retrieval import embedding, index as retrieval_index
from rag_app.worker_lease import WorkerLockLease
from run_local import _default_write_lease_factory
from tests.fixtures import pdf_bytes


async def wait_until(check, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        await asyncio.sleep(0.005)
    raise AssertionError('Bounded synthetic ownership wait expired')


def cleanup_fixture(root, identity, owners, writers, retention_root, *, timeout=2):
    """Never erase a live writer's fixture, even if its lease was faulty."""
    try:
        for owner in owners:
            owner.close()
        deadline = time.monotonic() + timeout
        for _started, finished in writers:
            # Registration means this case submits the callable. An unset
            # started event does not prove it was never queued or will not run.
            if not finished.wait(max(0, deadline - time.monotonic())):
                raise AssertionError('Synthetic writer has not finished; fixture retained')
        current = root.lstat()
        if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != identity:
            raise AssertionError('Synthetic fixture identity changed; fixture retained')
        lock_path = root / '.local-service.lock'
        if lock_path.exists():
            with lock_path.open('a') as contender:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(root)
        else:
            shutil.rmtree(root)
    except BaseException:
        marker = retention_root / '.retain-for-inspection'
        record = {'version': 1, 'code': 'DEFAULT_OWNERSHIP_CLEANUP_INCOMPLETE', 'fixture': str(root)}
        encoded = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        try:
            descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                if len(encoded) > 8192:
                    raise RuntimeError('Retention marker exceeded its bound')
                with os.fdopen(descriptor, 'wb', closefd=False) as output:
                    output.write(encoded)
                    output.flush()
            finally:
                os.close(descriptor)
        raise


class DefaultWriteOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rag-default-owner-'))
        info = self.root.lstat()
        self.owners, self.writers = [], []
        self.addCleanup(cleanup_fixture, self.root, (info.st_dev, info.st_ino),
                        self.owners, self.writers, self.root.parent)
        self.content = pdf_bytes(['ZX768 synthetic default ownership.'])

    def owner(self):
        handle = (self.root / '.local-service.lock').open('a')
        self.owners.append(handle)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle

    def locked(self):
        with (self.root / '.local-service.lock').open('a') as contender:
            try:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def app(self, owner, **options):
        return create_app(self.root, generation_enabled=False,
                          write_lease_factory=_default_write_lease_factory(owner), **options)

    def assert_default_storage(self, app):
        self.assertIsNone(app.state.job_worker)
        self.assertFalse((self.root / 'jobs.sqlite3').exists())
        with app.state.store.connection() as connection:
            self.assertIsNone(connection.execute(
                "SELECT name FROM sqlite_master WHERE name='upload_intents'").fetchone())

    def multipart_request(self):
        encoded = httpx.Request('POST', 'http://testserver/documents',
                                files={'file': ('synthetic.pdf', self.content, 'application/pdf')})
        body = encoded.read()

        async def receive():
            return {'type': 'http.request', 'body': body, 'more_body': False}

        return Request({'type': 'http', 'method': 'POST', 'path': '/documents',
                        'headers': [(key.lower(), value) for key, value in encoded.headers.raw]}, receive)

    def blocked(self, function, entered, release):
        def invoke(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise AssertionError('Bounded synthetic writer wait expired')
            return function(*args, **kwargs)
        return invoke

    def tracked(self, function):
        started, finished = threading.Event(), threading.Event()
        self.writers.append((started, finished))

        def invoke(*args, **kwargs):
            started.set()
            try:
                return function(*args, **kwargs)
            finally:
                finished.set()
        return invoke

    async def wait_writers(self):
        await wait_until(lambda: all(finished.is_set() for _started, finished in self.writers))

    def assert_gate_busy(self, app):
        with self.assertRaises(DocumentBusy):
            with app.state.store.gate.exclusive():
                pass

    async def stop_task(self, task):
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        elif not task.cancelled():
            task.exception()

    async def cancel_startup(self, app, owner, entered, release, *, gate_held=False):
        lifespan = app.router.lifespan_context(app)
        startup = asyncio.create_task(lifespan.__aenter__())
        try:
            await wait_until(entered.is_set)
            startup.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await startup
            owner.close()
            self.assertTrue(self.locked())
            if gate_held:
                self.assert_gate_busy(app)
            release.set()
            await wait_until(lambda: not self.locked())
            await self.wait_writers()
        finally:
            release.set()
            entered_successfully = startup.done() and not startup.cancelled() and startup.exception() is None
            await self.stop_task(startup)
            if entered_successfully:
                await lifespan.__aexit__(None, None, None)
            owner.close()
            await self.wait_writers()
            await wait_until(lambda: not self.locked())

    def test_cleanup_retains_unknown_or_live_writer_even_when_lock_is_available(self):
        retained = self.root / 'isolated-retention-marker'
        retained.mkdir()
        nested = retained / 'unfinished-fixture'
        nested.mkdir()
        identity = nested.stat()
        release, started, finished = threading.Event(), threading.Event(), threading.Event()
        self.writers.append((started, finished))

        def writer():
            started.set()
            try:
                if release.wait(8):
                    (nested / 'completed-write').write_text('synthetic completion')
            finally:
                finished.set()

        thread = threading.Thread(target=writer)
        start_attempted = False
        try:
            # A registered call with unknown start is also not safe to erase.
            with self.assertRaises(AssertionError):
                cleanup_fixture(nested, (identity.st_dev, identity.st_ino), [],
                                [(started, finished)], retained, timeout=0)
            marker = retained / '.retain-for-inspection'
            self.assertEqual(json.loads(marker.read_text())['code'], 'DEFAULT_OWNERSHIP_CLEANUP_INCOMPLETE')
            self.assertTrue(nested.is_dir())
            # Existing markers, including symlinks, must be kept verbatim.
            target = retained / 'marker-target'
            target.write_text('synthetic unchanged marker target')
            marker.unlink()
            marker.symlink_to(target)
            start_attempted = True
            thread.start()
            self.assertTrue(started.wait(8))
            # No held flock: this simulates the early-release regression the
            # ownership tests are meant to detect, rather than trusting it.
            with self.assertRaises(AssertionError):
                cleanup_fixture(nested, (identity.st_dev, identity.st_ino), [],
                                [(started, finished)], retained, timeout=0)
            self.assertTrue(nested.is_dir())
            self.assertTrue(marker.is_symlink())
            self.assertEqual(target.read_text(), 'synthetic unchanged marker target')
            release.set()
            thread.join(8)
            self.assertFalse(thread.is_alive())
            self.assertTrue((nested / 'completed-write').is_file())
            cleanup_fixture(nested, (identity.st_dev, identity.st_ino), [],
                            [(started, finished)], retained)
            self.assertFalse(nested.exists())
        finally:
            release.set()
            if start_attempted:
                thread.join(8)
            else:
                # Here the test itself knows Thread.start was never called.
                finished.set()

    def test_default_http_upload_stays_201_without_optional_storage(self):
        async def scenario():
            owner = self.owner()
            actual_factory = _default_write_lease_factory(owner)
            calls = []

            def acquire():
                calls.append(threading.get_ident())
                return actual_factory()

            app = create_app(self.root, generation_enabled=False, write_lease_factory=acquire)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
                    uploaded = await client.post('/documents', files={'file': ('synthetic.pdf', self.content, 'application/pdf')})
                    self.assertEqual(uploaded.status_code, 201, uploaded.text)
                    self.assertEqual(uploaded.json()['status'], 'parsed')
                    self.assertFalse(uploaded.json()['queryable'])
                    health = (await client.get('/health')).json()['jobs']
                    self.assertFalse(health['enabled'])
                    self.assertFalse(health['durable_imports'])
                    self.assertFalse(health['upload_receipts_available'])
            self.assert_default_storage(app)
            self.assertTrue(calls)
            self.assertEqual(set(calls), {threading.get_ident()})
            owner.close()
            self.assertFalse(self.locked())
        asyncio.run(scenario())

    def test_background_owner_and_external_factory_are_rejected_before_initialization(self):
        with patch.object(WorkerLockLease, 'duplicate') as duplicate:
            with self.assertRaises(ValueError):
                create_app(self.root, background_jobs=True, write_lease_factory=lambda: duplicate(0))
        duplicate.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_launcher_factory_rejects_other_threads_and_closed_owner_without_dup(self):
        owner = self.owner()
        acquire = _default_write_lease_factory(owner)
        with patch.object(WorkerLockLease, 'duplicate', wraps=WorkerLockLease.duplicate) as duplicate:
            with ThreadPoolExecutor(max_workers=1) as executor:
                with self.assertRaises(RuntimeError):
                    executor.submit(acquire).result(timeout=8)
            duplicate.assert_not_called()
            lease = acquire()
            owner.close()
            self.assertTrue(self.locked())
            lease.close()
            self.assertFalse(self.locked())
            duplicate.reset_mock()
            with self.assertRaises((ValueError, OSError)):
                acquire()
            duplicate.assert_not_called()

    def test_cancelled_upload_keeps_actual_parser_flock_and_store_gate(self):
        entered, release = threading.Event(), threading.Event()

        async def scenario():
            owner = self.owner()
            app = self.app(owner)
            lifespan = app.router.lifespan_context(app)
            await lifespan.__aenter__()
            endpoint = next(route.endpoint for route in app.routes if getattr(route, 'path', None) == '/documents' and 'POST' in route.methods)
            actual_ingest = patch.object(app.state.store, 'ingest', side_effect=self.tracked(app.state.store.ingest))
            actual_ingest.start()
            self.addCleanup(actual_ingest.stop)
            pending = asyncio.create_task(endpoint(self.multipart_request()))
            closed = False
            try:
                await wait_until(entered.is_set)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                await lifespan.__aexit__(None, None, None)
                closed = True
                owner.close()
                self.assertTrue(self.locked())
                self.assert_gate_busy(app)
                release.set()
                await wait_until(lambda: not self.locked())
                await self.wait_writers()
                with app.state.store.gate.exclusive():
                    pass
                documents = app.state.store.list(20, 0, None)['items']
                self.assertEqual(len(documents), 1)
                self.assertEqual(documents[0]['status'], 'parsed')
                self.assertFalse(documents[0]['queryable'])
                self.assertTrue((self.root / 'originals' / (documents[0]['document_id'] + '.pdf')).is_file())
                self.assert_default_storage(app)
            finally:
                release.set()
                await self.stop_task(pending)
                if not closed:
                    await lifespan.__aexit__(None, None, None)
                owner.close()
                await self.wait_writers()
                await wait_until(lambda: not self.locked())
                actual_ingest.stop()

        with patch.object(records, 'parse_pdf', side_effect=self.blocked(records.parse_pdf, entered, release)):
            asyncio.run(scenario())

    def test_cancelled_startup_initializer_retains_lock_until_its_transaction_finishes(self):
        entered, release = threading.Event(), threading.Event()
        observed = []
        original = retrieval_index.initialize

        def blocked_initialize(connection):
            original(connection)
            observed.append(connection.in_transaction)
            entered.set()
            if not release.wait(8):
                raise AssertionError('Bounded synthetic initialization wait expired')

        async def scenario():
            owner = self.owner()
            app = self.app(owner)
            with patch.object(app.state.store, 'initialize', side_effect=self.tracked(app.state.store.initialize)):
                await self.cancel_startup(app, owner, entered, release)
            self.assertEqual(observed, [True])
            with app.state.store.connection() as connection:
                self.assertEqual(connection.execute('SELECT count(*) FROM index_metadata').fetchone()[0], 1)
            self.assert_default_storage(app)

        with patch.object(retrieval_index, 'initialize', side_effect=blocked_initialize):
            asyncio.run(scenario())

    def test_cancelled_startup_deletion_recovery_retains_lock_and_exclusive_gate(self):
        entered, release = threading.Event(), threading.Event()

        async def scenario():
            owner = self.owner()
            app = self.app(owner)
            store = app.state.store
            # Prepare a disposable interrupted deletion before starting lifespan.
            store.initialize()
            document = store.ingest(self.content, 'synthetic.pdf')['document_id']
            with store.connection() as connection:
                connection.execute("INSERT INTO document_deletions VALUES(?,'pending',?,?)",
                                   (document, '2026-11-11T00:00:00Z', '2026-11-11T00:00:00Z'))
            archive = app.state.traces
            with patch.object(archive, 'purge_document', side_effect=self.blocked(archive.purge_document, entered, release)), \
                    patch.object(store, 'delete', side_effect=self.tracked(store.delete)):
                await self.cancel_startup(app, owner, entered, release, gate_held=True)
            self.assertEqual(store.deletion_status(document)['state'], 'complete')
            self.assertFalse((store.originals / (document + '.pdf')).exists())
            with store.gate.exclusive():
                pass
            self.assert_default_storage(app)
        asyncio.run(scenario())

    def test_cancelled_local_embedding_startup_retains_lease_without_loading_a_model(self):
        entered, release = threading.Event(), threading.Event()
        calls = []

        def fake_load(path):
            calls.append((path, threading.get_ident()))
            entered.set()
            if not release.wait(8):
                raise AssertionError('Bounded synthetic embedding wait expired')
            return object()

        async def scenario():
            owner = self.owner()
            model_path = self.root / 'synthetic-model-never-read'
            app = self.app(owner, embedding_model_dir=model_path)
            await self.cancel_startup(app, owner, entered, release)
            self.assertEqual(calls[0][0], model_path)
            self.assertNotEqual(calls[0][1], threading.get_ident())
            self.assertFalse(model_path.exists())

        with patch.object(embedding, 'BGEEmbedder', side_effect=self.tracked(fake_load)):
            asyncio.run(scenario())

    def test_trace_timeout_and_lifespan_exit_retain_actual_archive_writer_lock(self):
        entered, release = threading.Event(), threading.Event()

        async def scenario():
            owner = self.owner()
            app = self.app(owner)
            archive = app.state.traces
            lifespan = app.router.lifespan_context(app)
            await lifespan.__aenter__()
            closed = False
            try:
                # _cutoff runs inside save's real writer lock and SQLite scope.
                with patch.object(archive, '_cutoff', side_effect=self.blocked(archive._cutoff, entered, release)), \
                        patch.object(archive, 'save', side_effect=self.tracked(archive.save)):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
                        response = await client.post('/search', json={'question': 'ZX768 synthetic'})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()['outcome'], 'insufficient_evidence')
                    self.assertTrue(entered.is_set())
                    self.assertEqual(response.headers['X-Trace-Status'], 'unconfirmed')
                    await lifespan.__aexit__(None, None, None)
                    closed = True
                    owner.close()
                    self.assertTrue(self.locked())
                    release.set()
                    await wait_until(lambda: not self.locked())
                    await self.wait_writers()
                self.assertIsNotNone(archive.read(response.headers['X-Trace-ID']))
                self.assert_default_storage(app)
            finally:
                release.set()
                if not closed:
                    await lifespan.__aexit__(None, None, None)
                owner.close()
                await self.wait_writers()
                await wait_until(lambda: not self.locked())
        asyncio.run(scenario())

    def test_uninjected_embedding_states_and_thread_execution_remain_compatible(self):
        async def scenario():
            cases = [('unconfigured', {}, 'not_configured'),
                     ('encoder', {'embedding_encoder': object()}, 'ready'),
                     ('directory', {'embedding_model_dir': self.root / 'fake-model'}, 'ready'),
                     ('failed', {'embedding_model_dir': self.root / 'failed-model'}, 'unavailable')]
            for name, options, expected in cases:
                with self.subTest(case=name):
                    calls = []

                    def fake_load(path):
                        calls.append(threading.get_ident())
                        if name == 'failed':
                            raise OSError('synthetic unavailable model')
                        return object()

                    app = create_app(self.root / name, generation_enabled=False, **options)
                    with patch.object(embedding, 'BGEEmbedder', side_effect=fake_load):
                        async with app.router.lifespan_context(app):
                            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
                                response = await client.get('/retrieval/status')
                                self.assertEqual(response.status_code, 200, response.text)
                                self.assertEqual(response.json()['model']['state'], expected)
                                lexical = await client.post('/search', json={'question': 'ZX768 synthetic'})
                                self.assertEqual(lexical.status_code, 200, lexical.text)
                    self.assertFalse((self.root / name / '.local-service.lock').exists())
                    if 'embedding_model_dir' in options:
                        self.assertEqual(len(calls), 1)
                        self.assertNotEqual(calls[0], threading.get_ident())
                    else:
                        self.assertEqual(calls, [])
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
