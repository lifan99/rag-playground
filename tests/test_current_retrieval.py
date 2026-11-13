"""Metric checks and actual synthetic exports; no model or user corpus."""
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4
from evaluation.current_retrieval import span_coverage, summarize

PROBE = Path(__file__).with_name('current_retrieval_export_probe.py')
CHILD_GUARD_SUMMARIES = []
CHILD_COUNT = 0


class CurrentRetrievalMetricsTests(unittest.TestCase):
    def test_union_counts_overlap_once_and_requires_each_fact(self):
        gold = [{'page_number': 1, 'start': 10, 'end': 20},
                {'page_number': 2, 'start': 0, 'end': 10}]
        spans = [{'page_number': 1, 'start_offset': 8, 'end_offset': 16},
                 {'page_number': 1, 'start_offset': 13, 'end_offset': 19},
                 {'page_number': 2, 'start_offset': 0, 'end_offset': 5}]
        result = span_coverage(spans, gold)
        self.assertEqual(result['per_required_span'], [0.9, 0.5])
        self.assertEqual(result['mean_character_coverage'], 0.7)
        self.assertFalse(result['all_required'])
        spans.extend([{'page_number': 1, 'start_offset': 19, 'end_offset': 21},
                      {'page_number': 2, 'start_offset': 5, 'end_offset': 10}])
        self.assertTrue(span_coverage(spans, gold)['all_required'])

    def test_page_scope_empty_evidence_and_unanswerable_are_distinct(self):
        gold = [{'page_number': 1, 'start': 0, 'end': 10}]
        wrong_page = [{'page_number': 2, 'start_offset': 0, 'end_offset': 10}]
        self.assertEqual(span_coverage(wrong_page, gold)['mean_character_coverage'], 0)
        self.assertEqual(span_coverage([], gold)['mean_character_coverage'], 0)
        self.assertIsNone(span_coverage(wrong_page, []))

    def test_partial_run_keeps_denominator_and_does_not_average_success_subset(self):
        questions = [{'answerable': True}, {'answerable': True}, {'answerable': False}]
        records = [{'splitter': 'fixed', 'mode': 'dense', 'status': 'ok', 'latency_ms': 4,
                    'validation_status': 'passed', 'trace': {'status': 'completed'},
                    'returned_quote': {'mean_character_coverage': 1, 'all_required': True}}]
        # Neither a failed row with partial metrics nor an unverified apparent
        # success may fill the denominator or contribute a successful score.
        records.extend([dict(records[0], status='failed'), dict(records[0], validation_status='failed')])
        result = summarize(records, questions, 'fixed', 'dense')
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual((result['planned'], result['answerable_denominator'], result['answerable_scored']), (3, 2, 1))
        self.assertEqual(result['ok'], 1)
        self.assertIsNone(result['mean_returned_quote_coverage'])
        self.assertIsNone(result['no_answer_false_evidence'])


class CurrentRetrievalExportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rag-export-contract-'))
        info = self.root.lstat()
        self.identity = info.st_dev, info.st_ino
        self.child = None
        self.addCleanup(self.cleanup)

    def cleanup(self):
        child = self.child
        try:
            if child is not None:
                process, pidfd = child['process'], child['pidfd']
                confirmed = False
                try:
                    if process is None:
                        if child['attempted']:
                            raise RuntimeError('Export child launch result unknown')
                        confirmed = True
                    else:
                        if process.poll() is None:
                            if pidfd is None:
                                process.wait(timeout=40)  # fixed child watchdog; no numeric PID signal
                            else:
                                try:
                                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                                except ProcessLookupError:
                                    pass
                                process.wait(timeout=5)
                        process.wait(timeout=1)
                        confirmed = True
                finally:
                    try:
                        path = self.root / 'guard.json'
                        guard = json.loads(path.read_text()) if path.exists() else {}
                        if guard and (guard.get('version'), guard.get('nonce'), guard.get('scenario'), guard.get('exit_code')) != (
                                1, child['nonce'], child['scenario'], process.poll() if process else None):
                            raise RuntimeError('Export child guard identity mismatch')
                        summary = {'scenario': child['scenario'], 'exit_confirmed': confirmed,
                                   'network_attempts': guard.get('network_attempts'),
                                   'source_violations': guard.get('source_violations'),
                                   'guard_scope': guard.get('guard_scope'),
                                   'returncode': process.poll() if process else None}
                        CHILD_GUARD_SUMMARIES.append(summary)
                        print('RETRIEVAL_EXPORT_CHILD_SUMMARY ' + json.dumps(summary, sort_keys=True), flush=True)
                    finally:
                        if confirmed:
                            if process is not None:
                                process.stdout.close()
                                process.stderr.close()
                            if pidfd is not None:
                                os.close(pidfd)
            info = self.root.lstat()
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != self.identity:
                raise RuntimeError('Export fixture identity changed')
            outer = Path(tempfile.gettempdir()).resolve(strict=True)
            if self.root == outer or not self.root.resolve(strict=True).is_relative_to(outer):
                raise RuntimeError('Export fixture outside owned temporary root')
            shutil.rmtree(self.root)
        except BaseException:
            marker = Path(tempfile.gettempdir()) / '.retain-for-inspection'
            try:
                descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, 'w') as output:
                    json.dump({'version': 1, 'code': 'EXPORT_CHILD_COMPLETION_UNKNOWN', 'fixture': str(self.root)}, output)
                    output.write('\n')
            raise

    def exported(self, scenario):
        global CHILD_COUNT
        nonce = uuid4().hex
        (self.root / '.export-probe').write_text(nonce)
        self.child = {'attempted': False, 'process': None, 'pidfd': None, 'nonce': nonce, 'scenario': scenario}
        CHILD_COUNT += 1
        self.child['attempted'] = True
        process = subprocess.Popen([sys.executable, '-B', '-u', str(PROBE), str(self.root), scenario, nonce],
                                   cwd=PROBE.parents[1], env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, bufsize=0)
        self.child['process'] = process
        self.child['pidfd'] = os.pidfd_open(process.pid)
        outputs = {'stdout': bytearray(), 'stderr': bytearray()}
        with selectors.DefaultSelector() as selector:
            for stream, label in ((process.stdout, 'stdout'), (process.stderr, 'stderr')):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, label)
            deadline = time.monotonic() + 30
            while process.poll() is None or selector.get_map():
                if time.monotonic() >= deadline:
                    raise RuntimeError('Export child deadline exceeded')
                for key, _ in selector.select(.1):
                    data = os.read(key.fileobj.fileno(), 4096)
                    if not data:
                        selector.unregister(key.fileobj)
                    else:
                        outputs[key.data].extend(data)
                        if len(outputs[key.data]) > 16384:
                            raise RuntimeError('Export child output exceeded bound')
        self.assertEqual(process.wait(timeout=1), 0 if scenario == 'success' else 1,
                         outputs['stderr'].decode(errors='replace'))
        guard = json.loads((self.root / 'guard.json').read_text())
        self.assertEqual((guard['network_attempts'], guard['source_violations']), (0, 0))
        expected_questions = 3 if scenario == 'success' else 7
        self.assertEqual(guard['actual_search_calls'], 6 * expected_questions)
        report_path = self.root / 'export/report.json'
        self.assertLess(report_path.stat().st_size, 1024 * 1024)
        encoded = report_path.read_text()
        self.assertNotIn('PRIVATE_EXPORT_EXCEPTION_628491', encoded)
        self.assertNotIn(b'PRIVATE_EXPORT_EXCEPTION_628491', outputs['stderr'])
        report = json.loads(encoded)
        self.assertEqual(report['schema'], 'current-public-retrieval/2')
        self.assertEqual(report['trace_status_scope'], 'retrieval_call')
        self.assertEqual(report['network_attempts'], [])
        self.assertTrue(report['actual_pdf_parse_verified'])
        self.assertFalse(report['live_generation'])
        self.assertEqual(len(report['records']), 6 * expected_questions)
        self.assertTrue(all(row['status'] in ('ok', 'failed') and row['trace']['status'] in ('completed', 'failed')
                            for row in report['records']))
        return report

    def test_actual_main_exports_success_insufficient_and_early_clarification_as_terminal(self):
        report = self.exported('success')
        self.assertEqual(report['status'], 'complete')
        for row in report['records']:
            self.assertEqual((row['status'], row['validation_status'], row['trace']['status']), ('ok', 'passed', 'completed'))
            self.assertIsNone(row['error_stage'])
            self.assertIsNone(row['error_code'])
            self.assertNotIn('unverified_result', row)
            if row['question_id'] == 'clarification':
                self.assertEqual(row['outcome'], 'needs_clarification')
                self.assertEqual((row['citations'], row['provided_spans'], row['trace']['candidates']), ([], [], []))
                self.assertFalse(row['index_snapshot_validated'])
                self.assertNotIn('index_id', row['trace'])
            else:
                self.assertTrue(row['index_snapshot_validated'])
                if row['question_id'] == 'insufficient' and row['mode'] == 'lexical':
                    self.assertEqual(row['outcome'], 'insufficient_evidence')
                    self.assertEqual(row['citations'], [])
                elif row['question_id'] == 'evidence':
                    self.assertEqual(row['outcome'], 'evidence_found')
                    self.assertTrue(row['citations'])
                    self.assertEqual(row['returned_quote']['mean_character_coverage'], 1)
        for summary in report['summaries']:
            self.assertEqual((summary['status'], summary['planned'], summary['ok']), ('complete', 3, 3))
            self.assertEqual((summary['answerable_denominator'], summary['answerable_scored']), (1, 1))

    def test_actual_main_preserves_partial_trace_and_excludes_every_failed_stage_from_scores(self):
        report = self.exported('failures')
        self.assertEqual(report['status'], 'incomplete')
        expected = {'searchfail': ('search', 'not_run', 'failed', 'SYNTHETIC_SEARCH_FAILURE'),
                    'sourcefail': ('source_validation', 'failed', 'completed', 'ValueError'),
                    'citationfail': ('citation_validation', 'failed', 'completed', 'ValueError'),
                    'scoringfail': ('scoring', 'passed', 'completed', 'ValueError')}
        for row in report['records']:
            if row['question_id'] not in expected:
                self.assertEqual(row['status'], 'ok')
                continue
            stage, validation, terminal, code = expected[row['question_id']]
            self.assertEqual((row['status'], row['error_stage'], row['validation_status'], row['trace']['status'], row['error_code']),
                             ('failed', stage, validation, terminal, code))
            self.assertTrue(row['trace']['candidates'])
            self.assertIn('index_id', row['trace'])
            self.assertIn('config', row['trace'])
            self.assertEqual(set(row['unverified_result']), {'answer', 'provided_spans'})
            self.assertTrue(row['unverified_result']['provided_spans'])
            for key in ('returned_quote', 'candidate_union', 'no_answer_false_evidence'):
                self.assertIsNone(row[key])
            for key in ('outcome', 'citations', 'provided_spans'):
                self.assertNotIn(key, row)
            if stage == 'search':
                self.assertIsNone(row['unverified_result']['answer'])
                self.assertEqual(row['trace']['error_code'], code)
            else:
                self.assertIsNotNone(row['unverified_result']['answer'])
                self.assertIsNone(row['trace']['error_code'])
        for summary in report['summaries']:
            self.assertEqual((summary['status'], summary['planned'], summary['ok']), ('incomplete', 7, 3))
            self.assertEqual((summary['answerable_denominator'], summary['answerable_scored']), (5, 1))
            for key in ('mean_returned_quote_coverage', 'all_required', 'no_answer_false_evidence', 'median_query_ms'):
                self.assertIsNone(summary[key])
