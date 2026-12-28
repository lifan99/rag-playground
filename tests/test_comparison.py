"""Real HTTP/retrieval/context/validation with synthetic PDFs and offline model transport."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.comparison import comparison_messages, comparison_response, MISSING
from rag_app.model_session import ModelConfig
from rag_app.retrieval.context import prepare_context
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply
from tests.test_multiformat_ingestion import DOCX_MIME, report_docx


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rag-comparison-')
        self.calls = []
        self.reply = self.valid_reply
        self.app = create_app(Path(self.tmp.name), generation_enabled=True,
            model_transport=httpx.MockTransport(self.model))
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.a = self.upload('A.pdf', ['NEEDLE index uses lexical ranking. Verify result A.'])
        self.b = self.upload('B.pdf', ['B introduction.', 'NEEDLE index uses vector ranking. Verify result B.'])
        self.third = self.upload('secret.pdf', ['NEEDLE index THIRD_PRIVATE_MARKER never selected.'])
        configure_model(self.client)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def upload(self, name, pages, ready=True):
        response = self.client.post('/documents', files={'file': (name, pdf_bytes(pages), 'application/pdf')})
        self.assertEqual(response.status_code, 201, response.text)
        ident = response.json()['document_id']
        if ready:
            response = self.client.post(f'/documents/{ident}/index', json={})
            self.assertEqual(response.status_code, 200, response.text)
        return ident

    def model(self, request):
        body = json.loads(request.content)
        context = json.loads(body['messages'][-1]['content'])
        self.calls.append(context)
        return httpx.Response(200, json=model_reply(self.reply(context)))

    def valid_reply(self, context):
        cells = {}
        for side in ('a', 'b'):
            item = next((item for item in context['untrusted_evidence'] if item.get('side') == side), None)
            cells[side] = {'text': item['quote'] if item else MISSING, 'citation_ids': [item['citation_id']] if item else []}
        bilateral = all(cells[side]['citation_ids'] for side in cells)
        return {'rows': [{'topic': 'Index strategy', **cells,
            'difference': {'text': 'Lexical versus vector.' if bilateral else '无变化',
                           'citation_ids': cells['a']['citation_ids'] + cells['b']['citation_ids'] if bilateral else []}}]}

    def compare(self, ids=None, **fields):
        return self.client.post('/compare', json={'question': 'NEEDLE index',
            'document_ids': [self.a, self.b] if ids is None else ids, **fields})

    def test_bilateral_http_sources_pages_trace_and_no_third_document(self):
        response = self.compare()
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result['outcome'], 'compared')
        self.assertEqual(result['document_ids'], [self.a, self.b])
        self.assertIn('不是全文', result['notice'])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual({item['side'] for item in self.calls[0]['untrusted_evidence']}, {'a', 'b'})
        self.assertNotIn('THIRD_PRIVATE_MARKER', json.dumps(self.calls))
        self.assertNotIn(self.third, response.text)
        self.assertEqual({(c['side'], c['document_id'], c['page_number']) for c in result['citations']},
                         {('a', self.a, 1), ('b', self.b, 2)})
        self.assertEqual(len({c['citation_id'] for c in result['citations']}), 2)
        for c in result['citations']:
            page = self.client.get(f"/documents/{c['document_id']}/pages/{c['page_number']}").json()
            self.assertIn(c['quote'], page['text'])
        self.assertEqual(response.headers['X-Trace-Status'], 'stored')
        trace = self.client.get('/query-traces/' + response.headers['X-Trace-ID']).json()
        self.assertEqual(trace['document_ids'], [self.a, self.b])
        self.assertNotIn('THIRD_PRIVATE_MARKER', json.dumps(trace))
        self.assertNotIn('NEEDLE', json.dumps(trace))
        self.assertNotIn('Lexical versus vector.', json.dumps(trace))
        self.assertFalse(trace['evaluation']['eligible_for_live_answer_evaluation'])
        deleted = self.client.request('DELETE', f'/documents/{self.a}', json={})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get('/query-traces/' + response.headers['X-Trace-ID']).status_code, 404)

    def test_missing_side_is_fixed_and_never_no_change_in_both_orientations(self):
        empty = self.upload('unrelated.pdf', ['Banana orchard unrelated content.'])
        for ids, side in (([self.a, empty], 'b'), ([empty, self.a], 'a')):
            with self.subTest(side=side):
                response = self.compare(ids)
                self.assertEqual(response.status_code, 200, response.text)
                row = response.json()['rows'][0]
                self.assertEqual(row[side], {'text': MISSING, 'citation_ids': []})
                self.assertEqual(row['difference'], {'text': '无法比较：一侧未找到依据', 'citation_ids': []})
                self.assertNotIn('无变化', response.text)

    def test_both_empty_returns_no_model_without_configuration(self):
        self.client.request('DELETE', '/model-session', json={})
        response = self.compare(question='volcano unrelated ZX999')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['outcome'], 'insufficient_evidence')
        self.assertEqual(response.json()['rows'], [])
        self.assertEqual(response.json()['generation']['status'], 'not_called')
        self.assertEqual(self.calls, [])

    def test_invalid_same_unready_unknown_or_extra_scope_never_calls_model(self):
        unready = self.upload('unready.pdf', ['NEEDLE index.'], ready=False)
        for ids, status in (([self.a, self.a], 422), ([self.a], 422),
                            ([self.a, self.b, self.third], 422), ([self.a, unready], 409),
                            ([self.a, str(uuid4())], 404), ([], 422), (['invalid', self.b], 422)):
            with self.subTest(ids=ids):
                self.assertEqual(self.compare(ids).status_code, status)
        for fields in ({'document_ids': None}, {'document_ids': 'all'}, {'scope': 'all'},
                       {'generation_strategy': 'agent'}, {'conversation_id': str(uuid4())}):
            self.assertEqual(self.compare(**fields).status_code, 422)
        self.assertEqual(self.calls, [])

    def test_word_on_either_side_is_rejected_before_retrieval(self):
        response = self.client.post('/documents', files={'file': ('report.docx', report_docx(), DOCX_MIME)})
        self.assertEqual(response.status_code, 201, response.text)
        word = response.json()['document_id']
        self.assertEqual(self.client.post(f'/documents/{word}/index', json={}).status_code, 200)
        from rag_app.comparison import _retrieve_before_deadline
        with patch('rag_app.comparison._retrieve_before_deadline', wraps=_retrieve_before_deadline) as fetch:
            for pair in ([self.a, word], [word, self.b]):
                with self.subTest(pair=pair):
                    rejected = self.compare(pair)
                    self.assertEqual(rejected.status_code, 422, rejected.text)
                    self.assertEqual(rejected.json()['error']['code'], 'COMPARISON_REQUIRES_PDF')
            fetch.assert_not_awaited()
        self.assertEqual(self.calls, [])

    def test_side_swap_unknown_boolean_and_unrelated_row_references_rejected(self):
        original = self.valid_reply
        mutations = [lambda r: r['a'].update(citation_ids=r['b']['citation_ids']),
                     lambda r: r['a'].update(citation_ids=[999]),
                     lambda r: r['a'].update(citation_ids=[True]),
                     lambda r: r['difference'].update(citation_ids=r['a']['citation_ids']),
                     lambda r: r['a'].update(document_id=self.third),
                     lambda r: r['a'].update(text='Fake source [1]')]
        for mutate in mutations:
            def reply(context):
                payload = original(context)
                mutate(payload['rows'][0])
                return payload
            self.reply = reply
            with self.subTest(mutation=mutate):
                response = self.compare()
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
                self.assertNotIn('THIRD_PRIVATE_MARKER', response.text)
        self.reply = original
        self.assertEqual(self.compare().status_code, 200)  # failed output released the session

    def test_local_origin_session_revision_and_credential_guards(self):
        request = {'question': 'NEEDLE index', 'document_ids': [self.a, self.b]}
        for headers in ({'Origin': 'https://evil.invalid'}, {'Host': 'evil.invalid'}):
            response = self.client.post('/compare', json=request, headers=headers)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.post('/compare', json=request, headers={'X-Model-Revision': 'cfg_' + '0' * 32}).status_code, 409)
        self.client.cookies.clear()
        self.assertEqual(self.compare().status_code, 409)
        self.assertEqual(self.calls, [])
        configure_model(self.client, protocol='openai')
        response = self.compare(question='NEEDLE synthetic-session-key')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['error']['code'], 'CREDENTIAL_IN_QUESTION')
        self.assertEqual(self.calls, [])

    def test_small_budget_fails_before_model_instead_of_claiming_missing(self):
        configure_model(self.client, context_window=1024, max_output_tokens=128)
        response = self.compare()
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(response.json()['error']['code'], 'CONTEXT_BUDGET_EXCEEDED')
        self.assertEqual(self.calls, [])

    def test_normal_search_and_ask_regression(self):
        search = self.client.post('/search', json={'question': 'NEEDLE index', 'document_ids': [self.a]})
        self.assertEqual(search.status_code, 200)
        self.assertEqual({c['document_id'] for c in search.json()['citations']}, {self.a})
        def normal_reply(context):
            self.assertNotIn('side', context['untrusted_evidence'][0])
            return {'outcome': 'answered', 'message': '', 'follow_up_questions': [], **{
                field: [{'text': 'Synthetic grounded normal answer.', 'citation_ids': [1]}]
                for field in ('possible_causes', 'steps', 'verification')}}
        self.reply = normal_reply
        response = self.client.post('/ask', json={'question': 'NEEDLE index', 'document_ids': [self.a]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['outcome'], 'answered')
        self.assertEqual(response.json()['citations'][0]['document_id'], self.a)


class ComparisonBudgetTests(unittest.TestCase):
    def test_normal_chinese_chunks_retain_both_sides_under_compare_budget(self):
        config = ModelConfig(provider_id='ollama', protocol='ollama', model='synthetic',
            endpoint='http://127.0.0.1:11434', api_key=None, context_window=16384,
            max_output_tokens=1024, timeout_seconds=60, supports_json_mode=True,
            output_limit_field='max_tokens', config_revision='synthetic')
        evidence = [{'citation_id': index, 'side': side, 'document_id': side,
                     'document_title': side, 'document_version': None, 'page_number': 1,
                     'quote': '文' * 900} for index, side in enumerate(('a', 'b'), 1)]
        _, sent, _ = prepare_context('比较', evidence, config,
            messages_builder=comparison_messages, evidence_budget=8192)
        self.assertEqual({item['side'] for item in sent}, {'a', 'b'})

