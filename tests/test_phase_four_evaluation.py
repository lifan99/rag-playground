"""No external metric packages: controlled scorer fixtures test the observation boundary."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import logging
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from evaluation.phase_four import (TASKS, official_messages, generate_official, score_sample,
    aggregate_official, run_plan, EvaluationInputError, price_call, AttemptLedger)
from rag_app.errors import ServiceError
from rag_app.model_session import ModelConfig
from rag_app.retrieval.model_call import ModelClient


def bleu_score(*args): return (0, 0, 0, 0, 0)
def rougeL_score(*args): return 0.
def bert_score(*args): return 0.


class ScorerFixture:
    """Fixture deliberately includes official-style None -> 0 coercion; not a quality metric."""
    use_bert_score = False
    use_quest_eval = False
    def scoring(self, point):
        values = bleu_score(point['generated_text'], point['answers'])
        names = ['bleu-avg','bleu-1','bleu-2','bleu-3','bleu-4']
        result={name:values[i] or 0. for i,name in enumerate(names)}
        result.update({'rouge-L':rougeL_score(point['generated_text'], point['answers']) or 0.,
            'bertScore':bert_score('', '') if self.use_bert_score else 0.,
            'QA_avg_F1':0.,'QA_recall':0.,'length':len(point['generated_text'])})
        return {'metrics':result,'valid':bool(point['generated_text'].strip())}
    def compute_overall(self, rows):
        return {'num':len(rows),'avg. rouge-L':sum(r['metrics']['rouge-L'] for r in rows)/len(rows)}


class ScoringBoundaryTests(unittest.TestCase):
    def test_price_requires_usage_matching_identity_and_known_rule(self):
        call={'provider_id':'synthetic','model':'m','usage_status':'reported','usage':{'input_tokens':1000,'output_tokens':200}}
        price={'provider_id':'synthetic','model':'m','currency':'TEST','date':'synthetic-date',
               'input_per_million':2,'output_per_million':10,'billing_rule':'simple_input_output'}
        result=price_call(call,price)
        self.assertAlmostEqual(result['cost'],.004)
        self.assertNotIn('cost',call)
        for changed in ({**call,'usage':None},{**call,'model':'other'},{**call,'usage_status':'unknown'}):
            self.assertIsNone(price_call(changed,price)['cost'])
        self.assertIsNone(price_call(call,{**price,'billing_rule':'unverified_cache'})['cost'])

    def test_valid_zero_disabled_none_and_exception_are_distinct(self):
        task=ScorerFixture(); point={'generated_text':'public','answers':'public'}
        good=score_sample(task,point)
        self.assertEqual(good['metrics']['rouge-L']['status'],'completed')
        self.assertEqual(good['metrics']['rouge-L']['raw_value'],0.)
        self.assertEqual(good['metrics']['bertScore'],{'enabled':False,'status':'not_run','raw_value':None,'error_code':None})
        with patch(__name__+'.rougeL_score',return_value=None) as metric:
            failed=score_sample(task,point)
            self.assertEqual(metric.call_count,1)
        self.assertEqual(failed['metrics']['rouge-L']['status'],'failed')
        self.assertIsNone(failed['metrics']['rouge-L']['raw_value'])
        self.assertEqual(failed['official_result']['metrics']['rouge-L'],0.)
        self.assertTrue(failed['official_valid'])
        self.assertEqual(failed['scoring_status'],'partial_failed')
        with patch(__name__+'.bleu_score',side_effect=RuntimeError('private-canary')):
            error=score_sample(task,point)
        self.assertEqual(error['scoring_error'],'RuntimeError')
        self.assertNotIn('private-canary',json.dumps(error))
        self.assertIsNone(error['official_result'])

    def test_aggregate_retains_official_filter_and_failure(self):
        task=ScorerFixture(); row=task.scoring({'generated_text':'x','answers':'y'})
        result=aggregate_official(task,[row,None,{'valid':False}])
        self.assertEqual(result['official_denominator'],1)
        self.assertEqual(result['official_overall']['num'],1)
        with patch.object(task,'compute_overall',side_effect=ZeroDivisionError):
            result=aggregate_official(task,[row])
        self.assertEqual(result['aggregate_status'],'failed')
        self.assertIsNone(result['official_overall'])

    def test_unobserved_enabled_metric_cannot_claim_valid_zero(self):
        class NoCalls(ScorerFixture):
            def scoring(self,point): return {'metrics':{'length':1,'rouge-L':0},'valid':True}
        result=score_sample(NoCalls(),{'generated_text':'a'})
        self.assertEqual(result['metrics']['rouge-L']['error_code'],'METRIC_OBSERVATION_UNAVAILABLE')


class EvaluationFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_records_start_and_finish_and_propagates_without_retry(self):
        manifest={'run_id':'cancel','samples':[{'sample_id':'one','task':'qa1','data':{'questions':'public','answers':'reference'}}]}
        entered=asyncio.Event()
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'attempts.jsonl'
            async def generate(sample):
                self.assertEqual(json.loads(path.read_text())['event'],'started')
                entered.set()
                await asyncio.Event().wait()
            task=asyncio.create_task(run_plan(manifest,generate,{},folder,max_attempts=1))
            await asyncio.wait_for(entered.wait(),2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            events=[json.loads(x) for x in path.read_text().splitlines()]
            self.assertEqual([r['event'] for r in events],['started','finished'])
            self.assertEqual([r['attempt_no'] for r in events],[1,1])
            self.assertEqual(events[-1]['generation_status'],'cancelled')
            self.assertEqual(events[-1]['call'],{'cost':None,'cost_status':'unknown'})
            summary=json.loads((Path(folder)/'summary.json').read_text())
            self.assertEqual(summary['N_attempts_total'],1)
            self.assertEqual(summary['N_success_first'],0)
            self.assertEqual(summary['unknown_cost_attempts'],1)
            async def must_not_retry(sample): self.fail('Cancelled attempt was retried automatically')
            summary=await run_plan(manifest,must_not_retry,{},folder,max_attempts=2)
            self.assertEqual(summary['N_attempts_total'],1)
            self.assertEqual(len(path.read_text().splitlines()),2)

    async def test_started_only_attempt_counts_as_unknown_and_requires_explicit_retry(self):
        manifest={'run_id':'unfinished','samples':[{'sample_id':'one','task':'qa1','data':{'questions':'public','answers':'reference'}}]}
        with tempfile.TemporaryDirectory() as folder:
            ledger=AttemptLedger(folder,manifest)
            ledger.append({'sample_id':'one','task':'qa1','attempt_no':1,'event':'started',
                           'generation_status':'outcome_unknown','elapsed_ms':None,'call':{'cost':None}})
            calls=[]
            async def generate(sample):
                calls.append(1)
                return {'generation_status':'success','text':'public'}
            summary=await run_plan(manifest,generate,{},folder,max_attempts=2)
            self.assertEqual(calls,[])
            self.assertEqual(summary['N_attempted_unique'],1)
            self.assertEqual(summary['N_success_first'],0)
            self.assertEqual(summary['latency_failure']['n'],0)
            summary=await run_plan(manifest,generate,{},folder,max_attempts=2,retry_ids=['one'])
            self.assertEqual(calls,[1])
            self.assertEqual(summary['N_attempts_total'],2)
            self.assertEqual(summary['N_success_first'],0)
            self.assertEqual(summary['N_success_final'],1)

    async def test_invalid_static_price_is_rejected_before_generation(self):
        manifest={'run_id':'bad-price','samples':[{'sample_id':'one','task':'qa1','data':{'questions':'public','answers':'reference'}}],
                  'price_snapshot':{'currency':'TEST'}}
        calls=[]
        async def generate(sample):
            calls.append(1)
            return {'generation_status':'success','text':'must not be lost'}
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(EvaluationInputError,'PRICE_SNAPSHOT_INVALID'):
                await run_plan(manifest,generate,{},folder,max_attempts=1)
            self.assertEqual(calls,[])
            self.assertFalse((Path(folder)/'attempts.jsonl').exists())
    async def test_malformed_generation_keeps_failed_attempt_and_continues(self):
        plan=[{'sample_id':str(i),'task':'qa1','data':{'questions':'public','answers':'reference'}} for i in range(2)]
        async def generate(sample):
            return {'generation_status':'success'} if sample['sample_id']=='0' else {'generation_status':'success','text':'public'}
        with tempfile.TemporaryDirectory() as folder:
            result=await run_plan({'run_id':'contract','samples':plan},generate,{},folder,max_attempts=2)
            events=[json.loads(x) for x in (Path(folder)/'attempts.jsonl').read_text().splitlines()]
            rows=[row for row in events if row['event']=='finished']
            self.assertEqual(len(events),4)
        self.assertEqual(result['N_attempts_total'],2)
        self.assertEqual(result['N_success_first'],1)
        self.assertEqual(rows[0]['error_code'],'GENERATION_RESULT_INVALID')

    async def test_model_call_failure_keeps_sensitive_exception_out_of_batch_outputs(self):
        marker = 'synthetic-evaluation-credential-canary'
        sample = {'sample_id': 'one', 'task': 'qa1',
                  'data': {'questions': 'public question', 'answers': 'public reference'}}
        manifest = {'run_id': 'private-error-boundary', 'samples': [sample]}
        templates = {'quest_answer.txt': 'Q {question} C {search_documents}'}
        config = ModelConfig('synthetic', 'openai', 'synthetic', 'https://model.invalid', marker)
        authorizations = []

        async def fail_locally(request):
            authorization = request.headers['Authorization']
            authorizations.append(authorization)
            raise ValueError('Authorization: ' + authorization)

        stdout, stderr, logs = io.StringIO(), io.StringIO(), io.StringIO()
        logger = logging.getLogger()
        handler = logging.StreamHandler(logs)
        previous_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        try:
            with tempfile.TemporaryDirectory() as directory, redirect_stdout(stdout), redirect_stderr(stderr):
                async with httpx.AsyncClient(transport=httpx.MockTransport(fail_locally), trust_env=False) as client:
                    gateway = ModelClient(client)

                    async def generate(point):
                        return await generate_official(
                            point, 'public context', templates, gateway, config, time.monotonic() + 2,
                        )

                    summary = await run_plan(manifest, generate, {}, directory, max_attempts=1)
                output_files = {
                    path.name: path.read_text()
                    for path in Path(directory).iterdir() if path.is_file()
                }
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
            handler.close()

        self.assertEqual(authorizations, ['Bearer ' + marker])
        events = [json.loads(line) for line in output_files['attempts.jsonl'].splitlines()]
        self.assertEqual([row['event'] for row in events], ['started', 'finished'])
        self.assertEqual([row['attempt_no'] for row in events], [1, 1])
        self.assertEqual(events[-1]['error_code'], 'ValueError')
        self.assertEqual(events[-1]['generation_status'], 'outcome_unknown')
        self.assertEqual(events[-1]['call'], {'cost': None, 'cost_status': 'unknown'})
        self.assertNotIn('text', events[-1])
        self.assertEqual(summary['N_attempted_unique'], 1)
        self.assertEqual(summary['N_attempts_total'], 1)
        self.assertEqual(summary['N_success_first'], 0)
        self.assertEqual(summary['N_success_final'], 0)
        self.assertEqual(summary['technical_failure_rate'], 1)
        self.assertEqual(summary['unknown_cost_attempts'], 1)
        self.assertEqual(summary['generation_states'], {'outcome_unknown': 1})
        self.assertEqual(json.loads(output_files['summary.json']), summary)
        for output in [*output_files.values(), json.dumps(summary), stdout.getvalue(), stderr.getvalue(), logs.getvalue()]:
            self.assertNotIn(marker, output)
            self.assertNotIn('Authorization: Bearer', output)

    async def test_six_task_mappings_do_not_send_reference(self):
        templates={'quest_answer.txt':'Q {question} C {search_documents}',
                   'continue_writing.txt':'B {beginning_text} C {search_documents}',
                   'hallu_mod.txt':'B {begin} H {hallu_continue} C {search_documents}',
                   'summary.txt':'E {event} C {search_documents}'}
        for task,(field,reference,_) in TASKS.items():
            sample={'task':task,'data':{field:'public question',reference:'hidden-reference','hallucinatedContinuation':'synthetic incorrect continuation'}}
            messages=official_messages(sample,'public context',templates)
            self.assertNotIn('hidden-reference',json.dumps(messages))
            self.assertNotIn('possible_causes',json.dumps(messages))
        captured=[]
        async def handler(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200,json={'choices':[{'message':{'content':'prefix<response>plain QA</response>'},'finish_reason':'stop'}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result=await generate_official({'task':'qa1','data':{'questions':'public','answers':'hidden'}},'source',templates,
                ModelClient(client),ModelConfig('fake','openai','model','https://fake.invalid',None),time.monotonic()+1)
        self.assertEqual(result['text'],'plain QA')
        self.assertNotIn('response_format',captured[0])

    async def test_ledger_preserves_failures_retry_denominators_and_metric_failure(self):
        plan=[{'sample_id':str(i),'task':'qa1','data':{'questions':'public','answers':'reference'}} for i in range(3)]
        manifest={'run_id':'synthetic','samples':plan}
        async def generate(sample):
            if sample['sample_id']=='1': raise ServiceError(504,'UPSTREAM_TIMEOUT','safe')
            return {'generation_status':'success','text':'public','call':{'cost':None}}
        with tempfile.TemporaryDirectory() as folder:
            with patch(__name__+'.rougeL_score',return_value=None):
                summary=await run_plan(manifest,generate,{'qa1':ScorerFixture()},folder,max_attempts=2)
            events=[json.loads(x) for x in (Path(folder)/'attempts.jsonl').read_text().splitlines()]
            rows=[row for row in events if row['event']=='finished']
            self.assertEqual(len(events),4)
            self.assertEqual(rows[0]['generation_status'],'success')
            self.assertEqual(rows[0]['scoring_status'],'partial_failed')
            self.assertEqual(rows[1]['generation_status'],'timeout')
            self.assertEqual(summary['N_planned'],3)
            self.assertEqual(summary['attempt_coverage'],2/3)
            self.assertEqual(summary['not_run'],[{'sample_id':'2','reason':'not_run_budget'}])
            async def repaired(sample): return {'generation_status':'success','text':'public','call':{'cost':None}}
            result=await run_plan(manifest,repaired,{'qa1':ScorerFixture()},folder,max_attempts=4,retry_ids=['1'])
            self.assertEqual(result['N_attempts_total'],4)
            self.assertEqual(result['N_success_first'],2)
            self.assertEqual(result['N_success_final'],3)
            self.assertEqual(result['technical_failure_rate'],.25)
            self.assertEqual(result['official_aggregates']['qa1']['official_denominator'],2)
            changed={**manifest,'run_id':'different'}
            with self.assertRaises(EvaluationInputError):
                await run_plan(changed,repaired,{},folder,max_attempts=9)
