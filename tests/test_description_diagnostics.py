"""Synthetic configuration behavior and safe offline failure diagnostics."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import importlib.util
from unittest.mock import patch
from rag_app.documents.records import Store
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes
from tests.test_retrieval_api import FakeEncoder
from evaluation.run import execute
from evaluation.metrics import evaluate, main

from tests.evaluation_fixture import build_evaluation_fixture

class DescriptionDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.fixture=build_evaluation_fixture(self.root/'fixture')

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'Optional vector checks require NumPy')
    def test_three_modes_describe_actual_scores_and_selection(self):
        store=Store(self.root/'runtime');store.initialize();encoder=FakeEncoder()
        store.ingest(pdf_bytes(['ZX768 '+('alpha '*200)+'ZX768 repair']),'synthetic.pdf')
        rebuild(store,encoder=encoder)
        for mode in ('lexical','dense','hybrid'):
            trace={};answer=search(store,'ZX768',mode=mode,encoder=encoder,trace=trace)
            config=trace['config'];self.assertEqual(config['mode'],mode)
            self.assertLessEqual(len(answer['citations']),config['max_citations'])
            self.assertTrue(answer['citations'])
            if mode=='lexical':
                self.assertEqual(config['deduplication'],'complementary')
                self.assertGreaterEqual(len(answer['citations']),2)
                scores=[r['bm25_score'] for r in trace['candidates']]
                self.assertEqual(scores,sorted(scores))
                self.assertIsNone(config['rrf']);self.assertIsNone(config['evidence_token_budget'])
            else:
                self.assertIsNone(config['overlap_rule'])
                self.assertLessEqual(trace['evidence_tokens'],config['evidence_token_budget'])
                branches=trace['branch_candidates'];self.assertEqual(set(branches),set(config['branches']))
                for name,rows in branches.items():
                    self.assertLessEqual(len(rows),config['max_candidates'])
                    scores=[r['raw_score'] for r in rows]
                    self.assertEqual(scores,sorted(scores,reverse=name=='dense'))
                for row in trace['candidates']:
                    expected=sum(1/(config['rrf']['constant']+hit['rank']) for hits in branches.values() for hit in hits if hit['chunk_id']==row['chunk_id'])
                    self.assertAlmostEqual(row['fused_score'],expected)
        store.selection='legacy_page';trace={}
        self.assertEqual(len(search(store,'ZX768',trace=trace)['citations']),1)
        self.assertEqual(trace['config']['deduplication'],'legacy_page')

    def test_two_fixture_errors_remain_distinguishable(self):
        cases=[({'schema_version':'wrong'},'Unsupported fixture version'),
               ({'schema_version':'sqlite-technical-diagnostic/1','files':{}},'Required fixture files are not hashed')]
        for i,(value,reason) in enumerate(cases):
            fixture=self.root/str(i);fixture.mkdir();(fixture/'manifest.json').write_text(json.dumps(value))
            result=execute(fixture,self.root/('out'+str(i)))
            self.assertEqual(result['status'],'invalid_fixture');self.assertEqual(result['error_reason'],reason)
            self.assertEqual(result['attempted'],0)

    def test_normal_run_config_and_unexpected_failure_denominator(self):
        configs=[]
        def observe(*args,**kwargs):
            value=search(*args,**kwargs);configs.append(kwargs['trace']['config']);return value
        with patch('evaluation.run.search_index',observe):good=execute(self.fixture,self.root/'good')
        self.assertEqual(good['status'],'completed')
        self.assertTrue(all(config==good['retrieval'] for config in configs))
        self.assertEqual(evaluate(self.root/'good','reference')['status'],'complete')
        def fail_one(store,question,*args,**kwargs):
            if question.startswith('Which commands end'):raise RuntimeError('PRIVATE_PAYLOAD /private/file secret')
            return search(store,question,*args,**kwargs)
        log=io.StringIO()
        with contextlib.redirect_stderr(log),patch('evaluation.run.search_index',fail_one):
            failed=execute(self.fixture,self.root/'failed')
        self.assertEqual((failed['status'],failed['attempted'],failed['ok'],failed['failed']),('partial',16,15,1))
        summary=evaluate(self.root/'failed','reference')
        self.assertEqual(summary['answerable_denominator'],12);self.assertIsNone(summary['means'])
        self.assertIn('evaluation/run.py:',log.getvalue());self.assertNotIn('PRIVATE_PAYLOAD',log.getvalue())
        self.assertNotIn('/private/file',log.getvalue())
        for file in (self.root/'failed').glob('*.json*'):self.assertNotIn('PRIVATE_PAYLOAD',file.read_text())

    def test_metrics_cli_expected_and_unexpected_failures(self):
        from evaluation.fixture import FixtureError
        for error in (FixtureError('Run output hash mismatch'),RuntimeError('PRIVATE_PAYLOAD')):
            out,err=io.StringIO(),io.StringIO()
            with patch('sys.argv',['metrics','--run',str(self.root),'--backend','reference']),patch('evaluation.metrics.evaluate',side_effect=error),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
                self.assertEqual(main(),1)
            body=json.loads(out.getvalue());self.assertEqual(body['status'],'failed')
            if isinstance(error,FixtureError):self.assertEqual(body['error_reason'],'Run output hash mismatch')
            else:self.assertIn('evaluation/metrics.py:',err.getvalue())
            self.assertNotIn('PRIVATE_PAYLOAD',out.getvalue()+err.getvalue())
