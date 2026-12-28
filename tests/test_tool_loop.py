"""Offline native tool envelopes exercise the real bounded orchestration."""
import asyncio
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


def hop(fact='FLINT relay', need='diagnostic', *, citation_id=1, ident='call_1'):
    return tool(args={'citation_id': citation_id, 'fact': fact, 'need': need}, ident=ident)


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
    document_pages = [
        'ZX768 proxy timeout identifies the FLINT relay.',
        'FLINT relay diagnostic requires the MICA gauge.',
        'MICA gauge validation requires a square green reading.',
    ]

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

        self.app = create_app(self.temp.name, generation_enabled=True, detailed_traces=True,
                              model_transport=httpx.MockTransport(respond))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        # Other suites reuse this setup with the standard PDF fixture.
        document = pdf_bytes(getattr(self, 'document_pages', None))
        self.doc = self.app.state.store.ingest(document, 'public-synthetic.pdf')['document_id']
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

    def test_agent_uses_each_discovery_in_the_next_query_and_keeps_page_citations(self):
        from rag_app import answering
        self.responses = [
            envelope(hop()),
            envelope(hop('MICA gauge', 'validation', citation_id=2, ident='call_2')),
            envelope(answer={'outcome': 'answered', **{
                name: [{'text': text, 'citation_ids': [citation_id]}]
                for name, text, citation_id in (
                    ('possible_causes', 'This is the FLINT relay.', 1),
                    ('steps', 'Use the MICA gauge.', 2),
                    ('verification', 'Check for a square green reading.', 3),
                )}}),
        ]
        with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
            response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([call.args[1] for call in search.call_args_list],
                         ['ZX768 proxy timeout', 'FLINT relay diagnostic', 'MICA gauge validation'])
        body = response.json()
        self.assertEqual([(c['citation_id'], c['document_id'], c['page_number']) for c in body['citations']],
                         [(1, self.doc, 1), (2, self.doc, 2), (3, self.doc, 3)])
        for marker, phrase in enumerate(('FLINT relay', 'MICA gauge', 'square green reading'), 1):
            self.assertIn(phrase, body['citations'][marker - 1]['quote'])
            self.assertIn(f'[{marker}]', body['answer'])
        state = body['generation']['agent']
        self.assertEqual((state['model_rounds'], state['tool_calls']), (3, 2))
        self.assertEqual([a['status'] for a in state['actions']], ['completed', 'completed'])

    def test_agent_can_follow_a_new_relation_between_previously_named_candidates(self):
        from rag_app import answering

        question = 'For E15 which relay is selected, Amber or Cobalt, and what confirms a replacement?'
        fact = 'E15: selected relay Amber'
        procedure = 'Amber acceptance: three green pulses.'
        store = self.app.state.store
        doc = store.ingest(pdf_bytes([fact + '.', procedure]), 'relay-selection.pdf')['document_id']
        rebuild(store, [doc])

        # Repeating every term of the original question adds nothing, even with a true fact.
        self.responses = [envelope(hop(fact, 'for which is or Cobalt and what confirms a replacement'))]
        with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
            repeated = self.ask(question=question, document_ids=[doc])
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()['generation']['agent']['stop_reason'], 'no_new_fact')
        self.assertEqual([call.args[1] for call in search.call_args_list], [question])

        # Both part names were known. Only the first page establishes which part E15 selects.
        self.requests.clear()
        self.responses = [envelope(hop(fact, 'acceptance')),
                          envelope(answer={'outcome': 'answered',
                              'possible_causes': [{'text': fact, 'citation_ids': [1]}],
                              'steps': [{'text': procedure, 'citation_ids': [2]}],
                              'verification': [{'text': 'Count three green pulses.', 'citation_ids': [2]}]})]
        with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
            result = self.ask(question=question, document_ids=[doc])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([s['quote'] for s in json.loads(self.requests[0]['messages'][-1]['content'])['untrusted_evidence']],
                         [fact + '.'])
        self.assertEqual([call.args[1] for call in search.call_args_list], [question, fact + ' acceptance'])
        body = result.json()
        self.assertEqual(body['generation']['agent']['stop_reason'], 'answered')
        self.assertEqual([(s['document_id'], s['page_number'], s['quote']) for s in body['citations']],
                         [(doc, 1, fact + '.'), (doc, 2, procedure)])
        self.assertIn(procedure + ' [2]', body['answer'])

    def test_agent_rejects_unavailable_tools_or_invalid_anchors_before_another_read(self):
        from rag_app import answering
        bad = [
            tool('read_page', {'document_id': self.other, 'page_number': 1}),
            tool('read_page', {'document_id': self.doc, 'page_number': 1}),
            tool('delete_document', {'document_id': self.doc}),
            tool(args={'query': 'ZX768'}),
            tool(args={'citation_id': 1, 'fact': 'FLINT relay', 'need': 'diagnostic', 'document_ids': [self.other]}),
            hop(citation_id=2), hop(citation_id=True), hop(citation_id='1'), hop('imaginary component'),
        ]
        for request in bad:
            with self.subTest(request=request):
                self.responses = [envelope(request)]
                with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
                    response = self.ask()
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()['error']['code'], 'AGENT_TOOL_REJECTED')
                self.assertEqual([call.args[1] for call in search.call_args_list], ['ZX768 proxy timeout'])
                self.assertEqual(response.json()['agent']['actions'], [])

    def test_legacy_tools_keep_read_page_scoped_to_discovered_documents(self):
        self.responses = [envelope(tool('read_page', {'document_id': self.doc, 'page_number': 1})), envelope()]
        response = self.ask('tools')
        self.assertEqual(response.status_code, 200, response.text)
        cited, = response.json()['citations']
        self.assertEqual((cited['document_id'], cited['page_number']), (self.doc, 1))
        self.assertIn('FLINT relay', cited['quote'])
        for doc, page, code in ((self.other, 1, 'AGENT_SCOPE_REJECTED'),
                                (self.doc, True, 'AGENT_TOOL_REJECTED'),
                                (self.doc, '1', 'AGENT_TOOL_REJECTED'),
                                ('../../etc/passwd', 1, 'AGENT_TOOL_REJECTED'),
                                (self.doc, 999, 'PAGE_NOT_FOUND')):
            with self.subTest(doc=doc, page=page):
                self.responses = [envelope(tool('read_page', {'document_id': doc, 'page_number': page}))]
                response = self.ask('tools')
                self.assertEqual(response.json()['error']['code'], code)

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

    def test_agent_rejects_independent_batch_before_running_any_query(self):
        from rag_app import answering
        self.responses = [envelope(hop(), hop(ident='call_2'))]
        with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
            response = self.ask()
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()['error']['code'], 'AGENT_TOOL_REJECTED')
        self.assertEqual([call.args[1] for call in search.call_args_list], ['ZX768 proxy timeout'])
        self.assertEqual(response.json()['agent']['actions'], [])

    def test_agent_budget_stops_when_a_third_followup_would_be_needed(self):
        from rag_app import answering
        self.responses = [envelope(hop()),
                          envelope(hop('MICA gauge', 'validation', citation_id=2, ident='second')),
                          envelope(hop('square green reading', 'calibration', citation_id=3, ident='third'))]
        with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
            response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body['outcome'], body['citations']), ('insufficient_evidence', []))
        self.assertEqual(body['generation']['agent']['stop_reason'], 'query_budget')
        self.assertEqual([call.args[1] for call in search.call_args_list],
                         ['ZX768 proxy timeout', 'FLINT relay diagnostic', 'MICA gauge validation'])

    def test_empty_last_lookup_can_still_use_material_from_the_previous_hop(self):
        self.responses = [envelope(hop()),
                          envelope(hop('diagnostic requires', 'setup', citation_id=2, ident='second')),
                          envelope(answer={'outcome': 'answered', 'claims': [
                              {'text': 'The relay requires a MICA gauge.', 'citation_ids': [1, 2]}]})]
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['outcome'], 'answered')
        self.assertEqual([c['page_number'] for c in body['citations']], [1, 2])
        state = body['generation']['agent']
        self.assertEqual((state['model_rounds'], state['tool_calls']), (3, 2))
        last = self.requests[-1]
        self.assertEqual(last['tool_choice'], 'none')
        self.assertEqual([m['role'] for m in last['messages']], ['system', 'user'])
        payload = json.loads(last['messages'][-1]['content'])
        self.assertEqual(payload['question'], 'ZX768 proxy timeout')
        self.assertEqual([c['page_number'] for c in payload['untrusted_evidence']], [1, 2])

    def test_followup_fact_takes_precedence_over_punctuation_in_the_need(self):
        store = self.app.state.store
        doc = store.ingest(pdf_bytes(['WX305 points to XR712.', 'XR712 requires a silver pin.']),
                           'spec.pdf')['document_id']
        rebuild(store, [doc])
        self.responses = [envelope(hop('XR712', 'XR712/WX305 inspection')),
                          envelope(answer={'outcome': 'answered', 'claims': [
                              {'text': 'Use a silver pin.', 'citation_ids': [1, 2]}]})]
        response = self.ask(question='WX305', document_ids=[doc])
        self.assertEqual([c['page_number'] for c in response.json()['citations']], [1, 2])

    def test_a_new_single_word_name_survives_a_longer_followup_query(self):
        store = self.app.state.store
        doc = store.ingest(pdf_bytes(['TX875 points to Lilac.', 'Lilac uses a bronze clip.']),
                           'spec.pdf')['document_id']
        rebuild(store, [doc])
        self.responses = [envelope(hop('Lilac', 'hardware installation instructions')),
                          envelope(answer={'outcome': 'answered', 'claims': [
                              {'text': 'Lilac uses a bronze clip.', 'citation_ids': [1, 2]}]})]
        response = self.ask(question='TX875', document_ids=[doc])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({c['page_number'] for c in response.json()['citations']}, {1, 2})

    def test_model_judges_a_weak_match_in_either_scope_without_escaping_restrictions(self):
        store = self.app.state.store
        ident = store.ingest('本期画展暂未公布闭馆日期。'.encode(), '安排.txt')['document_id']
        rebuild(store, [ident])
        question = '画展售票窗口在哪里？'
        self.responses = [envelope(answer={'outcome': 'insufficient_evidence',
                          'message': '未提供售票处位置。', 'follow_up_questions': []}) for _ in range(4)]
        original = self.client.post('/search', json={'question': question, 'document_ids': [ident]})
        self.assertEqual(original.json()['citations'], [])
        for mode in ('fixed', 'agent'):
            restricted = self.ask(mode, question=question, document_ids=[self.other])
            self.assertEqual(restricted.json()['generation']['status'], 'not_called')
            self.assertEqual(self.ask(mode, question=question, document_ids=[]).status_code, 422)
            for ids in (None, [self.doc, self.other, ident]):
                response = self.ask(mode, question=question, document_ids=ids)
                self.assertEqual(response.json()['outcome'], 'insufficient_evidence')
                self.assertEqual(response.json()['answer'], '未提供售票处位置。')
                retrieval = self.trace(response)['retrieval']
                self.assertTrue(retrieval['candidates'][0]['single_term_fallback'])
                evidence = json.loads(self.requests[-1]['messages'][-1]['content'])['untrusted_evidence']
                self.assertEqual([item['quote'] for item in evidence], ['本期画展暂未公布闭馆日期。'])
        self.assertEqual(len(self.requests), 4)

    def test_agent_stops_on_old_fact_or_a_query_that_adds_no_new_evidence(self):
        from rag_app import answering
        for followup, reason, queries in (
            (hop('ZX768', 'next'), 'no_new_fact', ['ZX768 proxy timeout']),
            (hop('identifies', 'ZX768'), 'no_new_evidence', ['ZX768 proxy timeout', 'identifies ZX768']),
        ):
            with self.subTest(reason=reason):
                self.responses = [envelope(followup)]
                with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
                    response = self.ask()
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual((body['outcome'], body['citations']), ('insufficient_evidence', []))
                self.assertEqual(body['generation']['agent']['stop_reason'], reason)
                self.assertEqual([call.args[1] for call in search.call_args_list], queries)

    def test_agent_reusing_the_previous_fact_stops_without_another_query(self):
        from rag_app import answering
        self.responses = [envelope(hop()), envelope(hop('FLINT relay', 'different wording', ident='second'))]
        with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
            response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body['outcome'], body['citations']), ('insufficient_evidence', []))
        self.assertEqual(body['generation']['agent']['stop_reason'], 'no_new_fact')
        self.assertEqual([call.args[1] for call in search.call_args_list], ['ZX768 proxy timeout', 'FLINT relay diagnostic'])

    def test_model_can_abstain_after_a_retrieval_with_new_evidence(self):
        self.responses = [envelope(hop()), envelope(answer={
            'outcome': 'insufficient_evidence', 'message': 'The gauge calibration is missing.',
            'follow_up_questions': [],
        })]
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body['outcome'], body['answer'], body['citations']),
                         ('insufficient_evidence', 'The gauge calibration is missing.', []))
        self.assertEqual(body['generation']['agent']['tool_calls'], 1)

    def test_agent_duplicate_native_call_id_does_not_start_another_search(self):
        from rag_app import answering
        self.responses = [envelope(hop(ident='one')),
                          envelope(hop('MICA gauge', 'validation', citation_id=2, ident='one'))]
        with patch.object(answering, 'search_documents', wraps=answering.search_documents) as search:
            response = self.ask()
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()['error']['code'], 'AGENT_TOOL_REJECTED')
        self.assertEqual([call.args[1] for call in search.call_args_list], ['ZX768 proxy timeout', 'FLINT relay diagnostic'])

    def test_unknown_usage_on_failed_second_round_does_not_become_zero(self):
        self.responses = [envelope(hop()), httpx.ReadTimeout('private timeout body')]
        response = self.ask()
        self.assertEqual(response.status_code, 504)
        gen = self.trace(response)['generation']
        self.assertIsNone(gen['usage'])
        self.assertEqual(gen['attempts_without_complete_usage'], 1)
        self.assertEqual(gen['known_usage'], {'input_tokens': 100, 'output_tokens': 25})
        self.assertNotIn('private timeout body', json.dumps(gen))
        self.responses = [envelope(hop()), envelope()]
        self.assertEqual(self.ask().status_code, 200)  # Session release after failure.

    def test_deadline_stops_followup_and_late_read_cannot_publish(self):
        from rag_app import answering
        original = answering.search_documents
        release, finished = threading.Event(), threading.Event()
        reads = []
        self.responses = [envelope(hop())]
        def slow(*args, **kwargs):
            reads.append(args[1])
            if len(reads) == 1:
                return original(*args, **kwargs)
            try:
                release.wait(3)
                return original(*args, **kwargs)
            finally:
                finished.set()
        try:
            with patch.object(answering, 'search_documents', side_effect=slow), patch.object(self.app.state.model_sessions, 'request_timeout', return_value=.2):
                response = self.ask()
                self.assertEqual(response.status_code, 504, response.text)
                self.assertEqual(response.json()['agent']['stop_reason'], 'UPSTREAM_TIMEOUT')
                before = self.trace(response)
                release.set()
                self.assertTrue(finished.wait(2))
                time.sleep(.03)
                self.assertEqual(self.trace(response), before)
                self.assertEqual(reads, ['ZX768 proxy timeout', 'FLINT relay diagnostic'])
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
        for hops in ((hop(),), (hop(), hop('MICA gauge', 'validation', citation_id=2, ident='second'))):
            with self.subTest(followups=len(hops)):
                self.responses = [*(envelope(call) for call in hops), envelope(answer=answer)]
                response = self.ask()
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
                self.assertEqual(self.trace(response)['generation']['validation_reason'],
                                 'possible_causes.citation_ids_invalid')
                self.assertIsNone(self.trace(response)['business_response'])

    def test_credential_echo_in_tool_arguments_stops_before_execution(self):
        self.responses = [envelope(hop(need='synthetic-session-key'))]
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
        from rag_app import answering
        original = answering.search_documents
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.responses = [envelope(hop())]
        reads = []

        def slow_read(*args, **kwargs):
            reads.append(args[1])
            if len(reads) == 1:
                return original(*args, **kwargs)
            entered.set()
            try:
                release.wait(5)
                return original(*args, **kwargs)
            finally:
                finished.set()

        try:
            with patch.object(answering, 'search_documents', side_effect=slow_read), ThreadPoolExecutor(max_workers=1) as pool:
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
            self.assertEqual(reads, ['ZX768 proxy timeout', 'FLINT relay diagnostic'])
            self.assertEqual(response.json()['agent']['tool_calls'], 1)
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
        self.assertEqual(exposed, ['search_documents'])
        fields = self.requests[0]['tools'][0]['function']['parameters']
        self.assertEqual(set(fields['required']), {'citation_id', 'fact', 'need'})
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
