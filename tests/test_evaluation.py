from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Diagnostic metric/input contracts; no model and no real corpus."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from evaluation.fixture import load_fixture, FixtureError
from evaluation.metrics import score_ranking, covered, evaluate, validate_run
from evaluation.run import execute
from rag_app.errors import ServiceError
from tests.evaluation_fixture import build_evaluation_fixture

def manual_fixture():

    def span(start, end):
        return {'source_id': 's', 'revision_id': 'r', 'page_number': 1, 'page_sha256': 'h', 'start': start, 'end': end}
    catalog = {'X': span(50, 60), 'A': span(0, 10), 'B': span(20, 30), 'C': span(0, 10)}
    groups = [{'group_id': 'G1', 'alternatives': [span(1, 9)]}, {'group_id': 'G2', 'alternatives': [span(21, 29)]}]
    return (catalog, groups)

class MetricBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='rag-metric-contract-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = build_evaluation_fixture(self.root / 'fixture')

    def test_generated_fixture_is_deterministic_and_source_spans_are_valid(self):
        other = build_evaluation_fixture(self.root / 'second')
        self.assertEqual({p.name: p.read_bytes() for p in self.fixture.iterdir()},
                         {p.name: p.read_bytes() for p in other.iterdir()})
        checked = load_fixture(self.fixture)
        self.assertEqual(checked['manifest']['fixture_origin'], 'generated_invented_text_not_public_benchmark')
        self.assertEqual(len(checked['documents']), 3)
        self.assertEqual({q['scope_source_ids'][0] for q in checked['questions'] if q['scope_source_ids']},
                         set(checked['documents']))
        self.assertTrue(any(c['page_number'] == 2 for c in checked['chunks'].values()))

    def test_manual_two_fact_groups_and_alternatives(self):
        catalog, groups = manual_fixture()
        for k, coverage, all_required in [(2, 0.5, 0), (3, 1.0, 1)]:
            actual = score_ranking(['X', 'A', 'B', 'C'], ['A', 'B', 'C'], groups, catalog, k, 'reference')
            self.assertEqual((actual['hit_rate'], actual['rr'], actual['needed_span_coverage'], actual['all_required']), (1.0, 0.5, coverage, all_required))
            self.assertEqual(actual['score_origin'], 'reference_not_llamaindex')

    def test_legal_empty_result_is_project_rule_without_calling_library(self):
        catalog, groups = manual_fixture()
        actual = score_ranking([], ['A'], groups, catalog, 5, 'llamaindex')
        self.assertEqual((actual['hit_rate'], actual['rr'], actual['needed_span_coverage'], actual['all_required']), (0, 0, 0, 0))
        self.assertEqual(actual['score_origin'], 'project_empty_result_rule')

    def test_bad_k_gold_duplicate_and_unknown_ids_fail_before_truncation(self):
        catalog, groups = manual_fixture()
        for ids, gold, k in [(['X', 'X'], ['A'], 1), (['X', 'unknown'], ['A'], 1), (['X'], [], 5), (['X'], ['A', 'A'], 5), (['X'], ['unknown'], 5), (['X'], ['A'], 0), (['X'], ['A'], -1), (['X'], ['A'], True)]:
            with self.subTest(ids=ids, gold=gold, k=k), self.assertRaises(FixtureError):
                score_ranking(ids, gold, groups, catalog, k, 'reference')

    def test_coverage_uses_interval_union_and_exact_revision(self):
        catalog, groups = manual_fixture()
        span = groups[0]['alternatives'][0]
        first = {**catalog['A'], 'end': 5}
        second = {**catalog['A'], 'start': 5}
        self.assertTrue(covered(span, [first, second]))
        self.assertFalse(covered(span, [first, {**second, 'start': 6}]))
        self.assertFalse(covered(span, [{**catalog['A'], 'revision_id': 'different'}]))

    def test_frozen_fixture_labels_are_complete_and_multifact_questions_exist(self):
        fixture = load_fixture(self.fixture)
        self.assertEqual(len(fixture['questions']), 16)
        self.assertEqual(sum((q['expected_kind'] == 'answerable' for q in fixture['questions'])), 12)
        for ident in ['W01', 'W03']:
            self.assertGreaterEqual(len(next((q for q in fixture['questions'] if q['question_id'] == ident))['required_groups']), 2)

    def test_bad_fixture_hash_span_qrels_and_question_set_are_not_zero_scores(self):
        for change in ['hash', 'span', 'qrels', 'question']:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / 'fixture'
                shutil.copytree(self.fixture, root)
                if change == 'hash':
                    with (root / 'transaction.pdf').open('ab') as stream:
                        stream.write(b'synthetic corruption')
                else:
                    questions = json.loads((root / 'questions.json').read_text())
                    if change == 'span':
                        questions[0]['required_groups'][0]['alternatives'][0]['start'] += 1
                    if change == 'qrels':
                        questions[0]['relevant_chunk_uids'] = []
                    if change == 'question':
                        questions.pop()
                    (root / 'questions.json').write_text(json.dumps(questions))
                    manifest = json.loads((root / 'manifest.json').read_text())
                    manifest['files']['questions.json'] = sha256((root / 'questions.json').read_bytes()).hexdigest()
                    (root / 'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaises((FixtureError, ValueError)):
                    load_fixture(root)

class RunBoundaryTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='rag-diagnostic-contract-')
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.run_dir = cls.root / 'run'
        cls.fixture = build_evaluation_fixture(cls.root / 'fixture')
        cls.result = execute(cls.fixture, cls.run_dir)
        if cls.result['status'] != 'completed':
            raise AssertionError(cls.result)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_complete_run_has_actual_queries_candidates_and_no_generated_scores(self):
        run, fixture, questions = validate_run(self.run_dir)
        self.assertEqual((run['planned'], run['attempted'], run['ok'], run['failed']), (16, 16, 16, 0))
        self.assertIsNone(run['generation'])
        self.assertEqual(run['network_attempts'], [])
        self.assertEqual([q['query'] for q in questions], [q['query'] for q in fixture['questions']])
        summary = evaluate(self.run_dir, 'reference')
        self.assertEqual(summary['answerable_denominator'], 12)
        self.assertEqual(summary['outcome_checks_passed'], 4)
        self.assertIsNone(summary['generated_answer_scores'])
        with self.assertRaises(FixtureError):
            evaluate(self.run_dir, 'reference')

    def test_missing_question_invalid_trace_and_unknown_uid_are_rejected(self):
        for case in ['missing', 'trace', 'unknown', 'duplicate', 'missing_hashes']:
            with self.subTest(case=case):
                root = self.root / case
                shutil.copytree(self.run_dir, root)
                rows = [json.loads(line) for line in (root / 'questions.jsonl').read_text().splitlines()]
                if case == 'missing':
                    rows.pop()
                if case == 'trace':
                    rows[0]['retrieval_status'] = 'failed'
                if case == 'unknown':
                    rows[0]['candidate_uids'].append('unknown')
                if case == 'duplicate':
                    rows[0]['candidate_uids'].append(rows[0]['candidate_uids'][0])
                (root / 'questions.jsonl').write_text(''.join((json.dumps(q) + '\n' for q in rows)))
                run = json.loads((root / 'run.json').read_text())
                run['output_hashes']['questions.jsonl'] = sha256((root / 'questions.jsonl').read_bytes()).hexdigest()
                if case == 'missing_hashes':
                    run['output_hashes'] = {}
                (root / 'run.json').write_text(json.dumps(run))
                with self.assertRaises(FixtureError):
                    validate_run(root)

    def test_query_failure_is_partial_not_successful_subset_mean(self):
        from rag_app.documents.records import Store
        original = search_index

        def fail_one(store, question, *args, **kwargs):
            if question.startswith('Which commands end'):
                raise ServiceError(503, 'PERSIST_FAILED', 'synthetic')
            return original(store, question, *args, **kwargs)
        with patch('evaluation.run.search_index', fail_one):
            result = execute(self.fixture, self.root / 'failed-run')
        self.assertEqual((result['status'], result['ok'], result['failed']), ('partial', 15, 1))
        summary = evaluate(self.root / 'failed-run', 'reference')
        self.assertEqual(summary['status'], 'partial')
        self.assertEqual((summary['answerable_denominator'], summary['answerable_ok']), (12, 11))
        self.assertIsNone(summary['means'])
