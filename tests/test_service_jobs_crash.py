"""External SIGKILL rehearsal for the real opt-in worker; no HTTP listener."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from rag_app.db import connect
from rag_app.documents.records import Store
from rag_app.jobs import JobQueue
from rag_app.retrieval.index import rebuild, status
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes

PROBE = Path(__file__).with_name('service_jobs_crash_probe.py').resolve()
EVIDENCE = []
LIVE_PROBES = []
FRAME_LIMIT = 8192


def retain_fixture(root, cleanup_failed):
    """Coordinate with the outer offline runner without touching other paths."""
    outer = Path(tempfile.gettempdir()).resolve(strict=True)
    root = root.resolve(strict=True)
    if root == outer or not root.is_relative_to(outer):
        raise RuntimeError('Retention marker requires an owned temporary descendant')
    marker = outer / '.retain-for-inspection'
    record = {'version': 1, 'code': 'SERVICE_CRASH_CLEANUP_FAILED' if cleanup_failed else 'SERVICE_CRASH_FIXTURE_RETAINED',
              'fixture': str(root)}
    encoded = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    # Create first so even an unexpected size failure causes the
    # outer runner to retain its root rather than delete a live child's Store.
    try:
        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return
    try:
        if len(encoded) > FRAME_LIMIT:
            raise RuntimeError('Retention marker exceeded its bound')
        with os.fdopen(descriptor, 'wb', closefd=False) as output:
            output.write(encoded)
            output.flush()
    finally:
        os.close(descriptor)


class Probe:
    """Own exactly one subprocess and its pidfd, including failed launches."""
    def __init__(self, root, mode, job, index, nonce, *, optimized=False, temporary_root=None):
        self.root, self.mode, self.job, self.nonce = root, mode, job, nonce
        self.temporary_root = temporary_root or root.parent
        self.events, self.errors, self.buffer = [], bytearray(), bytearray()
        self.process = None
        self.pidfd = None
        self.selector = selectors.DefaultSelector()
        self.command_sequence = 0
        self.command = [sys.executable, '-B', '-u', *(['-O'] if optimized else []),
                        str(PROBE), mode, str(root), job, index, nonce]
        LIVE_PROBES.append(self)

    def start(self):
        environment = dict(os.environ, TMPDIR=str(self.temporary_root), PYTHONDONTWRITEBYTECODE='1')
        self.process = subprocess.Popen(self.command, cwd=PROBE.parents[1], env=environment,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        shell=False, close_fds=True, bufsize=0)
        try:
            self.pidfd = os.pidfd_open(self.process.pid)
        except OSError:
            # No unpinned numeric-PID signal fallback. The child has a watchdog.
            self.process.stdin.close()
            self.process.wait(timeout=35)
            raise
        for stream, name in ((self.process.stdout, 'stdout'), (self.process.stderr, 'stderr')):
            os.set_blocking(stream.fileno(), False)
            self.selector.register(stream, selectors.EVENT_READ, name)
        return self

    def _read(self, timeout):
        for key, _ in self.selector.select(timeout):
            chunk = os.read(key.fileobj.fileno(), 4096)
            if not chunk:
                self.selector.unregister(key.fileobj)
                continue
            destination = self.buffer if key.data == 'stdout' else self.errors
            destination.extend(chunk)
            if len(destination) > (FRAME_LIMIT if key.data == 'stdout' else 65536):
                raise RuntimeError('Probe output exceeded its bound')

    def event(self, expected, sequence=0, timeout=15):
        until = time.monotonic() + timeout
        while b'\n' not in self.buffer:
            remaining = until - time.monotonic()
            if remaining <= 0 or not self.selector.get_map():
                raise RuntimeError(f'No {expected} frame; exit={self.process.poll()}; stderr={self.errors.decode(errors="replace")}')
            self._read(min(remaining, .5))
        raw, _, rest = self.buffer.partition(b'\n')
        self.buffer[:] = rest
        frame = json.loads(raw)
        self.events.append(frame)
        identity = (frame.get('version'), frame.get('nonce'), frame.get('mode'), frame.get('job_id'), frame.get('event'), frame.get('seq'))
        if identity != (1, self.nonce, self.mode, self.job, expected, sequence):
            raise RuntimeError('Unexpected probe frame: ' + json.dumps(frame))
        return frame

    def send(self, command):
        self.command_sequence += 1
        frame = json.dumps({'version': 1, 'nonce': self.nonce, 'seq': self.command_sequence, 'command': command}).encode() + b'\n'
        descriptor = self.process.stdin.fileno()
        os.set_blocking(descriptor, False)
        until = time.monotonic() + 5
        with selectors.DefaultSelector() as writable:
            writable.register(descriptor, selectors.EVENT_WRITE)
            while frame:
                remaining = until - time.monotonic()
                if remaining <= 0 or not writable.select(remaining):
                    raise RuntimeError('Probe command deadline expired')
                try:
                    frame = frame[os.write(descriptor, frame):]
                except BlockingIOError:
                    continue
        return self.command_sequence

    def kill(self):
        if self.process is not None and self.process.poll() is None:
            if self.pidfd is None:
                raise RuntimeError('Cannot signal child without its pidfd')
            try:
                signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return self.process.wait(timeout=5)

    def close(self):
        try:
            if self.process is not None:
                if self.process.poll() is None:
                    if self.pidfd is not None:
                        self.kill()
                    else:
                        self.process.wait(timeout=35)
                # EOF should be immediate after reaping; retain a deadline even
                # for unexpected inherited descriptors or a broken probe.
                until = time.monotonic() + 2
                while self.selector.get_map():
                    if time.monotonic() >= until:
                        raise RuntimeError('Probe output did not close after exit')
                    self._read(.1)
        finally:
            # Keep a live child's pinned identity if reaping itself failed.
            if self.process is None or self.process.poll() is not None:
                if self.process is not None:
                    for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                        stream.close()
                self.selector.close()
                if self.pidfd is not None:
                    os.close(self.pidfd)
                    self.pidfd = None


class ServiceWorkerCrashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
            raise unittest.SkipTest('Linux pidfd support is required for exact-child crash evidence')
        try:
            descriptor = os.pidfd_open(os.getpid())
        except OSError as error:
            raise unittest.SkipTest('Kernel pidfd support unavailable: ' + type(error).__name__) from error
        os.close(descriptor)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rag-service-crash-')).resolve()
        self.probes = []
        self.passed = False
        self.addCleanup(self.cleanup)

    def cleanup(self):
        cleanup_errors = []
        for probe in self.probes:
            try:
                probe.close()
            except Exception as error:
                cleanup_errors.append(f'{type(error).__name__}: {error}')
        if hasattr(self, 'evidence'):
            self.evidence['cleanup'] = {'errors': cleanup_errors, 'processes': [
                {'mode': p.mode, 'returncode': p.process.poll() if p.process else None,
                 'stderr': p.errors.decode(errors='replace')} for p in self.probes]}
            if cleanup_errors:
                self.evidence['passed'] = False
        if cleanup_errors or not self.passed:
            retain_fixture(self.root, bool(cleanup_errors))
            print('SERVICE_CRASH_RETAINED', self.root, json.dumps(cleanup_errors), flush=True)
        else:
            temporary = Path(tempfile.gettempdir()).resolve()
            if self.root == temporary or not self.root.is_relative_to(temporary):
                raise RuntimeError('Refusing cleanup outside temporary test root')
            shutil.rmtree(self.root)
        if cleanup_errors:
            raise RuntimeError('Failed to reap/close owned child; fixture retained: ' + '; '.join(cleanup_errors))

    def launch(self, mode, ident, index, nonce, *, optimized=False):
        probe = Probe(self.root, mode, ident, index, nonce, optimized=optimized)
        self.probes.append(probe)
        return probe.start()

    def lock_check(self, expected_available):
        descriptor = os.open(self.root / '.local-service.lock', os.O_RDWR | os.O_NOFOLLOW)
        try:
            identity = (os.fstat(descriptor).st_dev, os.fstat(descriptor).st_ino)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                available = True
            except BlockingIOError:
                available = False
            self.assertEqual(available, expected_available)
            return identity
        finally:
            os.close(descriptor)

    def assert_citations(self, store, token, document):
        citations = search(store, token, [document])['citations']
        self.assertTrue(citations)
        for citation in citations:
            self.assertEqual(citation['document_id'], document)
            self.assertIn(citation['quote'], store.page(document, citation['page_number'])['text'])

    def assert_integrity(self, store, queue):
        for database in (store.db, queue.db):
            with connect(database) as connection:
                self.assertEqual(connection.execute('PRAGMA integrity_check').fetchall()[0][0], 'ok')
                self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def exercise(self, mode):
        nonce, ident = uuid4().hex, uuid4().hex
        (self.root / '.service-crash-fixture').write_text(nonce, encoding='ascii')
        store = Store(self.root)
        store.initialize()
        first = store.ingest(pdf_bytes(['ZXOLD731 baseline synthetic repair']), 'baseline.pdf')['document_id']
        rebuild(store)
        baseline = status(store)['index_id']
        second = store.ingest(pdf_bytes(['ZXNEW924 new synthetic repair']), 'new.pdf')['document_id']
        hashes = {doc: hashlib.sha256((store.originals / (doc + '.pdf')).read_bytes()).hexdigest() for doc in (first, second)}
        queue = JobQueue(self.root)
        queue.initialize()
        accepted = queue.enqueue([second], request_id=ident)
        self.assertEqual((accepted['state'], accepted['attempts'], accepted['origin']), ('queued', 0, 'http'))
        evidence = {'mode': mode, 'job_id': ident, 'baseline_index': baseline, 'source_sha256': hashes,
                    'events': [], 'passed': False}
        self.evidence = evidence
        EVIDENCE.append(evidence)
        crash = self.launch(mode, ident, baseline, nonce)
        try:
            frame = crash.event('boundary')
            evidence['events'].append(frame)
            self.assertEqual((frame['state'], frame['attempts'], frame['result'], frame['guard_attempts']), ('running', 1, None, 0))
            self.assertEqual(queue.get(ident)['state'], 'running')
            self.assertIsNone(crash.process.poll())
            lock_identity = self.lock_check(False)
            evidence['lock_held_at_boundary'] = True
            evidence['kill_returncode'] = crash.kill()
            self.assertEqual(evidence['kill_returncode'], -signal.SIGKILL)
            self.assertEqual(self.lock_check(True), lock_identity)
            evidence['lock_released_after_kill'] = True
            unconfirmed = queue.get(ident)
            self.assertEqual((unconfirmed['state'], unconfirmed['attempts'], unconfirmed['result']), ('running', 1, None))
            committed = status(store)['index_id']
            evidence['after_kill_index'] = committed
            self.assert_citations(store, 'ZXOLD731', first)
            if mode == 'before_commit':
                self.assertEqual(committed, baseline)
                self.assertNotEqual(frame['candidate_index'], baseline)
                self.assertFalse(store.get(second)['queryable'])
                self.assertEqual(search(store, 'ZXNEW924')['citations'], [])
            else:
                self.assertEqual(committed, frame['candidate_index'])
                self.assertNotEqual(committed, baseline)
                self.assertTrue(store.get(second)['queryable'])
                self.assert_citations(store, 'ZXNEW924', second)
            for document, original_hash in hashes.items():
                self.assertEqual(hashlib.sha256((store.originals / (document + '.pdf')).read_bytes()).hexdigest(), original_hash)
            evidence['originals_unchanged_after_kill'] = True
            self.assert_integrity(store, queue)
            recovery = self.launch('recover', ident, committed, nonce)
            for event, sequence in [('recovered', 0), ('checked', None), ('checked', None), ('replayed', None)]:
                if sequence is None:
                    sequence = recovery.send('REPLAY' if event == 'replayed' else 'CHECK')
                observed = recovery.event(event, sequence)
                evidence['events'].append(observed)
                record = observed['job']
                self.assertEqual((record['state'], record['attempts'], record['error_code'], record['result']), ('interrupted', 1, 'WORKER_INTERRUPTED', None))
                self.assertEqual(observed['index_id'], committed)
                self.assertEqual((observed['executions'], observed['unexpected'], observed['guard_attempts']), (0, False, 0))
                self.assertEqual(observed['requested_epoch'], sequence)
                self.assertGreaterEqual(observed['completed_epoch'], observed['requested_epoch'])
                with connect(queue.db) as connection:
                    self.assertIsNone(connection.execute('SELECT claim_token FROM jobs WHERE job_id=?', (ident,)).fetchone()[0])
            self.assertEqual(self.lock_check(False), lock_identity)
            retried = recovery.event('retried', recovery.send('RETRY'))
            evidence['events'].append(retried)
            done = retried['job']
            self.assertEqual((done['job_id'], done['state'], done['attempts']), (ident, 'succeeded', 2))
            self.assertEqual((retried['executions'], retried['unexpected'], retried['guard_attempts']), (1, False, 0))
            self.assertEqual(done['result']['index_id'], retried['index_id'])
            self.assertEqual(status(store)['index_id'], retried['index_id'])
            self.assertNotEqual(retried['index_id'], committed)
            for token, doc in [('ZXOLD731', first), ('ZXNEW924', second)]:
                self.assert_citations(store, token, doc)
                self.assertEqual(hashlib.sha256((store.originals / (doc + '.pdf')).read_bytes()).hexdigest(), hashes[doc])
            self.assert_integrity(store, queue)
            stopped = recovery.event('stopped', recovery.send('STOP'))
            evidence['events'].append(stopped)
            self.assertFalse(stopped['thread_alive'])
            self.assertEqual((stopped['worker']['state'], stopped['guard_attempts']), ('stopped', 0))
            self.assertEqual(recovery.process.wait(timeout=5), 0)
            self.assertEqual(self.lock_check(True), lock_identity)
            evidence.update(passed=True, after_retry_index=retried['index_id'], originals_unchanged=True,
                            source_citations_valid=True, integrity='ok', lock_released_after_stop=True)
            self.passed = True
        finally:
            evidence['processes'] = [{'mode': p.mode, 'returncode': p.process.poll() if p.process else None,
                                      'frames': p.events, 'stderr': p.errors.decode(errors='replace')} for p in self.probes]
            print('SERVICE_CRASH_CASE', json.dumps(evidence, sort_keys=True), flush=True)

    def test_sigkill_before_commit_preserves_prior_index(self):
        self.exercise('before_commit')

    def test_sigkill_after_commit_keeps_index_without_success_receipt(self):
        self.exercise('after_commit_before_receipt')

    def test_optimized_child_rejects_fixture_outside_tmpdir(self):
        # -O must not erase target validation. Point at the parent itself, never
        # at real application data; validation happens before any Store opens.
        nonce, ident, index = uuid4().hex, uuid4().hex, uuid4().hex
        probe = Probe(self.root.parent, 'recover', ident, index, nonce, optimized=True, temporary_root=self.root.parent)
        self.probes.append(probe)
        # This rejection child exits before starting a worker or a watchdog.
        probe.start()
        code = probe.process.wait(timeout=10)
        probe.close()
        self.assertNotEqual(code, 0)
        self.assertIn(b'Fixture outside isolated TMPDIR', probe.errors)
        self.assertFalse((self.root.parent / 'knowledge.sqlite3').exists())
        EVIDENCE.append({'mode': 'optimized_input_guard', 'passed': True, 'returncode': code,
                         'diagnostic': 'Fixture outside isolated TMPDIR'})
        self.passed = True

    def test_retention_marker_is_bounded_and_owned(self):
        fixture = self.root / 'synthetic-child-store'
        fixture.mkdir()
        with patch('tempfile.gettempdir', return_value=str(self.root)):
            retain_fixture(fixture, True)
            marker = self.root / '.retain-for-inspection'
            encoded = marker.read_bytes()
            self.assertLessEqual(len(encoded), FRAME_LIMIT)
            self.assertEqual(json.loads(encoded), {'version': 1, 'code': 'SERVICE_CRASH_CLEANUP_FAILED', 'fixture': str(fixture)})
            retain_fixture(fixture, False)
            self.assertEqual(marker.read_bytes(), encoded)
            with self.assertRaisesRegex(RuntimeError, 'owned temporary descendant'):
                retain_fixture(self.root.parent, True)
        EVIDENCE.append({'mode': 'retention_marker', 'passed': True, 'bounded': True, 'outside_root_rejected': True})
        self.passed = True


def main():
    """Standalone targeted runner with the same isolation as the offline suite."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    sandbox = Path(tempfile.mkdtemp(prefix='rag-service-crash-suite-')).resolve()
    os.environ['TMPDIR'] = str(sandbox)
    tempfile.tempdir = str(sandbox)
    from tests.sqlite_isolation import install_sqlite_guard
    install_sqlite_guard(sandbox)
    attempts = []

    def guard(event, values):
        if event.startswith('socket.'):
            attempts.append(event)
            raise RuntimeError('No network in service crash tests')
        if event == 'subprocess.Popen':
            command = values[1]
            valid = isinstance(command, (list, tuple)) and len(command) in (9, 10) and command[:3] == [sys.executable, '-B', '-u']
            tail = command[4:] if valid and command[3] == '-O' else command[3:] if valid else []
            valid = valid and len(tail) == 6 and tail[0] == str(PROBE) and tail[1] in ('before_commit', 'after_commit_before_receipt', 'recover')
            valid = valid and Path(tail[2]).resolve().is_relative_to(sandbox)
            if not valid:
                attempts.append(event)
                raise RuntimeError('Only the dedicated crash probe may start')
    sys.addaudithook(guard)
    started = datetime.now(timezone.utc).isoformat()
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(ServiceWorkerCrashTests))
    alive = [p for p in LIVE_PROBES if p.process is not None and p.process.poll() is None]
    retained = os.path.lexists(sandbox / '.retain-for-inspection')
    receipt = {'started_at': started, 'finished_at': datetime.now(timezone.utc).isoformat(),
               'tests': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors),
               'skipped': len(result.skipped), 'guard_attempts': attempts, 'owned_children_alive': len(alive),
               'retention_marker': retained,
               'cases': EVIDENCE, 'passed': result.wasSuccessful() and not attempts and not alive and not result.skipped and not retained}
    if args.report:
        args.report.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    print('SERVICE_CRASH_RECEIPT', json.dumps(receipt, sort_keys=True), flush=True)
    if receipt['passed']:
        shutil.rmtree(sandbox)
    else:
        print('SERVICE_CRASH_SUITE_RETAINED', sandbox, flush=True)
    return 0 if receipt['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
