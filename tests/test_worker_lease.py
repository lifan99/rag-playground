"""Temporary flock leases survive real AnyIO cancellation and descriptor reuse."""
import asyncio
from contextlib import nullcontext, suppress
import errno
import fcntl
import gc
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import weakref

import anyio
from anyio._backends._asyncio import WorkerThread
from starlette.concurrency import run_in_threadpool

from rag_app.lifecycle import DocumentBusy, LifecycleGate
from rag_app.worker_lease import WorkerLockLease


class WorkerLockLeaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='rag-worker-lease-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / '.local-service.lock'
        self.owner = self.path.open('a')
        self.addCleanup(self.owner.close)
        fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def held(self):
        with self.path.open('a') as candidate:
            try:
                fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def capture_duplicate(self, output):
        duplicate = os.dup
        def capture(descriptor):
            result = duplicate(descriptor)
            output.append(result)
            return result
        return patch('rag_app.worker_lease.os.dup', side_effect=capture)

    def test_parent_close_keeps_lock_until_noninheritable_lease_closes(self):
        descriptors = []
        with self.capture_duplicate(descriptors):
            lease = WorkerLockLease.duplicate(self.owner.fileno())
        try:
            self.assertFalse(os.get_inheritable(descriptors[0]))
            self.assertFalse(lease._finalizer.atexit)
            self.owner.close()
            self.assertTrue(self.held())
        finally:
            lease.close()
        self.assertFalse(self.held())

    def test_explicit_close_and_gc_do_not_close_reused_descriptor(self):
        descriptors = []
        with self.capture_duplicate(descriptors):
            lease = WorkerLockLease.duplicate(self.owner.fileno())
        lease.close()
        replacement = os.open(self.root / 'replacement', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            self.assertEqual(replacement, descriptors[0])
            lease.close()
            reference = weakref.ref(lease)
            del lease
            gc.collect()
            self.assertIsNone(reference())
            os.fstat(replacement)
        finally:
            os.close(replacement)

    def test_unsubmitted_unreachable_lease_releases_lock(self):
        lease = WorkerLockLease.duplicate(self.owner.fileno())
        self.owner.close()
        reference = weakref.ref(lease)
        self.assertTrue(self.held())
        del lease
        gc.collect()
        self.assertIsNone(reference())
        self.assertFalse(self.held())

    def test_constructor_failure_before_registration_closes_only_duplicate(self):
        descriptors = []
        failure = MemoryError('synthetic finalizer registration failure')
        with self.capture_duplicate(descriptors):
            with patch('rag_app.worker_lease.weakref.finalize', side_effect=failure):
                with self.assertRaises(MemoryError) as caught:
                    WorkerLockLease.duplicate(self.owner.fileno())
        self.assertIs(caught.exception, failure)
        with self.assertRaises(OSError) as closed:
            os.fstat(descriptors[0])
        self.assertEqual(closed.exception.errno, errno.EBADF)
        self.assertTrue(self.held())

    def test_constructor_failure_after_registration_cannot_close_reused_fd(self):
        descriptors, registered, retained_leases = [], [], []
        original_finalize = weakref.finalize
        failure = RuntimeError('synthetic failure after finalizer registration')
        def register_then_fail(lease, callback):
            retained_leases.append(lease)
            registered.append(original_finalize(lease, callback))
            raise failure
        with self.capture_duplicate(descriptors):
            with patch('rag_app.worker_lease.weakref.finalize', side_effect=register_then_fail):
                with self.assertRaises(RuntimeError) as caught:
                    WorkerLockLease.duplicate(self.owner.fileno())
        self.assertIs(caught.exception, failure)
        replacement = os.open(self.root / 'replacement', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            self.assertEqual(replacement, descriptors[0])
            registered[0]()
            retained_leases.clear()
            gc.collect()
            os.fstat(replacement)
            self.assertTrue(self.held())
        finally:
            os.close(replacement)

    def test_descriptor_setup_failure_closes_duplicate_and_preserves_error(self):
        descriptors = []
        failure = OSError('synthetic descriptor setup failure')
        with self.capture_duplicate(descriptors):
            with patch('rag_app.worker_lease.os.set_inheritable', side_effect=failure):
                with self.assertRaises(OSError) as caught:
                    WorkerLockLease.duplicate(self.owner.fileno())
        self.assertIs(caught.exception, failure)
        with self.assertRaises(OSError) as closed:
            os.fstat(descriptors[0])
        self.assertEqual(closed.exception.errno, errno.EBADF)
        self.assertTrue(self.held())

    async def wait_until(self, check):
        deadline = time.monotonic() + 5
        while not check():
            if time.monotonic() > deadline:
                self.fail('Bounded synthetic lease wait timed out')
            await asyncio.sleep(0.005)

    async def cancellation_case(self, mode):
        gate = LifecycleGate()
        entered, release, finished, allocated = (threading.Event() for _ in range(4))
        references = []

        def writer(lease):
            try:
                with gate.operation():
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError('Bounded synthetic writer timed out')
            finally:
                lease.close()
                finished.set()

        async def request():
            lease = WorkerLockLease.duplicate(self.owner.fileno())
            references.append(weakref.ref(lease))
            allocated.set()
            return await run_in_threadpool(writer, lease)

        blocker = task = None
        paused, resume_pool = threading.Event(), threading.Event()
        original_run = WorkerThread.run
        def paused_pool(worker):
            paused.set()
            resume_pool.wait(5)
            original_run(worker)
        try:
            if mode == 'before_dispatch':
                anyio.to_thread.current_default_thread_limiter().total_tokens = 1
                blocker = asyncio.create_task(run_in_threadpool(lambda: (entered.set(), release.wait(5))))
                await self.wait_until(entered.is_set)
                entered.clear()
            context = patch.object(WorkerThread, 'run', paused_pool) if mode == 'queued' else nullcontext()
            with context:
                task = asyncio.create_task(request())
                await self.wait_until(allocated.is_set)
                if mode == 'live':
                    await self.wait_until(entered.is_set)
                elif mode == 'queued':
                    await self.wait_until(paused.is_set)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.owner.close()
                if mode in ('live', 'queued'):
                    self.assertTrue(self.held())
                if mode == 'live':
                    with self.assertRaises(DocumentBusy):
                        with gate.exclusive():
                            pass
                    self.assertFalse(finished.is_set())
                del task
                task = None
                gc.collect()
                resume_pool.set()
                release.set()
                if blocker is not None:
                    await blocker
                if mode == 'live':
                    await self.wait_until(finished.is_set)
                await self.wait_until(lambda: references[0]() is None)
                self.assertFalse(self.held())
                self.assertEqual(entered.is_set(), mode == 'live')
        finally:
            release.set()
            resume_pool.set()
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if blocker is not None:
                await blocker
            if mode == 'live' and entered.is_set():
                await self.wait_until(finished.is_set)

    def test_raw_task_cancellation_keeps_live_writer_lock_and_gate(self):
        asyncio.run(self.cancellation_case('live'))

    def test_cancellation_before_dispatch_does_not_run_or_leak_lease(self):
        asyncio.run(self.cancellation_case('before_dispatch'))

    def test_queued_cancelled_call_retains_lease_until_worker_skips_it(self):
        asyncio.run(self.cancellation_case('queued'))


if __name__ == '__main__':
    unittest.main()
