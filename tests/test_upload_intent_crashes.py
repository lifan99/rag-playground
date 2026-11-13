"""External SIGKILL evidence at the knowledge/jobs outbox commit boundaries."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import unittest
from uuid import uuid4

from rag_app.documents.records import Store
from rag_app.jobs import JobQueue
from rag_app.retrieval.index import status
from rag_app.upload_intents import UploadIntents, index_job_id
from tests import test_service_jobs_crash as harness
from tests.fixtures import pdf_bytes

PROBE = Path(__file__).with_name('upload_intent_crash_probe.py').resolve()
EVIDENCE = []


class UploadIntentCrashTests(unittest.TestCase):
    # Reuse the audited pidfd, bounded-pipe, kill/reap-before-delete and outer
    # retention-marker ownership implementation from the worker crash suite.
    setUpClass = classmethod(harness.ServiceWorkerCrashTests.setUpClass.__func__)
    setUp = harness.ServiceWorkerCrashTests.setUp
    cleanup = harness.ServiceWorkerCrashTests.cleanup
    lock_check = harness.ServiceWorkerCrashTests.lock_check
    assert_integrity = harness.ServiceWorkerCrashTests.assert_integrity
    assert_citations = harness.ServiceWorkerCrashTests.assert_citations

    def launch(self, mode, job, request, nonce, *, optimized=False, invalid_root=False):
        root = self.root.parent if invalid_root else self.root
        probe = harness.Probe(root, mode, job, request, nonce, optimized=optimized, temporary_root=self.root.parent)
        probe.command = [str(PROBE) if part == str(harness.PROBE) else part for part in probe.command]
        self.probes.append(probe)
        return probe.start()

    def exercise(self, mode):
        request, nonce = uuid4().hex, uuid4().hex
        job = index_job_id(request)
        (self.root / '.service-crash-fixture').write_text(nonce, encoding='ascii')
        store = Store(self.root)
        store.initialize()
        baseline = status(store)['index_id']
        queue, intents = JobQueue(self.root), UploadIntents(store)
        original_hash = hashlib.sha256(pdf_bytes(['ZXDUR518 synthetic durable upload'])).hexdigest()
        evidence = {'mode': mode, 'request_id': request, 'job_id': job, 'events': [], 'passed': False}
        self.evidence = evidence
        EVIDENCE.append(evidence)
        crash = self.launch(mode, job, request, nonce)
        try:
            boundary = crash.event('boundary')
            evidence['events'].append(boundary)
            document = boundary['receipt']['document_id']
            self.assertEqual((boundary['document_status'], boundary['pages'], boundary['guard_attempts']), ('parsed', 1, 0))
            self.assertEqual(boundary['receipt']['request_id'], request)
            self.assertIsNone(crash.process.poll())
            lock_identity = self.lock_check(False)
            evidence['lock_held_at_boundary'] = True
            evidence['kill_returncode'] = crash.kill()
            self.assertEqual(evidence['kill_returncode'], -signal.SIGKILL)
            self.assertEqual(self.lock_check(True), lock_identity)
            evidence['lock_released_after_kill'] = True
            after = intents.get(request)
            missing = mode == 'before_publication'
            self.assertEqual(after['state'], 'pending' if missing else 'publishing')
            self.assertEqual(len(queue.list()), 0 if missing else 1)
            if missing:
                self.assertIsNone(after['job'])
            else:
                self.assertEqual((after['job']['job_id'], after['job']['state'], after['job']['attempts']), (job, 'queued', 0))
            self.assertEqual(store.get(document)['status'], 'parsed')
            self.assertEqual(status(store)['index_id'], baseline)
            self.assertEqual(hashlib.sha256((store.originals / (document + '.pdf')).read_bytes()).hexdigest(), original_hash)
            self.assert_integrity(store, queue)

            recovery = self.launch('recover_missing' if missing else 'recover_queued', job, request, nonce)
            final = None
            for event, action in [('recovered', None), ('checked', 'CHECK'), ('replayed', 'REPLAY'), ('checked', 'CHECK')]:
                sequence = 0 if action is None else recovery.send(action)
                observed = recovery.event(event, sequence)
                evidence['events'].append(observed)
                receipt = observed['receipt']
                self.assertEqual((receipt['request_id'], receipt['document_id'], receipt['job_id']), (request, document, job))
                self.assertEqual((observed['unexpected'], observed['enqueues'], observed['guard_attempts']), (False, 0, 0))
                self.assertGreaterEqual(observed['completed_epoch'], observed['requested_epoch'])
                if missing:
                    self.assertEqual((receipt['state'], receipt['dispatch_state']), ('dispatch_uncertain', 'uncertain'))
                    self.assertEqual((observed['job_count'], observed['executions'], observed['index_id']), (0, 0, baseline))
                    self.assertIsNone(receipt['job'])
                else:
                    self.assertEqual((receipt['dispatch_state'], receipt['job']['state'], receipt['job']['attempts']), ('accepted', 'succeeded', 1))
                    self.assertEqual((observed['job_count'], observed['executions']), (1, 1))
                    final = observed
            self.assertEqual(self.lock_check(False), lock_identity)
            if missing:
                final = recovery.event('dispatched', recovery.send('DISPATCH'))
                evidence['events'].append(final)
                self.assertEqual(final['enqueues'], 1)
            done = final['receipt']['job']
            self.assertEqual((done['job_id'], done['state'], done['attempts'], done['origin']), (job, 'succeeded', 1, 'http'))
            self.assertEqual((final['executions'], final['job_count'], final['unexpected'], final['guard_attempts']), (1, 1, False, 0))
            self.assertEqual(done['result']['index_id'], final['index_id'])
            self.assertEqual(status(store)['index_id'], final['index_id'])
            self.assert_citations(store, 'ZXDUR518', document)
            self.assertEqual(hashlib.sha256((store.originals / (document + '.pdf')).read_bytes()).hexdigest(), original_hash)
            self.assert_integrity(store, queue)
            stopped = recovery.event('stopped', recovery.send('STOP'))
            evidence['events'].append(stopped)
            self.assertFalse(stopped['thread_alive'])
            self.assertEqual((stopped['worker']['state'], stopped['guard_attempts']), ('stopped', 0))
            self.assertEqual(recovery.process.wait(timeout=5), 0)
            self.assertEqual(self.lock_check(True), lock_identity)
            evidence.update(passed=True, source_sha256=original_hash, original_unchanged=True,
                            source_citations_valid=True, integrity='ok', lock_released_after_stop=True)
            self.passed = True
        finally:
            evidence['processes'] = [{'mode': p.mode, 'returncode': p.process.poll() if p.process else None,
                                     'frames': p.events, 'stderr': p.errors.decode(errors='replace')} for p in self.probes]
            print('UPLOAD_CRASH_CASE', json.dumps(evidence, sort_keys=True), flush=True)

    def test_sigkill_after_parse_commit_needs_confirmed_dispatch(self):
        self.exercise('before_publication')

    def test_sigkill_after_enqueue_commit_recovers_original_queued_job(self):
        self.exercise('after_enqueue')

    def test_optimized_child_rejects_fixture_outside_tmpdir(self):
        request, nonce = uuid4().hex, uuid4().hex
        probe = self.launch('recover_missing', index_job_id(request), request, nonce, optimized=True, invalid_root=True)
        code = probe.process.wait(timeout=10)
        probe.close()
        self.assertNotEqual(code, 0)
        self.assertIn(b'Fixture outside isolated TMPDIR', probe.errors)
        self.assertFalse((self.root.parent / 'knowledge.sqlite3').exists())
        EVIDENCE.append({'mode': 'optimized_input_guard', 'passed': True, 'returncode': code,
                         'diagnostic': 'Fixture outside isolated TMPDIR'})
        self.passed = True


def main():
    """Standalone targeted execution with guarded SQLite, network and children."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    sandbox = Path(tempfile.mkdtemp(prefix='rag-upload-crash-suite-')).resolve()
    os.environ['TMPDIR'], tempfile.tempdir = str(sandbox), str(sandbox)
    from tests.sqlite_isolation import install_sqlite_guard
    install_sqlite_guard(sandbox)
    attempts = []

    def guard(event, values):
        if event.startswith('socket.'):
            attempts.append(event)
            raise RuntimeError('No network in upload crash tests')
        if event == 'subprocess.Popen':
            command = values[1]
            valid = isinstance(command, (list, tuple)) and len(command) in (9, 10) and command[:3] == [sys.executable, '-B', '-u']
            tail = command[4:] if valid and command[3] == '-O' else command[3:] if valid else []
            valid = valid and len(tail) == 6 and tail[0] == str(PROBE) and tail[1] in (
                'before_publication', 'after_enqueue', 'recover_missing', 'recover_queued')
            valid = valid and Path(tail[2]).resolve().is_relative_to(sandbox)
            if not valid:
                attempts.append(event)
                raise RuntimeError('Only the dedicated upload crash probe may start')
    sys.addaudithook(guard)
    started = datetime.now(timezone.utc).isoformat()
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(UploadIntentCrashTests))
    alive = [p for p in harness.LIVE_PROBES if p.process is not None and p.process.poll() is None]
    retained = os.path.lexists(sandbox / '.retain-for-inspection')
    receipt = {'started_at': started, 'finished_at': datetime.now(timezone.utc).isoformat(),
               'tests': result.testsRun, 'failures': len(result.failures), 'errors': len(result.errors),
               'skipped': len(result.skipped), 'guard_attempts': attempts, 'owned_children_alive': len(alive),
               'retention_marker': retained, 'cases': EVIDENCE,
               'passed': result.wasSuccessful() and not attempts and not alive and not result.skipped and not retained}
    if args.report:
        args.report.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    print('UPLOAD_CRASH_RECEIPT', json.dumps(receipt, sort_keys=True), flush=True)
    if receipt['passed']:
        shutil.rmtree(sandbox)
    else:
        print('UPLOAD_CRASH_SUITE_RETAINED', sandbox, flush=True)
    return 0 if receipt['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
