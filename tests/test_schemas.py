from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Response validation must describe, not reshape, the existing JSON contract."""
import tempfile
import httpx
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from rag_app.api import create_app
from rag_app.retrieval.generation import grounded_response
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply

class ResponseContractTests(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='rag-schema-test-')
        self.model_handler = lambda request: self.fail('Unexpected model request')
        self.app = create_app(Path(self.temporary.name), generation_enabled=False,
                              model_transport=httpx.MockTransport(lambda request: self.model_handler(request)))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.store = self.app.state.store

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def upload(self, content=None):
        return self.client.post('/documents', files={'file': ('fixture.pdf', pdf_bytes() if content is None else content, 'application/pdf')})

    def test_openapi_success_schemas_are_named_and_complete(self):
        schema = self.client.get('/openapi.json').json()
        routes = [('/documents', 'post', '201', 'DocumentResponse'), ('/documents', 'get', '200', 'DocumentListResponse'), ('/documents/{ident}', 'get', '200', 'DocumentDetailResponse'), ('/documents/{ident}/pages/{page_number}', 'get', '200', 'PageResponse'), ('/documents/{ident}/index', 'post', '200', 'DocumentResponse'), ('/search', 'post', '200', 'SearchResponse'), ('/ask', 'post', '200', 'AskResponse')]
        for path, method, status, name in routes:
            with self.subTest(path=path, method=method):
                response_schema = schema['paths'][path][method]['responses'][status]['content']['application/json']['schema']
                self.assertEqual(response_schema['$ref'], f'#/components/schemas/{name}')
        self.assertIn('quote', schema['components']['schemas']['Citation']['required'])
        self.assertNotIn('text', schema['components']['schemas']['DocumentResponse']['properties'])
        self.assertIn('text', schema['components']['schemas']['DocumentDetailResponse']['required'])

    def test_document_responses_preserve_omission_and_null_values(self):
        uploaded = self.upload()
        self.assertEqual(uploaded.status_code, 201)
        doc = uploaded.json()
        ident = doc['document_id']
        self.assertEqual(doc, self.store.get(ident, include_text=False))
        self.assertNotIn('text', doc)
        self.assertIsNone(doc['metadata']['author'])
        self.assertIsNone(doc['error'])
        self.assertEqual(self.client.get('/documents').json(), self.store.list())
        self.assertEqual(self.client.get(f'/documents/{ident}').json(), self.store.get(ident))
        self.assertEqual(self.client.get(f'/documents/{ident}/pages/3').json(), self.store.page(ident, 3))
        indexed = self.client.post(f'/documents/{ident}/index', json={})
        self.assertEqual(indexed.json(), self.store.get(ident, include_text=False))
        failed = self.upload(b'not a PDF')
        self.assertEqual(failed.status_code, 422)
        self.assertEqual(set(failed.json()), {'document_id', 'status', 'error'})
        failed_id = failed.json()['document_id']
        detail = self.client.get(f'/documents/{failed_id}').json()
        self.assertEqual(detail, self.store.get(failed_id))
        self.assertIsNone(detail['text'])
        self.assertIsNone(detail['metadata'])

    def test_search_and_ask_outcomes_preserve_existing_payloads(self):
        ident = self.upload().json()['document_id']
        rebuild(self.store, [ident])
        for question in ('help', 'volcano ZX999', 'ZX768 proxy timeout'):
            expected = search_index(self.store, question)
            with self.subTest(question=question):
                self.assertEqual(self.client.post('/search', json={'question': question}).json(), expected)
                if expected['outcome'] != 'evidence_found':
                    self.assertEqual(self.client.post('/ask', json={'question': question}).json(), {**expected, 'generation': {'status': 'not_called'}})
        payload = {'outcome': 'answered', 'possible_causes': [{'text': 'Proxy configuration.', 'citation_ids': [1]}], 'steps': [{'text': 'Check proxy configuration.', 'citation_ids': [1]}], 'verification': [{'text': 'Verify HTTP 200.', 'citation_ids': [1]}]}
        self.app.state.generation_enabled = True
        self.model_handler = lambda request: httpx.Response(200, json=model_reply(payload))
        revision = configure_model(self.client)
        evidence = search_index(self.store, 'ZX768 proxy timeout')['citations']
        actual = self.client.post('/ask', json={'question': 'ZX768 proxy timeout'}).json()
        generation = actual.pop('generation')
        self.assertEqual(set(generation), {'protocol_version', 'provider_id', 'model', 'config_revision',
            'finish_reason', 'usage', 'usage_status', 'usage_details', 'cost', 'cost_status', 'upstream_request_id',
            'latency_ms', 'attempted', 'execution_kind', 'status', 'retrieval_ms', 'context_ms',
            'generation_ms', 'validation_ms', 'elapsed_ms'})
        self.assertEqual({key: generation[key] for key in ('status', 'execution_kind', 'cost', 'cost_status')},
                         {'status': 'completed', 'execution_kind': 'mock_or_custom_transport', 'cost': None, 'cost_status': 'unknown'})
        self.assertEqual(generation['config_revision'], revision)
        self.assertEqual(generation['provider_id'], 'ollama')
        self.assertEqual(generation['protocol_version'], 'model-call/1')
        self.assertTrue(generation['attempted'])
        self.assertEqual(generation['usage_status'], 'unknown')
        self.assertIsNone(generation['usage'])
        self.assertIsNone(generation['usage_details'])
        for field in ('latency_ms', 'retrieval_ms', 'context_ms', 'generation_ms', 'validation_ms', 'elapsed_ms'):
            self.assertGreaterEqual(generation[field], 0)
        self.assertEqual(actual, grounded_response(payload, evidence))
        rejected = self.client.post('/search', json={'question': ''})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(rejected.json(), {'document_id': None, 'status': 'failed', 'error': {'code': 'INVALID_REQUEST', 'message': '请求字段、类型或范围不符合约定。'}})
