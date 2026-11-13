"""Synthetic credentials, fixed clocks and MockTransport only."""
import asyncio
import importlib.util
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.errors import ServiceError
from rag_app.model_session import COOKIE, ModelConfig, ModelSessionStore, ModelSettings
from rag_app.retrieval.context import prepare_context
from rag_app.retrieval.generation import grounded_response
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.model_call import ModelClient, cancellable_call
from tests.fixtures import pdf_bytes

KEY = 'synthetic-phase-four-canary-credential'


def settings(**changes):
    return dict(provider_id='openai_compatible_a', protocol='openai', model='synthetic',
                endpoint='https://service-a.invalid/v1', api_key=KEY, context_window=8192, **changes)


def payload():
    return {'outcome': 'answered', **{k: [{'text': 'Check proxy configuration.', 'citation_ids': [1]}]
            for k in ('possible_causes', 'steps', 'verification')}}


def reply(content=None, **changes):
    return {'choices': [{'message': {'content': json.dumps(payload()) if content is None else content}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 111, 'completion_tokens': 42}, **changes}


class SessionHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.clock = [1000000.]
        self.sessions = ModelSessionStore(clock=lambda: self.clock[0])
        self.requests = []
        self.response = reply()
        self.response_status = 200
        self.block = threading.Event()
        self.entered = threading.Event()
        self.slow = False

        async def handle(request):
            self.requests.append(request)
            self.entered.set()
            if self.slow:
                while not self.block.is_set():
                    await asyncio.sleep(.01)
            if isinstance(self.response, Exception):
                raise self.response
            return httpx.Response(self.response_status, json=self.response)
        self.app = create_app(self.temp.name, generation_enabled=True,
                              model_sessions=self.sessions, model_transport=httpx.MockTransport(handle))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.doc = self.app.state.store.ingest(pdf_bytes(), 'synthetic.pdf')['document_id']
        rebuild(self.app.state.store, [self.doc])

    def tearDown(self):
        self.block.set()
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def save(self, body=None, revision='none'):
        return self.client.post('/model-session', json=body or settings(), headers={'X-Model-Revision': revision})

    def ask(self, revision=None, question='ZX768 proxy timeout'):
        headers = {'X-Model-Revision': revision} if revision is not None else {}
        return self.client.post('/ask', json={'question': question}, headers=headers)

    def test_no_evidence_precedes_session_and_revision(self):
        result = self.ask('stale-invalid', 'volcano ZX999')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['generation']['status'], 'not_called')
        self.assertEqual(self.ask().json()['error']['code'], 'MODEL_SESSION_MISSING')
        self.assertEqual(self.requests, [])

    def test_failed_upstream_attempt_is_not_marked_not_called(self):
        revision=self.save().json()['config_revision']
        cases=[(401,{},'UPSTREAM_AUTH_FAILED'),(200,httpx.ReadTimeout('synthetic timeout'),'UPSTREAM_TIMEOUT'),
               (200,{},'GENERATION_INVALID_OUTPUT')]
        for status,body,code in cases:
            self.response_status,self.response=status,body
            response=self.ask(revision)
            self.assertEqual(response.json()['error']['code'],code)
            trace=self.client.get('/query-traces/'+response.headers['X-Trace-ID']).json()
            self.assertEqual(trace['generation']['status'],'failed')
            self.assertTrue(trace['generation']['attempted'])
            self.assertEqual(trace['generation']['execution_kind'],'mock_or_custom_transport')
            self.assertFalse(trace['evaluation']['eligible_for_live_answer_evaluation'])
        self.assertEqual(len(self.requests),3)
        small=settings(); small['context_window']=2048
        revision=self.save(small,revision).json()['config_revision']
        response=self.ask(revision)
        self.assertEqual(response.json()['error']['code'],'CONTEXT_BUDGET_EXCEEDED')
        trace=self.client.get('/query-traces/'+response.headers['X-Trace-ID']).json()
        self.assertFalse(trace['generation']['attempted'])
        self.assertEqual(trace['generation']['execution_kind'],'not_called')
        self.assertEqual(len(self.requests),3)

    def test_retrieval_deadline_returns_before_worker_and_keeps_deletion_fence(self):
        import rag_app.answering as answering_module
        original=answering_module.search_documents
        release=threading.Event(); finished=threading.Event()
        data=settings(); data['timeout_seconds']=10
        revision=self.save(data).json()['config_revision']
        def slow_read(*args,**kwargs):
            try:
                release.wait(14)
                kwargs['trace']['late_marker']='isolated worker only'
                return original(*args,**kwargs)
            finally:
                finished.set()
        try:
            with patch('rag_app.answering.search_documents',side_effect=slow_read):
                started=time.monotonic()
                response=self.ask(revision)
                elapsed=time.monotonic()-started
                self.assertEqual(response.status_code,504,response.text)
                self.assertLess(elapsed,12.5)
                self.assertGreaterEqual(elapsed,9.5)
                self.assertFalse(finished.is_set())
                self.assertEqual(self.requests,[])
                busy=self.client.request('DELETE','/documents/'+self.doc,json={})
                self.assertEqual(busy.json()['error']['code'],'DOCUMENT_BUSY')
                before=self.client.get('/query-traces/'+response.headers['X-Trace-ID']).json()
                self.assertEqual(before['generation']['execution_kind'],'not_called')
                release.set()
                self.assertTrue(finished.wait(3))
            after=self.client.get('/query-traces/'+response.headers['X-Trace-ID']).json()
            self.assertEqual(before,after)
            self.assertNotIn('late_marker',json.dumps(after))
            self.assertEqual(self.client.request('DELETE','/documents/'+self.doc,json={}).status_code,200)
        finally:
            release.set()

    def test_configuration_versions_and_clear_rebuild_never_reuse(self):
        self.assertEqual(self.client.post('/model-session', json=settings()).status_code, 428)
        first = self.save()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertIn('HttpOnly', first.headers['set-cookie'])
        revision = first.json()['config_revision']
        self.assertNotIn(KEY, first.text)
        self.assertNotIn(KEY, self.client.cookies.get(COOKIE))
        self.assertEqual(self.save().status_code, 409)
        self.assertEqual(self.ask().status_code, 428)
        self.assertEqual(self.ask('none').status_code, 409)
        changed = self.save(settings(), revision).json()['config_revision']
        self.assertNotEqual(changed, revision)
        for path, method in [('/ask', 'post'), ('/model-session/check', 'post'), ('/model-session', 'delete')]:
            body = {'question': 'ZX768'} if path == '/ask' else {}
            r = getattr(self.client, method)(path, json=body, headers={'X-Model-Revision': revision}) if method == 'post' else self.client.request(method, path, json=body, headers={'X-Model-Revision': revision})
            self.assertEqual(r.json()['error']['code'], 'MODEL_CONFIG_CHANGED')
        self.assertEqual(self.client.request('DELETE', '/model-session', json={}, headers={'X-Model-Revision': changed}).status_code, 200)
        self.assertEqual(self.client.request('DELETE', '/model-session', json={}).status_code, 200)
        rebuilt = self.save().json()['config_revision']
        self.assertNotIn(rebuilt, (revision, changed))
        self.assertEqual(self.ask(changed).status_code, 409)
        self.assertFalse(self.requests)

    def test_success_citations_usage_and_no_key_in_trace_or_summary(self):
        revision = self.save().json()['config_revision']
        result = self.ask(revision)
        self.assertEqual(result.status_code, 200, result.text)
        body = result.json()
        self.assertEqual(body['generation']['usage'], {'input_tokens': 111, 'output_tokens': 42})
        self.assertEqual(body['generation']['execution_kind'], 'mock_or_custom_transport')
        self.assertEqual(body['generation']['cost_status'], 'unknown')
        quote = body['citations'][0]
        self.assertEqual(quote['document_id'], self.doc)
        self.assertIn(quote['quote'], self.app.state.store.page(self.doc, quote['page_number'])['text'])
        trace = self.client.get('/query-traces/' + result.headers['X-Trace-ID']).json()
        self.assertNotIn(KEY, json.dumps(trace))
        self.assertNotIn(KEY, self.client.get('/model-session').text)
        self.assertFalse(trace['evaluation']['eligible_for_live_answer_evaluation'])
        sent = json.loads(self.requests[0].content)
        self.assertNotIn('source_url', sent['messages'][1]['content'])
        self.assertEqual(self.requests[0].headers['authorization'], 'Bearer ' + KEY)

    def test_switch_requires_new_key_and_invalid_save_preserves_old(self):
        rev = self.save().json()['config_revision']
        data = settings(); data.update(provider_id='openai_compatible_b', endpoint='https://service-b.invalid/v1', api_key=None)
        self.assertEqual(self.save(data, rev).status_code, 422)
        self.assertEqual(self.client.get('/model-session').json()['config_revision'], rev)
        data['api_key'] = 'different-synthetic-credential'
        new = self.save(data, rev).json()['config_revision']
        self.ask(new)
        self.assertEqual(self.requests[-1].headers['authorization'], 'Bearer different-synthetic-credential')
        self.assertEqual(self.requests[-1].url.host, 'service-b.invalid')
        self.assertNotIn('authorization', self.app.state.model_client.client.headers)

    def test_expiry_get_does_not_extend_and_restart_has_no_session(self):
        rev = self.save().json()['config_revision']
        self.clock[0] += 1700
        self.client.get('/model-session')
        self.clock[0] += 101
        self.assertEqual(self.ask(rev).json()['error']['code'], 'MODEL_SESSION_EXPIRED')
        self.assertEqual(self.save(revision=rev).status_code, 409)
        self.assertEqual(ModelSessionStore().get(self.client.cookies.get(COOKIE))['state'], 'unconfigured')

    def test_probe_and_product_use_distinct_prompts_and_parsers(self):
        rev = self.save().json()['config_revision']
        self.response = reply('OK')
        result = self.client.post('/model-session/check', json={}, headers={'X-Model-Revision': rev})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['state'], 'verified')
        sent = json.loads(self.requests[0].content)
        self.assertEqual(sent['messages'], [{'role': 'user', 'content': 'Reply with exactly OK.'}])
        self.assertNotIn('response_format', sent)
        self.assertEqual(self.ask(rev).json()['error']['code'], 'GENERATION_INVALID_OUTPUT')

    def test_busy_clear_cancels_probe_and_old_completion_cannot_verify_new(self):
        rev = self.save().json()['config_revision']
        self.response = reply('OK'); self.slow = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.client.post, '/model-session/check', json={}, headers={'X-Model-Revision': rev})
            self.assertTrue(self.entered.wait(3))
            self.assertEqual(self.save(revision=rev).json()['error']['code'], 'MODEL_SESSION_BUSY')
            self.assertEqual(self.client.request('DELETE','/model-session',json={},headers={'X-Model-Revision':rev}).status_code,200)
            new = self.save().json()['config_revision']
            self.block.set()
            self.assertEqual(future.result(3).json()['error']['code'], 'MODEL_CALL_CANCELLED')
        status = self.client.get('/model-session').json()
        self.assertEqual(status['config_revision'], new)
        self.assertIsNone(status['last_verified_at'])

    def test_generation_preserves_deletion_gate_and_releases_after_cancel(self):
        rev = self.save().json()['config_revision']; self.slow = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.ask, rev)
            self.assertTrue(self.entered.wait(3))
            busy = self.client.request('DELETE','/documents/'+self.doc,json={})
            self.assertEqual(busy.json()['error']['code'], 'DOCUMENT_BUSY')
            self.client.request('DELETE','/model-session',json={},headers={'X-Model-Revision':rev})
            self.assertEqual(future.result(3).status_code,409)
        self.assertEqual(self.client.request('DELETE','/documents/'+self.doc,json={}).status_code,200)
        self.assertEqual(self.client.post('/search',json={'question':'ZX768'}).json()['outcome'],'insufficient_evidence')

    def test_secret_validation_errors_are_redacted_and_endpoint_rejected(self):
        data = settings(); data['api_key'] = {'private': KEY}
        self.assertNotIn(KEY, self.save(data).text)
        for endpoint in ['http://remote.invalid','https://name:password@remote.invalid','https://remote.invalid?a=1','https://[bad']:
            data = settings(); data['endpoint'] = endpoint
            self.assertEqual(self.save(data).json()['error']['code'],'MODEL_ENDPOINT_NOT_ALLOWED')

    def test_absolute_expiry_survives_replacements_and_sessions_are_distinct(self):
        original = self.save().json()
        rev = original['config_revision']
        for _ in range(4):
            self.clock[0] += 1700
            updated = self.save(revision=rev).json()
            rev = updated['config_revision']
            self.assertEqual(updated['absolute_expires_at'], original['absolute_expires_at'])
        sid = self.client.cookies.get(COOKIE)
        other, _ = self.sessions.save(None, 'none', ModelSettings(**settings()))
        self.assertNotEqual(sid, other)
        self.sessions.clear(other, self.sessions.get(other)['config_revision'])
        self.assertEqual(self.sessions.get(sid)['config_revision'], rev)
        self.clock[0] += 400
        self.assertEqual(self.ask(rev).json()['error']['code'], 'MODEL_SESSION_EXPIRED')

    def test_generation_hard_gate_cannot_be_opened_by_saving_session(self):
        self.app.state.generation_enabled = False
        rev = self.save().json()['config_revision']
        self.assertEqual(self.ask(rev).json()['error']['code'], 'GENERATION_NOT_CONFIGURED')
        result = self.client.post('/model-session/check', json={}, headers={'X-Model-Revision':rev})
        self.assertEqual(result.json()['error']['code'], 'GENERATION_NOT_CONFIGURED')
        self.assertFalse(self.requests)


class ThreeModeGenerationTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'Vector tests require the existing NumPy environment')
    def test_selected_scope_quotes_and_budget_are_shared_by_three_modes(self):
        from tests.test_retrieval_api import FakeEncoder
        calls=[]
        async def respond(request):
            calls.append(request)
            return httpx.Response(200,json=reply())
        with tempfile.TemporaryDirectory() as folder:
            app=create_app(folder,generation_enabled=True,embedding_encoder=FakeEncoder(),model_transport=httpx.MockTransport(respond))
            with TestClient(app) as client:
                ids=[]
                for term in ('alpha','beta'):
                    ident=app.state.store.ingest(pdf_bytes([term+' ZX768 proxy timeout. Check the proxy setting.']),'synthetic.pdf')['document_id']
                    ids.append(ident)
                rebuild(app.state.store,ids)
                self.assertEqual(client.post('/retrieval/index',json={}).status_code,200)
                revision=client.post('/model-session',json=settings(),headers={'X-Model-Revision':'none'}).json()['config_revision']
                for mode in ('lexical','dense','hybrid'):
                    query={'question':'ZX768','document_ids':[ids[0]],'retrieval_mode':mode}
                    response=client.post('/ask',json=query,headers={'X-Model-Revision':revision})
                    self.assertEqual(response.status_code,200,response.text)
                    body=response.json()
                    self.assertEqual({c['document_id'] for c in body['citations']},{ids[0]})
                    sent=json.loads(json.loads(calls[-1].content)['messages'][1]['content'])['untrusted_evidence']
                    self.assertEqual([c['quote'] for c in body['citations']],[c['quote'] for c in sent])
                    trace=client.get('/query-traces/'+response.headers['X-Trace-ID']).json()
                    self.assertEqual(trace['generation']['count_status'],'estimated')
                    self.assertLessEqual(trace['generation']['input_estimate'],trace['generation']['input_limit'])
                small=settings(); small['context_window']=2048
                revision=client.post('/model-session',json=small,headers={'X-Model-Revision':revision}).json()['config_revision']
                for mode in ('lexical','dense','hybrid'):
                    response=client.post('/ask',json={'question':'ZX768','document_ids':[ids[0]],'retrieval_mode':mode},headers={'X-Model-Revision':revision})
                    self.assertEqual(response.json()['error']['code'],'CONTEXT_BUDGET_EXCEEDED')
                self.assertEqual(len(calls),3)


class ModelCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_pre_cancel_and_disconnect_send_zero_upstream_requests(self):
        for mode in ('cancelled','disconnected','cancel_during_check'):
            calls=[]; cancel=asyncio.Event()
            if mode=='cancelled': cancel.set()
            class Request:
                async def is_disconnected(self):
                    if mode=='cancel_during_check':
                        await asyncio.sleep(0)
                        cancel.set()
                    return mode=='disconnected'
            async def handler(request):
                calls.append(1)
                return httpx.Response(200,json=reply('OK'))
            attempt={'attempted':False,'execution_kind':'not_called'}
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                operation=ModelClient(client).call([{'role':'user','content':'public'}],'text',
                    ModelConfig('fake','openai','fake','https://fake.invalid',None),time.monotonic()+1,attempt=attempt)
                with self.assertRaises(ServiceError) as caught:
                    await cancellable_call(operation,cancel,Request().is_disconnected)
            self.assertEqual(caught.exception.code,'MODEL_CALL_CANCELLED')
            self.assertEqual(calls,[])
            self.assertFalse(attempt['attempted'])
            self.assertEqual(attempt['execution_kind'],'not_called')

    async def test_cancel_after_dispatch_keeps_attempt_and_stops_waiting(self):
        entered=asyncio.Event(); stopped=asyncio.Event(); cancel=asyncio.Event()
        async def handler(request):
            entered.set()
            try: await asyncio.Event().wait()
            finally: stopped.set()
        attempt={}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            operation=ModelClient(client).call([{'role':'user','content':'public'}],'text',
                ModelConfig('fake','openai','fake','https://fake.invalid',None),time.monotonic()+2,attempt=attempt)
            task=asyncio.create_task(cancellable_call(operation,cancel))
            await asyncio.wait_for(entered.wait(),1)
            cancel.set()
            with self.assertRaises(ServiceError) as caught: await task
        self.assertEqual(caught.exception.code,'MODEL_CALL_CANCELLED')
        self.assertTrue(stopped.is_set())
        self.assertTrue(attempt['attempted'])
        self.assertEqual(attempt['execution_kind'],'mock_or_custom_transport')

    async def test_upstream_credentials_cannot_escape_through_cookies_or_echo(self):
        captured = []
        async def handler(request):
            captured.append(request)
            return httpx.Response(200, json=reply('safe public'), headers={'set-cookie':'upstream=private; Path=/', 'x-request-id':KEY})
        config = ModelConfig('a','openai','m','https://a.invalid',KEY)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = ModelClient(client)
            for _ in range(2):
                result = await gateway.call([{'role':'user','content':'public'}],'text',config,time.monotonic()+1)
                self.assertIsNone(result.metadata['upstream_request_id'])
            self.assertTrue(all(not r.headers.get('cookie') for r in captured))
        for content in (KEY, 'x'*(2*1024*1024+1)):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json=reply(content)))) as client:
                with self.assertRaises(ServiceError) as caught:
                    await ModelClient(client).call([{'role':'user','content':'public'}],'text',config,time.monotonic()+1)
                self.assertEqual(caught.exception.code,'GENERATION_INVALID_OUTPUT')
                self.assertNotIn(KEY,str(caught.exception))


    async def test_both_protocols_text_json_and_missing_usage(self):
        for protocol in ('openai','ollama'):
            captured = []
            async def handler(request):
                captured.append(json.loads(request.content))
                body = reply('plain answer', usage=None) if protocol=='openai' else {'message':{'content':'plain answer'},'done':True,'done_reason':'stop'}
                return httpx.Response(200,json=body)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                config = ModelConfig('synthetic',protocol,'model','https://example.invalid',None)
                for mode in ('json','text'):
                    result = await ModelClient(client).call([{'role':'user','content':'public'}],mode,config,time.monotonic()+2)
                    self.assertEqual(result.content,'plain answer')
                    self.assertIsNone(result.metadata['usage'])
                    self.assertEqual(result.metadata['usage_status'],'unknown')
                self.assertNotIn('response_format',captured[1]); self.assertNotIn('format',captured[1])
                self.assertTrue('response_format' in captured[0] or 'format' in captured[0])

    async def test_protocol_failures_and_total_deadline(self):
        cases = [(401,{},'UPSTREAM_AUTH_FAILED'),(429,{},'UPSTREAM_RATE_LIMITED'),(500,{},'GENERATION_UNAVAILABLE'),
                 (302,{},'GENERATION_UNAVAILABLE'),(200,{},'GENERATION_INVALID_OUTPUT'),
                 (200,{'choices':[{'message':{'content':'{}'},'finish_reason':'length'}]},'GENERATION_TRUNCATED')]
        for status,body,code in cases:
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(status,json=body))) as client:
                with self.assertRaises(ServiceError) as caught:
                    await ModelClient(client).call([{'role':'user','content':'public'}],'text',ModelConfig('a','openai','m','https://a.invalid',KEY),time.monotonic()+1)
                self.assertEqual(caught.exception.code,code)
                self.assertNotIn(KEY,repr(caught.exception))
        async def slow(request):
            await asyncio.sleep(1)
            return httpx.Response(200,json=reply())
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
            with self.assertRaises(ServiceError) as caught:
                await ModelClient(client).call([{'role':'user','content':'public'}],'text',ModelConfig('a','openai','m','https://a.invalid',KEY),time.monotonic()+.01)
            self.assertEqual(caught.exception.code,'UPSTREAM_TIMEOUT')

    async def test_context_keeps_whole_quotes_and_does_not_mutate(self):
        source={'citation_id':1,'document_id':'one','document_title':'public','document_version':None,'page_number':1,'quote':'alpha','section':None,'source_url':None}
        original=json.dumps(source)
        messages,sent,budget=prepare_context('question',[source,source],ModelConfig('a','openai','m','https://a.invalid',KEY))
        self.assertEqual(sent,[source]); self.assertEqual(json.dumps(source),original)
        self.assertEqual(budget['excluded_evidence'][0]['reason'],'duplicate')
        source['quote']='z'*10000
        with self.assertRaises(ServiceError) as caught:
            prepare_context('question',[source],ModelConfig('a','openai','m','https://a.invalid',KEY))
        self.assertEqual(caught.exception.code,'CONTEXT_BUDGET_EXCEEDED')

    async def test_refusal_cannot_hide_answer_sections(self):
        for kind in ('needs_clarification','insufficient_evidence'):
            value={'outcome':kind,'message':'Need information','follow_up_questions':['Which version?'],'steps':[{'text':'hidden','citation_ids':[1]}]}
            with self.assertRaises(ServiceError): grounded_response(value,[])
