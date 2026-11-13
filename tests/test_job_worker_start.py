"""Thread creation failures and uncertain starts use only temporary stores."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.job_worker import ServiceJobWorker


class ServiceJobWorkerStartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='rag-worker-start-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root)

    def assert_lock_available(self):
        with ServiceJobWorker(self.store):
            pass

    def assert_lock_held(self):
        with self.assertRaises(ServiceError) as caught:
            with ServiceJobWorker(self.store):
                pass
        self.assertEqual(caught.exception.code, 'LOCAL_SERVICE_RUNNING')

    def test_native_thread_creation_failure_preserves_error_and_retains_lock(self):
        worker = ServiceJobWorker(self.store)
        failure = RuntimeError("can't start new thread")
        run_entered = threading.Event()
        try:
            # Exercise standard Thread.start and __exit__/Thread.join. Only the
            # native allocation boundary fails, before any child is created.
            with patch('threading._start_new_thread', side_effect=failure) as start_native:
                with patch.object(worker, '_run', side_effect=run_entered.set):
                    with self.assertRaises(RuntimeError) as caught:
                        with worker:
                            self.store.initialize()
                            worker.start()
            start_native.assert_called_once()
            with self.subTest('original startup error'):
                self.assertIs(caught.exception, failure)
            self.assertFalse(run_entered.is_set())
            self.assertIsNotNone(worker._lock_file)
            self.assert_lock_held()
            # Without a pending startup error the inability to join must
            # remain explicit, and ownership must still not be released.
            with self.assertRaisesRegex(RuntimeError, 'cannot join thread before it is started'):
                worker.__exit__(None, None, None)
            self.assert_lock_held()
        finally:
            # Only this fixture knows the native call never happened. The
            # product conservatively requires process exit to release it.
            if worker._lock_file is not None:
                worker._lock_file.close()
                worker._lock_file = None
        self.assert_lock_available()

    def check_uncertain_start(self, interruption):
        worker = ServiceJobWorker(self.store)
        native_entered, release_bootstrap = threading.Event(), threading.Event()
        original_bootstrap = threading.Thread._bootstrap
        original_wait = threading.Event.wait

        def paused_bootstrap(thread):
            native_entered.set()
            # Always enter the real bootstrap, even on timeout, so Python can
            # register and retire the child normally during test cleanup.
            original_wait(release_bootstrap, 8)
            original_bootstrap(thread)

        def interrupt_started_wait(event, timeout=None):
            if worker._thread is not None and event is worker._thread._started:
                self.assertTrue(original_wait(native_entered, 5))
                raise interruption
            return original_wait(event, timeout)

        try:
            with self.assertRaises(BaseException) as caught:
                with worker:
                    self.store.initialize()
                    with patch.object(threading.Thread, '_bootstrap', paused_bootstrap):
                        with patch.object(threading.Event, 'wait', interrupt_started_wait):
                            worker.start()
            with self.subTest('original startup error'):
                self.assertIs(caught.exception, interruption)
            self.assertTrue(native_entered.is_set())
            # Both public observations say "not started" even though a native
            # child really exists. Neither authorizes releasing ownership.
            self.assertIsNone(worker._thread.ident)
            self.assertFalse(worker._thread.is_alive())
            self.assertIsNotNone(worker._lock_file)
            self.assert_lock_held()
        finally:
            release_bootstrap.set()
            if worker._thread is not None:
                self.assertTrue(original_wait(worker._thread._started, 5))
                worker._thread.join(5)
                self.assertFalse(worker._thread.is_alive())
            worker.__exit__(None, None, None)
        self.assertIsNone(worker._lock_file)
        self.assert_lock_available()

    def test_keyboard_interrupted_start_retains_lock_until_real_native_child_exits(self):
        self.check_uncertain_start(KeyboardInterrupt('synthetic interruption after native spawn'))

    def test_runtime_interrupted_start_retains_lock_until_real_native_child_exits(self):
        self.check_uncertain_start(RuntimeError('synthetic callback failure after native spawn'))

    def test_successful_start_still_joins_before_releasing_lock(self):
        worker = ServiceJobWorker(self.store)
        with worker:
            self.store.initialize()
            worker.start()
            self.assert_lock_held()
        self.assertFalse(worker._thread.is_alive())
        self.assertIsNone(worker._lock_file)
        self.assert_lock_available()


if __name__ == '__main__':
    unittest.main()
