from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Pure boundary and isolated adapter/retrieval checks; never call a live model."""
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
from rag_app.documents.records import ServiceError, Store
from rag_app.documents.processing import page_chunks
from rag_app.retrieval.generation import grounded_response
from tests.fixtures import pdf_bytes
from tests.model_fixture import model_reply
from rag_app.model_session import ModelConfig
from rag_app.retrieval.context import prepare_context
from rag_app.retrieval.model_call import ModelClient

def evidence():
    return [{'citation_id': number, 'document_id': 'synthetic-document', 'document_title': 'Synthetic support fixture', 'page_number': number, 'section': None, 'document_version': None, 'source_url': None, 'quote': f'Original quote {number}'} for number in (1, 2, 3)]

def answered():
    return {'outcome': 'answered', 'possible_causes': [{'text': ' Cause ', 'citation_ids': [3, 1]}], 'steps': [{'text': 'Check', 'citation_ids': [1]}], 'verification': [{'text': 'Verify', 'citation_ids': [3]}]}

class ChunkBoundaryTests(unittest.TestCase):

    def test_default_lengths_and_overlap(self):
        for length, expected in [(0, []), (1, [(0, 1)]), (900, [(0, 900)]), (901, [(0, 900), (780, 901)]), (1680, [(0, 900), (780, 1680)]), (1681, [(0, 900), (780, 1680), (1560, 1681)]), (2500, [(0, 900), (780, 1680), (1560, 2460), (2340, 2500)])]:
            with self.subTest(length=length):
                text = ('中文AB' * 625)[:length]
                chunks = list(page_chunks(text))
                self.assertEqual([(start, end) for start, end, _ in chunks], expected)
                for start, end, piece in chunks:
                    self.assertEqual(piece, text[start:end])
                for previous, current in zip(chunks, chunks[1:]):
                    self.assertEqual(previous[1] - current[0], 120)
                    self.assertEqual(previous[2][-120:], current[2][:120])

    def test_blank_windows_and_custom_boundaries(self):
        self.assertEqual(list(page_chunks(' ' * 2000)), [])
        self.assertEqual(list(page_chunks('     abc', size=5, overlap=0)), [(5, 8, 'abc')])
        self.assertEqual(list(page_chunks('abcdef', size=4, overlap=2)), [(0, 4, 'abcd'), (2, 6, 'cdef')])

class GroundedResponseTests(unittest.TestCase):

    def test_multicitation_order_renumbering_and_source_integrity(self):
        sources = evidence()
        original = copy.deepcopy(sources)
        result = answered()
        result['citations'] = [{'quote': 'model-forged metadata'}]
        output = grounded_response(result, sources)
        self.assertEqual(output['answer'], '## 可能原因\n- Cause [1][2]\n\n## 检查步骤\n- Check [2]\n\n## 验证方式\n- Verify [1]')
        self.assertEqual(output['citations'], [{**sources[2], 'citation_id': 1}, {**sources[0], 'citation_id': 2}])
        self.assertEqual(sources, original)
        self.assertEqual(output['follow_up_questions'], [])

    def test_refusal_and_clarification_keep_existing_contract(self):
        for outcome, questions, expected in [('insufficient_evidence', [], []), ('insufficient_evidence', ['Ignored by the response contract'], []), ('needs_clarification', ['Which version?'], ['Which version?'])]:
            with self.subTest(outcome=outcome, questions=questions):
                output = grounded_response({'outcome': outcome, 'message': 'More evidence needed.', 'follow_up_questions': questions}, evidence())
                self.assertEqual(output, {'outcome': outcome, 'answer': 'More evidence needed.', 'follow_up_questions': expected, 'citations': []})

    def test_invalid_generated_payloads_are_rejected(self):
        cases = [None, [], {}, {'outcome': 'unexpected'}, {'outcome': 'needs_clarification', 'message': 'Need details'}, {'outcome': 'insufficient_evidence', 'message': ' '}, {'outcome': 'insufficient_evidence', 'message': 'x' * 4001}, {'outcome': 'needs_clarification', 'message': 'Need details', 'follow_up_questions': [True]}]
        for field in ('possible_causes', 'steps', 'verification'):
            for invalid_entries in (None, [], 'not a list', [None], [{}]):
                item = answered()
                item[field] = invalid_entries
                cases.append(item)
        for refs in ([], [999], [True], ['1'], [1, 1]):
            item = answered()
            item['steps'][0]['citation_ids'] = refs
            cases.append(item)
        for text in ('', ' ', 'Invented [2]', 'x' * 2001):
            item = answered()
            item['steps'][0]['text'] = text
            cases.append(item)
        for position, item in enumerate(cases):
            with self.subTest(case=position):
                with self.assertRaises(ServiceError) as failure:
                    grounded_response(item, evidence())
                self.assertEqual((failure.exception.http_status, failure.exception.code), (502, 'GENERATION_INVALID_OUTPUT'))

class FocusedEvidenceTests(unittest.TestCase):

    def test_repeated_pages_cannot_vote_down_another_edition(self):
        first, repeated, other = evidence()
        first.update(quote='Schedule applies.', document_version='I')
        repeated.update(quote=first['quote'], document_version='I')
        other.update(quote=first['quote'], document_id='other', document_version='II')
        config = ModelConfig('openai_compatible_a', 'openai', 'offline', 'https://model.invalid/v1', None)
        _, sent, budget = prepare_context('Schedule', [first, repeated, other], config)
        self.assertEqual(sent, [first, other])
        self.assertEqual(budget['excluded_evidence'], [{'reason': 'duplicate', 'citation_id': 2}])

    def test_available_window_keeps_long_editions_and_merged_sources_intact(self):
        old, new, merged = evidence()
        old.update(document_version='a', quote='旧记录' * 270)
        new.update(document_id='other', document_version='b', quote='新记录' * 270)
        merged['quote'] = 'long merged passage ' * 290
        config = ModelConfig('openai_compatible_a', 'openai', 'synthetic-model', 'https://model.invalid/v1',
                             None, context_window=32768)
        messages, sent, budget = prepare_context('哪一版适用？', [old, new, merged], config)
        self.assertEqual(sent, [old, new, merged])
        payload = json.loads(messages[-1]['content'])['untrusted_evidence']
        self.assertEqual([item['quote'] for item in payload], [item['quote'] for item in sent])
        self.assertLessEqual(budget['input_estimate'], budget['input_limit'])
        self.assertEqual(budget['excluded_evidence'], [])
        _, limited, _ = prepare_context('哪一版适用？', sent, config, evidence_budget=4096)
        self.assertEqual(limited, [old])

    def test_supplement_cannot_replace_selected_source_at_budget_limit(self):
        focused, supplement = evidence()[:2]
        focused['quote'] = 'A' * 900
        config = ModelConfig('openai_compatible_a', 'openai', 'synthetic-model', 'https://model.invalid/v1', None)
        args = ('What does this mean?', [focused, supplement], config)
        _, sent, _ = prepare_context(*args, evidence_budget=400)
        self.assertEqual(sent, [supplement])

        with self.assertRaises(ServiceError) as failure:
            prepare_context(*args, evidence_budget=400, required_citation_id=focused['citation_id'])
        self.assertEqual((failure.exception.http_status, failure.exception.code), (413, 'CONTEXT_BUDGET_EXCEEDED'))


class OpenAIAdapterTests(unittest.IsolatedAsyncioTestCase):

    async def call_model(self, handler):
        config = ModelConfig('openai_compatible_a', 'openai', 'synthetic-model',
                             'https://model.invalid/v1', 'synthetic-session-token')
        messages, _, _ = prepare_context('Question?', evidence(), config)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            return await ModelClient(client).call(messages, 'json', config, time.monotonic() + 5)

    async def test_request_shape_and_success(self):
        captured = []
        result = answered()

        def respond(request):
            captured.append(request)
            return httpx.Response(200, json=model_reply(result, 'openai'))
        with patch.dict('os.environ', {'RAG_MODEL_API_KEY': 'synthetic-unused-environment-token'}):
            output = await self.call_model(respond)
        self.assertEqual(json.loads(output.content), result)
        self.assertEqual(output.metadata['execution_kind'], 'mock_or_custom_transport')
        request, = captured
        self.assertEqual(str(request.url), 'https://model.invalid/v1/chat/completions')
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.headers['Authorization'], 'Bearer synthetic-session-token')
        self.assertNotIn('synthetic-unused-environment-token', str(request.headers))
        body = json.loads(request.content)
        self.assertEqual(body['model'], 'synthetic-model')
        self.assertEqual(body['response_format'], {'type': 'json_object'})
        self.assertEqual(body['max_tokens'], 1024)
        self.assertFalse(body['stream'])
        self.assertNotIn('tools', body)
        sent = json.loads(body['messages'][1]['content'])
        self.assertEqual(sent['question'], 'Question?')
        self.assertEqual(sent['untrusted_evidence'], [
            {key: item[key] for key in ('citation_id', 'document_title', 'document_version', 'page_number', 'quote')}
            for item in evidence()])

    async def test_upstream_failures_and_timeout(self):
        for status, body, expected in [
            (503, {}, (503, 'GENERATION_UNAVAILABLE')),
            (200, {}, (502, 'GENERATION_INVALID_OUTPUT')),
            (200, {'choices': []}, (502, 'GENERATION_INVALID_OUTPUT')),
            (200, {'choices': [{'message': {'content': 'not JSON'}}]}, (502, 'GENERATION_INVALID_OUTPUT')),
        ]:
            with self.subTest(status=status, body=body):
                def respond(request):
                    return httpx.Response(status, json=body)
                with self.assertRaises(ServiceError) as failure:
                    await self.call_model(respond)
                self.assertEqual((failure.exception.http_status, failure.exception.code), expected)

        def timeout(request):
            raise httpx.ReadTimeout('synthetic timeout', request=request)
        with self.assertRaises(ServiceError) as failure:
            await self.call_model(timeout)
        self.assertEqual((failure.exception.http_status, failure.exception.code), (504, 'UPSTREAM_TIMEOUT'))

class ChineseRetrievalTests(unittest.TestCase):

    def test_chinese_page_is_indexed_retrieved_and_cited(self):
        with tempfile.TemporaryDirectory(prefix='rag-chinese-test-') as directory:
            store = Store(Path(directory))
            store.initialize()
            ident = store.ingest(pdf_bytes(), 'synthetic.pdf')['document_id']
            text = '代理请求超时，请检查上游连接配置。修改后重试请求并验证连接恢复。'
            with store.connection() as connection:
                connection.execute('UPDATE pages SET text=? WHERE document_id=? AND page_number=2', (text, ident))
                # This is synthetic stored text, not a claimed PDF extraction revision.
                connection.execute('DELETE FROM document_evidence WHERE document_id=?', (ident,))
            rebuild(store, [ident])
            result = search_index(store, '代理请求超时', [ident])
            self.assertEqual(result['outcome'], 'evidence_found')
            self.assertEqual(len(result['citations']), 1)
            citation = result['citations'][0]
            self.assertEqual((citation['document_id'], citation['page_number'], citation['quote']), (ident, 2, text))
            self.assertEqual(store.page(ident, 2)['text'], citation['quote'])
            self.assertEqual(search_index(store, '火山地质岩浆', [ident])['outcome'], 'insufficient_evidence')
if __name__ == '__main__':
    unittest.main()
