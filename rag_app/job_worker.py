"""Opt-in single service thread for HTTP-origin indexing tasks.

The process lock spans initialization, recovery, and the actual thread lifetime.
No daemon, model loading, automatic failed-task retry, or worker subprocess.
"""
import fcntl
import os
import threading

from .errors import ServiceError
from .jobs import JobQueue, execute_claim
from .safe_paths import open_directory
from .upload_intents import UploadIntents
from .worker_lease import WorkerLockLease


class ServiceJobWorker:
    def __init__(self, store, *, durable_imports=False):
        self.store = store
        self.queue = JobQueue(store.root)
        self._lock_file = None
        self._ownership_lock = threading.Lock()
        self._closing = False
        self._thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._state_lock = threading.Lock()
        self._state = {'state': 'not_started', 'active_job_id': None, 'error_code': None}
        self.upload_intents = UploadIntents(store, enabled=durable_imports, queue=self.queue, notify=self.notify)

    def __enter__(self):
        descriptor = open_directory(self.store.root, create=True)
        os.close(descriptor)
        descriptor = os.open(self.store.root/'.local-service.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        lock_file = os.fdopen(descriptor, 'a')
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            raise ServiceError(409, 'LOCAL_SERVICE_RUNNING', 'This data directory already has an owner.') from None
        except BaseException:
            lock_file.close()
            raise
        with self._ownership_lock:
            self._lock_file = lock_file
            self._closing = False
        return self

    def acquire_lease(self):
        """Pin this flock ownership before submitting an actual write operation."""
        with self._ownership_lock:
            if self._closing or self._lock_file is None:
                raise ServiceError(503, 'JOB_WORKER_UNAVAILABLE', '本地服务正在停止，不能开始新的写入操作。')
            return WorkerLockLease.duplicate(self._lock_file.fileno())

    def start(self):
        if self._lock_file is None or self._thread is not None:
            raise RuntimeError('Worker must start once while owning the process lock')
        self.queue.initialize()
        self.queue._recover()
        if self.upload_intents.enabled:
            self.upload_intents.initialize()
            self.upload_intents.recover()
        self._thread = threading.Thread(target=self._run, name='rag-index-jobs', daemon=False)
        self._thread.start()

    def status(self):
        with self._state_lock:
            return dict(self._state)

    def _update(self, **values):
        with self._state_lock:
            self._state.update(values)

    def notify(self):
        self._wake.set()

    def _run(self):
        try:
            while not self._stop.is_set():
                self._wake.clear()
                self._update(state='idle', active_job_id=None)
                if self.upload_intents.enabled:
                    self.upload_intents.publish_pending(limit=1)
                claim = self.queue._claim(origin='http')
                if claim is None:
                    self._wake.wait(1)
                    continue
                self._update(state='working', active_job_id=claim[0])
                result = execute_claim(self.queue, claim, initialized_store=self.store, defer_busy=True)
                if result is None:
                    # Busy is known to precede any rebuild work. Do not spin the DB.
                    self._wake.wait(0.25)
            self._update(state='stopped', active_job_id=None)
        except Exception as error:
            # A failed claim/completion write can be uncertain. Stop; startup
            # recovery will require manual retry, never silently execute again.
            self._update(state='failed', error_code=type(error).__name__)

    def __exit__(self, exc_type, exc, tb):
        with self._ownership_lock:
            self._closing = True
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            # Deliberately synchronous: cancellation of an async wait must
            # not release the process lock while the worker is still alive.
            # An interrupted join leaves the lock held, never falsely released.
            try:
                self._thread.join()
            except RuntimeError:
                # A failed or interrupted start can leave an unjoinable
                # thread even after a native child was created. Keep the
                # process lock; a failed startup requires process exit.
                # Preserve its original cause while unwinding the context.
                if exc_type is not None:
                    return False
                raise
        with self._ownership_lock:
            if self._lock_file is not None:
                # Outstanding submitted work leases retain this same flock until
                # their actual thread exits. Never issue LOCK_UN on a dup.
                self._lock_file.close()
                self._lock_file = None
