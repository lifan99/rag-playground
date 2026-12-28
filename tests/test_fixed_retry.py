"""Synthetic PDFs and real HTTP/transport contracts for one follow-up search."""
import copy
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
import json
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.retrieval.fixed_retry import merge_evidence, plan_query
from rag_app.retrieval.generation import InvalidGroundedResponse
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply


def insufficient(plan=True):
    p = {'outcome': 'insufficient_evidence', 'message': 'Missing recovery instructions.',
         'follow_up_questions': [], 'possible_causes': [], 'steps': [], 'verification': []}
    if plan:
        p['retry_plan'] = {'anchors': [{'citation_id': 1, 'text': 'PoolGuard'}], 'missing_sections': ['steps', 'verification']}
    return p


def answered(ident=1):
    return {'outcome': 'answered', **{key: [{'text': 'Use the documented PoolGuard checks.', 'citation_ids': [ident]}]
            for key in ('possible_causes', 'steps', 'verification')}}


class RetryHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.requests = []
        self.responses = [insufficient(), answered(2)]
        async def respond(request):
            self.requests.append(json.loads(request.content))
            item = self.responses.pop(0)
            if isinstance(item, BaseException):
                raise item
            return httpx.Response(200, json={**model_reply(item, 'openai'), 'usage': {'prompt_tokens': 100, 'completion_tokens': 20}})
        self.app = create_app(self.temp.name, generation_enabled=True, detailed_traces=True,
                              model_transport=httpx.MockTransport(respond))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.doc = self.app.state.store.ingest(pdf_bytes([
            'ZX768 timeout indicates PoolGuard queue saturation.',
            'PoolGuard recovery: inspect the queue and restart. Verification: check the queue is empty.'
        ]), 'synthetic.pdf')['document_id']
        self.other = self.app.state.store.ingest(pdf_bytes(['PoolGuard recovery unrelated secret distractor.']), 'other.pdf')['document_id']
        rebuild(self.app.state.store, [self.doc, self.other])
        configure_model(self.client, 'openai', context_window=16384, max_output_tokens=512)

    def ask(self, **changes):
        return self.client.post('/ask', json={'question': 'ZX768 timeout', 'document_ids': [self.doc], 'generation_strategy': 'fixed_retry', **changes})

    def trace(self, response):
        return self.client.get('/query-traces/' + response.headers['X-Trace-ID']).json()

    def test_followup_scope_pages_usage_and_trace(self):
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['generation']['retry']['stop_reason'], 'answered_after_retry')
        self.assertEqual(body['generation']['retry']['model_requests'], 2)
        self.assertEqual(body['generation']['usage'], {'input_tokens': 200, 'output_tokens': 40})
        self.assertEqual(body['citations'][0]['document_id'], self.doc)
        self.assertEqual(body['citations'][0]['page_number'], 2)
        trace = self.trace(response)
        self.assertEqual(len(trace['retrieval']['rounds']), 2)
        self.assertEqual(len(trace['generation']['rounds']), 2)
        second = json.loads(self.requests[1]['messages'][-1]['content'])
        self.assertNotIn('retry_plan', second)
        self.assertNotIn('distractor', json.dumps(second))

    def test_initial_answer_stops(self):
        self.responses = [answered()]
        r = self.ask()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['generation']['retry']['stop_reason'], 'answered_initially')
        self.assertEqual(len(self.requests), 1)

    def test_missing_anchor_stops(self):
        self.responses = [insufficient(False)]
        r = self.ask()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['generation']['retry']['stop_reason'], 'no_grounded_anchor')
        self.assertEqual(len(self.requests), 1)

    def test_clarification_stops(self):
        p = insufficient(False)
        p.update(outcome='needs_clarification', follow_up_questions=['Which version?'])
        self.responses = [p]
        r = self.ask()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(self.requests), 1)

    def test_no_initial_evidence_zero_calls(self):
        r = self.ask(question='unfindablezz999')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.requests, [])
        self.assertEqual(r.json()['generation']['retry']['stop_reason'], 'no_initial_evidence')

    def test_invalid_anchor_and_unseen_id_fail(self):
        for anchor in ({'citation_id': 1, 'text': 'InventedThing'}, {'citation_id': 99, 'text': 'PoolGuard'}):
            with self.subTest(anchor=anchor):
                p = insufficient()
                p['retry_plan']['anchors'] = [anchor]
                self.responses = [p]
                r = self.ask()
                self.assertEqual(r.status_code, 502, r.text)

    def test_no_new_evidence_no_second_model(self):
        from rag_app.answering import search_documents
        first = []
        def search(*args, **kwargs):
            result = search_documents(*args, **kwargs)
            if not first:
                first.append(copy.deepcopy(result))
            return copy.deepcopy(first[0])
        with patch('rag_app.answering.search_documents', side_effect=search):
            r = self.ask()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['generation']['retry']['stop_reason'], 'no_new_evidence')
        self.assertEqual(len(self.requests), 1)

    def test_second_failure_retains_first_usage(self):
        self.responses = [insufficient(), httpx.ConnectError('synthetic failure')]
        r = self.ask()
        self.assertEqual(r.status_code, 503, r.text)
        trace = self.trace(r)
        self.assertEqual(trace['generation']['known_usage'], {'input_tokens': 100, 'output_tokens': 20})
        self.assertEqual(len(self.requests), 2)

    def test_third_plan_and_invalid_final_citation_fail(self):
        for final in (insufficient(), answered(99)):
            self.responses = [insufficient(), final]
            r = self.ask()
            self.assertEqual(r.status_code, 502, r.text)

    def test_global_scope_frozen(self):
        from rag_app.answering import search_documents
        scopes = []
        def search(store, question, ids=None, **kwargs):
            scopes.append(ids)
            return search_documents(store, question, ids, **kwargs)
        with patch('rag_app.answering.search_documents', side_effect=search):
            r = self.ask(document_ids=None)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(scopes[0])
        self.assertEqual(set(scopes[1]), {self.doc, self.other})

    def test_history_summary_and_source_union(self):
        settings = {'document_ids': [self.doc], 'retrieval_mode': 'lexical', 'generation_strategy': 'fixed_retry'}
        self.client.get('/conversations')
        conversation = self.client.post('/conversations', json=settings).json()
        r = self.ask(conversation_id=conversation['id'])
        self.assertEqual(r.status_code, 200, r.text)
        saved = self.client.get('/conversations/' + conversation['id']).json()
        turn = saved['turns'][0]
        self.assertEqual(turn['result']['generation']['retry']['model_requests'], 2)
        self.assertEqual({s['page_number'] for s in turn['sources']}, {1, 2})


    def test_low_time_skips_followup(self):
        with patch.object(self.app.state.model_sessions, 'request_timeout', return_value=9):
            r = self.ask()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['generation']['retry']['stop_reason'], 'insufficient_time')
        self.assertEqual(len(self.requests), 1)

    def test_new_evidence_excluded_does_not_call_model(self):
        from rag_app.retrieval.fixed_retry import prepare_context
        def limited(question, items, config, history, **kwargs):
            return prepare_context(question, items[:1], config, history, **kwargs)
        with patch('rag_app.retrieval.fixed_retry.prepare_context', side_effect=limited):
            r = self.ask()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['generation']['retry']['stop_reason'], 'new_evidence_excluded_by_budget')
        self.assertEqual(len(self.requests), 1)

    def test_index_change_is_error(self):
        from rag_app.answering import search_documents
        count = 0
        def changed(*args, **kwargs):
            nonlocal count
            count += 1
            result = search_documents(*args, **kwargs)
            if count == 2:
                kwargs['snapshot']['index_id'] = 'changed-index'
            return result
        with patch('rag_app.answering.search_documents', side_effect=changed):
            r = self.ask()
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(len(self.requests), 1)

    def test_first_source_invalidation_clears_history(self):
        settings = {'document_ids': [self.doc], 'retrieval_mode': 'lexical', 'generation_strategy': 'fixed_retry'}
        self.client.get('/conversations')
        conversation = self.client.post('/conversations', json=settings).json()
        r = self.ask(conversation_id=conversation['id'])
        self.assertEqual(r.status_code, 200, r.text)
        # The final answer cites only page 2; page 1 was used by the first model.
        self.assertEqual({c['page_number'] for c in r.json()['citations']}, {2})
        with self.app.state.store.connection() as connection:
            connection.execute('UPDATE pages SET text=? WHERE document_id=? AND page_number=1', ('changed original', self.doc))
        saved = self.client.get('/conversations/' + conversation['id']).json()
        self.assertEqual(saved['turns'][0]['status'], 'source_invalid')


    def test_cancel_during_second_read_keeps_gate_and_late_trace(self):
        from rag_app.answering import search_documents
        from rag_app.lifecycle import DocumentBusy
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        reads = []
        def search(*args, **kwargs):
            reads.append(1)
            if len(reads) == 2:
                entered.set()
                try:
                    if not release.wait(4):
                        raise AssertionError('blocked read not released')
                    return search_documents(*args, **kwargs)
                finally:
                    finished.set()
            return search_documents(*args, **kwargs)
        try:
            with patch('rag_app.answering.search_documents', side_effect=search), ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.ask)
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.client.request('DELETE', '/model-session', json={}).status_code, 200)
                response = pending.result(3)
                self.assertEqual(response.status_code, 409, response.text)
                before = self.trace(response)
                with self.assertRaises(DocumentBusy):
                    with self.app.state.store.gate.exclusive():
                        pass
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(self.trace(response), before)
            self.assertEqual(len(self.requests), 1)
            with self.app.state.store.gate.exclusive():
                pass
        finally:
            release.set()

    def test_cancel_during_second_model_no_half_answer(self):
        started = threading.Event()
        transport = self.app.state.model_client.client._transport
        original = transport.handle_async_request
        async def delayed(request):
            if len(self.requests) == 1:
                started.set()
                await asyncio.Event().wait()
            return await original(request)
        with patch.object(transport, 'handle_async_request', side_effect=delayed), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.ask)
            self.assertTrue(started.wait(3))
            self.client.request('DELETE', '/model-session', json={})
            response = pending.result(3)
        self.assertEqual(response.status_code, 409, response.text)
        gen = self.trace(response)['generation']
        self.assertEqual(len(gen['rounds']), 2)
        self.assertEqual(gen['retry']['stop_reason'], 'MODEL_CALL_CANCELLED')
        self.assertEqual(gen['known_usage'], {'input_tokens': 100, 'output_tokens': 20})
        self.assertIsNone(self.trace(response)['business_response'])

    def test_default_and_search_do_not_enable_retry(self):
        self.responses = [answered()]
        r = self.ask(generation_strategy='fixed')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn('retry', r.json()['generation'])
        self.assertNotIn('retry_plan', self.requests[0]['messages'][0]['content'])
        r = self.client.post('/search', json={'question': 'ZX768', 'document_ids': [self.doc]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.requests), 1)


class RetryPlanTests(unittest.TestCase):
    def test_strict_plan_fields_and_known_citations(self):
        sent = [{'citation_id': 1, 'quote': 'PoolGuard'}]
        for mutate in (lambda p: p['retry_plan'].update(query='unsafe'),
                       lambda p: p['retry_plan'].update(missing_sections=['steps', 'steps']),
                       lambda p: p.update(outcome='answered'),
                       lambda p: p['retry_plan']['anchors'][0].update(citation_id=True)):
            p = insufficient()
            mutate(p)
            with self.assertRaises(InvalidGroundedResponse):
                plan_query(p, sent)

    def test_merge_containment_and_distinct_sources(self):
        def c(doc, page, quote, ident=1):
            return dict(document_id=doc, page_number=page, quote=quote, citation_id=ident)
        first = [c('a', 1, 'PoolGuard original')]
        merged, new = merge_evidence(first, [c('a', 1, 'original'), c('b', 1, 'PoolGuard original'), c('a', 2, 'recovery')], [1])
        self.assertEqual([x['citation_id'] for x in merged], [1, 2, 3])
        self.assertEqual(new, {2, 3})
