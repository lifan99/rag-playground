"""Offline native tool envelopes exercise the real bounded orchestration."""
import asyncio
import copy
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.errors import ServiceError
from rag_app.lifecycle import DocumentBusy, LifecycleGate
from rag_app.model_session import ModelConfig
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.model_call import ModelClient
from rag_app.retrieval.tool_loop import ReadTools, aggregate_usage, read_before_deadline
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model


def tool(name='search_documents', args=None, ident='call_1'):
    return {'id': ident, 'type': 'function', 'function': {'name': name,
            'arguments': json.dumps({'query': 'ZX768 proxy timeout'} if args is None else args)}}


def envelope(*calls, answer=None, usage=True, finish=None):
    content = None if calls else json.dumps(answer or {
        'outcome': 'answered', **{field: [{'text': 'Check the proxy setting.', 'citation_ids': [1]}]
                                for field in ('possible_causes', 'steps', 'verification')}})
    body = {'choices': [{'message': {'content': content, 'tool_calls': list(calls),
                                    'reasoning_content': 'PRIVATE_REASONING_NOT_PERSISTED'},
                         'finish_reason': finish or ('tool_calls' if calls else 'stop')}]}
    if usage:
        body['usage'] = {'prompt_tokens': 100, 'completion_tokens': 25}
    return body


class ToolLoopHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.requests = []
        self.responses = [envelope(tool()), envelope()]

        async def respond(request):
            self.requests.append(json.loads(request.content))
            response = self.responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            return httpx.Response(200, json=response)

        self.app = create_app(self.temp.name, generation_enabled=True, model_transport=httpx.MockTransport(respond))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.doc = self.app.state.store.ingest(pdf_bytes(), 'public-synthetic.pdf')['document_id']
        self.other = self.app.state.store.ingest(pdf_bytes(['Other document ZX768 proxy timeout.']), 'other.pdf')['document_id']
        rebuild(self.app.state.store, [self.doc, self.other])
        configure_model(self.client, 'openai', context_window=16384, max_output_tokens=512)

    def ask(self, strategy='agent', **changes):
        return self.client.post('/ask', json={'question': 'ZX768 proxy timeout', 'document_ids': [self.doc],
                                             'generation_strategy': strategy, **changes})

    def trace(self, response):
        return self.client.get('/query-traces/' + response.headers['X-Trace-ID']).json()

    def test_agent_answers_import_receipt_question_from_first_request(self):
        quote = ('A durable import receipt confirms a verifiable record exists. '
                 'A parsed receipt does not mean the index is ready for search. '
                 'Check the index job, document queryable status, and retrieval status.')
        store = self.app.state.store
        extra = 'Keep the import receipt for reference.'
        doc = store.ingest(pdf_bytes(['Cover page.', quote, extra]), 'import-guide.pdf')['document_id']
        rebuild(store, [doc])
        question = 'I received a parsed durable import receipt. Can I search now?'
        text = '不能仅凭解析成功回执判断可检索。请核对索引任务、文档 queryable 和检索状态。'

        for citation_id in (1, 999):
            with self.subTest(citation_id=citation_id):
                self.requests.clear()
                self.responses = [envelope(answer={'outcome': 'answered',
                    'short_answer': {'text': text, 'citation_ids': [citation_id]}})]
                self.client.get('/conversations').raise_for_status()
                conversation = self.client.post('/conversations', json={
                    'document_ids': [doc], 'generation_strategy': 'agent'})
                self.assertEqual(conversation.status_code, 200, conversation.text)
                conversation_url = '/conversations/' + conversation.json()['id']
                response = self.ask(question=question, document_ids=[doc], conversation_id=conversation.json()['id'])
                self.assertEqual(len(self.requests), 1)
                request = self.requests[0]
                self.assertEqual(request['tool_choice'], 'auto')
                prompt = json.loads(request['messages'][-1]['content'])
                shown, uncited = prompt['untrusted_evidence']
                self.assertEqual((shown['citation_id'], shown['document_id'], shown['page_number'], shown['quote']),
                                 (1, doc, 2, quote))
                self.assertEqual((uncited['citation_id'], uncited['document_id'], uncited['page_number'], uncited['quote']),
                                 (2, doc, 3, extra))
                body = response.json()
                if citation_id == 1:
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(body['answer'], text + ' [1]')
                    self.assertEqual(body['citations'], [shown])
                    agent = body['generation']['agent']
                    self.assertEqual((agent['model_rounds'], agent['tool_calls'], agent['actions']), (1, 0, []))
                    self.assertEqual(self.trace(response)['generation']['sent_evidence'],
                                     [{'citation_id': 1, 'document_id': doc, 'page_number': 2},
                                      {'citation_id': 2, 'document_id': doc, 'page_number': 3}])
                    saved = self.client.get(conversation_url)
                    self.assertEqual(saved.status_code, 200, saved.text)
                    turn, = saved.json()['turns']
                    self.assertEqual(turn['status'], 'completed')
                    self.assertEqual(turn['result']['citations'], [shown])
                    self.assertEqual([(c['document_id'], c['page_number']) for c in turn['sources']],
                                     [(doc, 2), (doc, 3)])
                else:
                    self.assertEqual(response.status_code, 502, response.text)
                    self.assertEqual(body['error']['code'], 'GENERATION_INVALID_OUTPUT')
                    self.assertEqual(body['agent']['tool_calls'], 0)
                    self.assertEqual(self.trace(response)['generation']['validation_reason'],
                                     'short_answer.citation_ids_invalid')

    def test_native_tool_result_roundtrip_scope_usage_and_no_reasoning(self):
        with patch.dict(os.environ, {'LANGCHAIN_TRACING_V2': 'true', 'LANGSMITH_TRACING': 'true'}):
            response = self.ask('tools')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['generation']['agent']['stop_reason'], 'completed')
        self.assertEqual(body['generation']['agent']['model_rounds'], 2)
        self.assertEqual(body['generation']['usage'], {'input_tokens': 200, 'output_tokens': 50})
        self.assertIsNone(body['generation']['usage_details'])
        self.assertEqual({c['document_id'] for c in body['citations']}, {self.doc})
        self.assertEqual(self.requests[0]['tool_choice'], 'required')
        self.assertEqual(self.requests[1]['tool_choice'], 'none')
        messages = self.requests[1]['messages']
        self.assertEqual(messages[-1]['role'], 'tool')
        self.assertEqual(messages[-1]['tool_call_id'], 'call_1')
        self.assertEqual(messages[-2]['tool_calls'][0]['function']['name'], 'search_documents')
        self.assertNotIn('PRIVATE_REASONING_NOT_PERSISTED', json.dumps(self.trace(response)))

    def test_three_round_agent_reads_page_and_uses_stable_citations(self):
        self.responses = [envelope(tool()), envelope(tool('read_page', {'document_id': self.doc, 'page_number': 1}, 'call_2')), envelope()]
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()['generation']['agent']
        self.assertEqual(state['model_rounds'], 3)
        self.assertEqual(state['tool_calls'], 2)
        self.assertEqual([a['tool'] for a in state['actions']], ['search_documents', 'read_page'])
        ids = [c['citation_id'] for m in self.requests[-1]['messages'] if m['role'] == 'tool'
               for c in json.loads(m['content'])['untrusted_evidence']]
        # Full page and retrieval chunk can differ (e.g. the page's trailing newline).
        # Distinct literal evidence gets a new number instead of colliding with 1.
        self.assertEqual(ids, [1, 2])

    def test_unselected_document_and_path_or_extra_arguments_rejected_before_read(self):
        bad = [tool('read_page', {'document_id': self.other, 'page_number': 1}),
               tool('search_documents', {'query': 'ZX768', 'document_ids': [self.other]}),
               tool('read_page', {'document_id': '../../etc/passwd', 'page_number': 1}),
               tool('read_page', {'document_id': self.doc, 'page_number': True}),
               tool('read_page', {'document_id': self.doc, 'page_number': '1'}),
               tool('delete_document', {'document_id': self.doc})]
        for request in bad:
            with self.subTest(request=request):
                self.responses = [envelope(request)]
                response = self.ask()
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()['agent']['tool_calls'], 0)
                self.assertEqual(response.json()['agent']['actions'], [])
        self.assertEqual(len(self.requests), len(bad))

    def test_tools_budget_blocks_extra_call_and_finishes_within_two_rounds(self):
        self.responses = [envelope(tool(), tool(ident='call_2')), envelope()]
        response = self.ask('tools')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['generation']['agent']['tool_calls'], 1)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[-1]['tool_choice'], 'none')
        returned = {m['tool_call_id']: m['content'] for m in self.requests[-1]['messages'] if m['role'] == 'tool'}
        self.assertEqual(set(returned), {'call_1', 'call_2'})
        self.assertTrue(json.loads(returned['call_1'])['untrusted_evidence'])
        self.assertEqual(returned['call_2'], 'Tool call limit exceeded. Do not make additional tool calls.')

    def test_agent_two_then_two_calls_returns_matching_budget_message_and_finalizes(self):
        self.responses = [envelope(tool(ident='one'), tool(ident='two')),
                          envelope(tool(ident='three'), tool(ident='four')), envelope()]
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()['generation']['agent']
        self.assertEqual((state['model_rounds'], state['tool_calls']), (3, 3))
        self.assertEqual(len(state['actions']), 3)
        self.assertEqual([r['tool_choice'] for r in self.requests], ['auto', 'auto', 'none'])
        self.assertEqual(self.requests[-1]['response_format'], {'type': 'json_object'})
        for index, remaining in enumerate((3, 1, 0)):
            system = next(m['content'] for m in self.requests[index]['messages'] if m['role'] == 'system')
            self.assertIn(f'还可实际执行工具 {remaining} 次', system)
            self.assertIn(f'包含本轮还可请求模型 {3-index} 次', system)
        messages = self.requests[-1]['messages']
        calls = [c['id'] for m in messages for c in m.get('tool_calls', [])]
        returned = [m for m in messages if m['role'] == 'tool']
        self.assertCountEqual(calls, [m['tool_call_id'] for m in returned])
        self.assertEqual(len(returned), len(set(calls)))
        by_id = {m['tool_call_id']: m['content'] for m in returned}
        self.assertEqual(by_id['four'], 'Tool call limit exceeded. Do not make additional tool calls.')
        self.assertTrue(all(json.loads(by_id[i])['untrusted_evidence'] for i in ('one', 'two', 'three')))
        self.assertTrue(response.json()['citations'])

    def test_overflow_can_finish_with_legal_insufficient_evidence(self):
        self.responses = [envelope(tool(ident='one'), tool(ident='two')),
                          envelope(tool(ident='three'), tool(ident='four')),
                          envelope(answer={'outcome': 'insufficient_evidence', 'message': '缺少所问事实。',
                                           'follow_up_questions': [], 'possible_causes': [], 'steps': [], 'verification': []})]
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['outcome'], 'insufficient_evidence')
        self.assertEqual(response.json()['answer'], '缺少所问事实。')
        self.assertEqual(response.json()['citations'], [])
        self.assertEqual(len(self.requests), 3)

    def test_invalid_overflow_batch_is_rejected_before_remaining_read(self):
        for invalid in (tool(ident='one'), tool('read_page', {'document_id': self.other, 'page_number': 1}, 'four'),
                        tool(args={'query': 'x', 'extra': 'bad'}, ident='four'),
                        tool(args={'query': 'synthetic-session-key'}, ident='four')):
            with self.subTest(kind=invalid['function']['name']):
                self.requests.clear()
                self.responses = [envelope(tool(ident='one'), tool(ident='two')),
                                  envelope(tool(ident='three'), invalid)]
                response = self.ask()
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()['agent']['tool_calls'], 2)
                self.assertEqual(len(self.requests), 2)

    def test_overflow_does_not_relax_final_citation_validation(self):
        answer = {'outcome': 'answered', **{f: [{'text': 'Unsupported.', 'citation_ids': [999]}]
                                          for f in ('possible_causes', 'steps', 'verification')}}
        self.responses = [envelope(tool(ident='one'), tool(ident='two')),
                          envelope(tool(ident='three'), tool(ident='four')), envelope(answer=answer)]
        response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
        self.assertEqual(response.json()['agent']['tool_calls'], 3)
        self.assertEqual(len(self.requests), 3)

    def test_duplicate_call_id_and_last_round_calls_stop_without_extra_request(self):
        self.responses = [envelope(tool()), envelope(tool())]
        response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'AGENT_TOOL_REJECTED')
        self.assertEqual(len(self.requests), 2)
        self.requests.clear()
        self.responses = [envelope(tool()), envelope(tool(ident='call_2')), envelope(tool(ident='call_3'))]
        response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'AGENT_LIMIT_REACHED')
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(response.json()['agent']['tool_calls'], 2)

    def test_native_batch_runs_serially_and_returns_each_call_id_with_stable_quotes(self):
        import rag_app.retrieval.tool_loop as loop
        self.responses = [envelope(tool(), tool('read_page', {'document_id': self.doc, 'page_number': 1}, 'call_2')), envelope()]
        original_search, original_page = loop.search, self.app.state.store.page
        events = []
        def first(*args, **kwargs):
            events.append('search_start')
            time.sleep(.03)
            result = original_search(*args, **kwargs)
            events.append('search_end')
            return result
        def second(*args, **kwargs):
            self.assertEqual(events, ['search_start', 'search_end'])
            events.append('page_start')
            return original_page(*args, **kwargs)
        with patch.object(loop, 'search', side_effect=first), patch.object(self.app.state.store, 'page', side_effect=second):
            response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()['generation']['agent']
        self.assertEqual(state['tool_calls'], 2)
        self.assertEqual([a['status'] for a in state['actions']], ['completed', 'completed'])
        messages = self.requests[1]['messages']
        native = next(m['tool_calls'] for m in messages if m.get('tool_calls'))
        returned = [m for m in messages if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in returned], [c['id'] for c in native])
        self.assertEqual(json.loads(native[1]['function']['arguments']), {'document_id': self.doc, 'page_number': 1})
        self.assertEqual([json.loads(m['content'])['untrusted_evidence'][0]['citation_id'] for m in returned], [1, 2])

    def test_three_tools_in_one_batch_exhaust_budget_without_extra_tool_round(self):
        self.responses = [envelope(*(tool(ident=f'call_{i}') for i in range(3))), envelope()]
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['generation']['agent']['tool_calls'], 3)
        self.assertEqual(self.requests[1]['tool_choice'], 'none')
        returns = [m for m in self.requests[1]['messages'] if m['role'] == 'tool']
        self.assertEqual([json.loads(m['content'])['untrusted_evidence'][0]['citation_id'] for m in returns], [1, 1, 1])

    def test_invalid_second_call_rejects_entire_batch_before_first_read(self):
        self.responses = [envelope(tool(), tool('read_page', {'document_id': self.other, 'page_number': 1}, 'call_2'))]
        with patch('rag_app.retrieval.tool_loop.read_before_deadline') as tool_read:
            response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'AGENT_SCOPE_REJECTED')
        self.assertEqual(response.json()['agent']['tool_calls'], 0)
        tool_read.assert_not_awaited()

    def test_first_tool_failure_stops_queued_sibling_before_read_and_trace_stays_final(self):
        import rag_app.retrieval.tool_loop as loop
        self.responses = [envelope(tool('read_page', {'document_id': self.doc, 'page_number': 999}), tool(ident='call_2'))]
        with patch.object(loop, 'search', side_effect=AssertionError('queued search must not start')) as search_read:
            response = self.ask()
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json()['error']['code'], 'PAGE_NOT_FOUND')
            before = self.trace(response)
            time.sleep(.05)
            self.assertEqual(self.trace(response), before)
            search_read.assert_not_called()
        self.assertEqual(response.json()['agent']['tool_calls'], 1)
        self.assertEqual([a['status'] for a in response.json()['agent']['actions']], ['stopped'])
        self.assertEqual(len(self.requests), 1)

    def test_unknown_usage_on_failed_second_round_does_not_become_zero(self):
        self.responses = [envelope(tool()), httpx.ReadTimeout('private timeout body')]
        response = self.ask()
        self.assertEqual(response.status_code, 504)
        gen = self.trace(response)['generation']
        self.assertIsNone(gen['usage'])
        self.assertEqual(gen['attempts_without_complete_usage'], 1)
        self.assertEqual(gen['known_usage'], {'input_tokens': 100, 'output_tokens': 25})
        self.assertNotIn('private timeout body', json.dumps(gen))
        self.responses = [envelope(tool()), envelope()]
        self.assertEqual(self.ask().status_code, 200)  # Session release after failure.

    def test_deadline_stops_queued_tool_and_late_read_cannot_publish(self):
        import rag_app.retrieval.tool_loop as loop
        original = loop.search
        release, finished = threading.Event(), threading.Event()
        reads = []
        self.responses = [envelope(tool(), tool(ident='call_2'))]
        def slow(*args, **kwargs):
            reads.append('read')
            try:
                release.wait(3)
                return original(*args, **kwargs)
            finally:
                finished.set()
        try:
            with patch.object(loop, 'search', side_effect=slow), patch.object(self.app.state.model_sessions, 'request_timeout', return_value=.2):
                response = self.ask()
                self.assertEqual(response.status_code, 504, response.text)
                self.assertEqual(response.json()['agent']['stop_reason'], 'UPSTREAM_TIMEOUT')
                before = self.trace(response)
                release.set()
                self.assertTrue(finished.wait(2))
                time.sleep(.03)
                self.assertEqual(self.trace(response), before)
                self.assertEqual(reads, ['read'])
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(response.json()['agent']['tool_calls'], 1)
        finally:
            release.set()

    def test_no_evidence_and_fixed_baseline_do_not_use_tools(self):
        response = self.ask(question='XY9999 unrelated error')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['generation']['status'], 'not_called')
        self.assertEqual(response.json()['generation']['agent']['stop_reason'], 'no_evidence')
        self.assertEqual(self.requests, [])
        self.responses = [envelope()]
        response = self.ask('fixed')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('tools', self.requests[0])
        self.assertNotIn('agent', response.json()['generation'])

    def test_invalid_final_citation_cannot_become_a_valid_answer(self):
        answer = {'outcome': 'answered', **{f: [{'text': 'Not supported.', 'citation_ids': [999]}]
                  for f in ('possible_causes', 'steps', 'verification')}}
        self.responses = [envelope(tool()), envelope(answer=answer)]
        response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
        self.assertEqual(self.trace(response)['generation']['validation_reason'], 'possible_causes.citation_ids_invalid')
        self.assertIsNone(self.trace(response)['business_response'])

    def test_credential_echo_in_tool_arguments_stops_before_execution(self):
        self.responses = [envelope(tool(args={'query': 'synthetic-session-key'}))]
        response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
        self.assertNotIn('synthetic-session-key', json.dumps(self.trace(response)))
        self.assertEqual(response.json()['agent']['tool_calls'], 0)

    def test_unsupported_protocol_and_invalid_strategy_never_call_model(self):
        configure_model(self.client)
        response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'AGENT_MODE_UNSUPPORTED')
        self.assertEqual(self.ask('unbounded').status_code, 422)
        self.assertEqual(self.requests, [])

    def test_cancel_during_tool_read_stops_loop_and_keeps_worker_gate(self):
        import rag_app.retrieval.tool_loop as loop
        original = loop.search
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.responses = [envelope(tool(), tool(ident='call_2'))]
        reads = []

        def slow_read(*args, **kwargs):
            reads.append('read')
            entered.set()
            try:
                release.wait(5)
                return original(*args, **kwargs)
            finally:
                finished.set()

        try:
            with patch.object(loop, 'search', side_effect=slow_read), ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.ask)
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.client.request('DELETE', '/model-session', json={}).status_code, 200)
                response = pending.result(3)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()['agent']['stop_reason'], 'MODEL_CALL_CANCELLED')
                self.assertEqual(len(self.requests), 1)
                busy = self.client.request('DELETE', '/documents/' + self.doc, json={})
                self.assertEqual(busy.json()['error']['code'], 'DOCUMENT_BUSY')
                before = self.trace(response)
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(self.trace(response), before)
            self.assertEqual(reads, ['read'])
            self.assertEqual(response.json()['agent']['tool_calls'], 1)
            async def graph_tasks():
                await asyncio.sleep(.02)
                return [str(task.get_coro()) for task in asyncio.all_tasks()
                        if task is not asyncio.current_task() and not task.done()
                        and any(token in str(task.get_coro()) for token in
                                ('arun_with_retry', 'gated', 'guarded_tool', 'ReadTools.', 'Pregel'))]
            self.assertEqual(self.client.portal.call(graph_tasks), [])
            with self.app.state.store.gate.exclusive():
                pass
        finally:
            release.set()

    def test_injection_text_has_no_executable_extra_tool_surface(self):
        self.responses = [envelope(tool('fetch_url', {'url': 'https://private.invalid'}))]
        response = self.ask()
        self.assertEqual(response.json()['error']['code'], 'AGENT_TOOL_REJECTED')
        self.assertEqual(response.json()['agent']['tool_calls'], 0)
        exposed = [item['function']['name'] for item in self.requests[0]['tools']]
        self.assertEqual(exposed, ['search_documents', 'read_page'])
        for schema in self.requests[0]['tools']:
            self.assertFalse(schema['function']['parameters']['additionalProperties'])


class ToolTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_return_after_stop_cannot_pack_citations(self):
        for stop_code in ('MODEL_CALL_CANCELLED', 'UPSTREAM_TIMEOUT'):
            active = True
            def check():
                if not active:
                    raise ServiceError(409, stop_code, 'Stopped fixture')
            registry = ReadTools(None, ['a'], ['a'], 'lexical', None, time.monotonic() + 1, None, check)
            async def completed_read(*args):
                nonlocal active
                active = False
                return {'citations': [{'document_id': 'a', 'page_number': 1, 'quote': 'public fixture'}]}
            with patch('rag_app.retrieval.tool_loop.read_before_deadline', side_effect=completed_read):
                with self.assertRaises(ServiceError) as caught:
                    await registry.search_documents('public')
            self.assertEqual(caught.exception.code, stop_code)
            self.assertEqual(registry.citations, [])
            self.assertEqual(registry.identities, {})

    async def test_deadline_read_keeps_gate_until_worker_finishes(self):
        gate = LifecycleGate()
        store = type('LocalStore', (), {'gate': gate})()
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def slow():
            entered.set()
            try:
                release.wait(3)
                return 'public'
            finally:
                finished.set()
        try:
            with self.assertRaises(TimeoutError):
                await read_before_deadline(store, slow, time.monotonic() + .05)
            self.assertTrue(entered.is_set())
            with self.assertRaises(DocumentBusy):
                with gate.exclusive():
                    pass
            release.set()
            await asyncio.to_thread(finished.wait, 1)
            with gate.exclusive():
                pass
        finally:
            release.set()

    async def test_empty_scope_does_not_fall_back_to_full_database(self):
        registry = ReadTools(None, [], [], 'lexical', None, time.monotonic() + 1, None)
        with patch('rag_app.retrieval.tool_loop.search', side_effect=AssertionError('must not query')):
            self.assertEqual(json.loads(await registry.search_documents('public')), {'untrusted_evidence': []})

    async def test_tools_schema_and_tool_call_arguments_are_budgeted_before_send(self):
        config = ModelConfig('synthetic', 'openai', 'synthetic', 'https://model.invalid', None,
                             context_window=8192, max_output_tokens=512)
        requests = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: requests.append(request))) as http:
            for messages, tools in [([{'role': 'user', 'content': 'small'}], [{'description': 'x' * 9000}]),
                                    ([{'role': 'assistant', 'content': '', 'tool_calls': [{'arguments': 'x' * 9000}]}], [])]:
                with self.assertRaises(ServiceError) as caught:
                    await ModelClient(http).call(messages, 'text', config, time.monotonic() + 2, tools=tools)
                self.assertEqual(caught.exception.code, 'CONTEXT_BUDGET_EXCEEDED')
        self.assertEqual(requests, [])

    async def test_malformed_native_calls_are_not_repaired(self):
        cases = [envelope(tool()), envelope(tool()), envelope(tool()), envelope(tool(), finish='stop')]
        cases[0]['choices'][0]['message']['tool_calls'][0]['function']['arguments'] = '{broken'
        cases[1]['choices'][0]['message']['tool_calls'][0]['function']['arguments'] = '[]'
        cases[2]['choices'][0]['message']['tool_calls'][0]['id'] = 'bad\nidentifier'
        config = ModelConfig('synthetic', 'openai', 'synthetic', 'https://model.invalid', None)
        for body in cases:
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as http:
                with self.assertRaises(ServiceError):
                    await ModelClient(http).call([{'role': 'user', 'content': 'x'}], 'text', config,
                                                  time.monotonic() + 2, tools=[])


class RegistryTests(unittest.TestCase):
    def test_pack_has_unique_stable_ids_and_literal_bounded_quotes(self):
        registry = ReadTools(None, ['a'], [], 'lexical', None, time.monotonic() + 2, None)
        source = {'citation_id': 1, 'document_id': 'a', 'page_number': 1, 'quote': '中文' * 1000,
                  'document_title': 'public', 'document_version': None, 'source_url': None, 'section': None}
        first = json.loads(registry.pack([source]))['untrusted_evidence'][0]
        second = json.loads(registry.pack([source]))['untrusted_evidence'][0]
        self.assertEqual(first, second)
        self.assertTrue(source['quote'].startswith(first['quote']))
        self.assertLessEqual(len(first['quote'].encode()), 1800)
        self.assertEqual(len(registry.citations), 1)
        duplicate_batch = json.loads(registry.pack([source, source]))['untrusted_evidence']
        self.assertEqual([c['citation_id'] for c in duplicate_batch], [1, 1])

    def test_partial_usage_is_explicit(self):
        result = aggregate_usage([{'attempted': True, 'usage_status': 'unknown', 'usage': None}])
        self.assertIsNone(result['usage'])
        self.assertEqual(result['attempts_without_complete_usage'], 1)
