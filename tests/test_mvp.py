from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
import httpx
from fastapi.testclient import TestClient
from rag_app.api import create_app
from rag_app.config import MAX_FILE_BYTES
from rag_app.documents.records import Store, now
from rag_app.documents.processing import terms
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply

class LocalMVPTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rag-mvp-test-')
        self.root = Path(self.tmp.name)
        self.model_handler = lambda request: self.fail('Unexpected model request')
        self.app = create_app(self.root, generation_enabled=False,
                              model_transport=httpx.MockTransport(lambda request: self.model_handler(request)))
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def upload(self, body=None, name='fixture.pdf', **fields):
        return self.client.post('/documents', files={'file': (name, pdf_bytes() if body is None else body, 'application/pdf')}, data=fields)

    def ready(self):
        result = self.upload()
        self.assertEqual(result.status_code, 201, result.text)
        ident = result.json()['document_id']
        indexed = self.client.post(f'/documents/{ident}/index', json={})
        self.assertEqual(indexed.status_code, 200, indexed.text)
        self.assertTrue(indexed.json()['queryable'])
        return ident

    def test_pdf_page_preservation_and_restart(self):
        response = self.upload(source_url='https://example.org/manual', document_version='test-v1')
        self.assertEqual(response.status_code, 201, response.text)
        doc = response.json()
        ident = doc['document_id']
        self.assertEqual((doc['status'], doc['index_status'], doc['queryable']), ('parsed', 'not_indexed', False))
        self.assertEqual(doc['summary']['page_count'], 3)
        self.assertNotIn(str(self.root), response.text)
        self.assertEqual(doc['provenance']['document_version'], 'test-v1')
        self.assertIn('ZX768', self.client.get(f'/documents/{ident}/pages/2').json()['text'])
        self.assertEqual(self.client.get(f'/documents/{ident}/pages/3').json()['text'], '')
        self.assertEqual(self.client.get(f'/documents/{ident}/file').content, pdf_bytes())
        other = Store(self.root)
        other.initialize()
        self.assertIn('ZX768', other.get(ident)['text'])

    def test_parsed_is_not_queryable_until_indexed(self):
        ident = self.upload().json()['document_id']
        before = self.client.post('/search', json={'question': 'ZX768', 'document_ids': [ident]})
        self.assertEqual(before.status_code, 409)
        self.assertEqual(before.json()['error']['code'], 'DOCUMENT_NOT_QUERYABLE')
        self.assertEqual(self.client.post(f'/documents/{ident}/index', json={}).status_code, 200)
        again = self.client.post(f'/documents/{ident}/index', json={})
        self.assertEqual(again.status_code, 200)
        result = self.client.post('/search', json={'question': 'ZX768 proxy timeout', 'document_ids': [ident]}).json()
        self.assertEqual(result['outcome'], 'evidence_found')
        self.assertEqual(result['citations'][0]['page_number'], 2)
        self.assertIn(result['citations'][0]['quote'], self.client.get(f'/documents/{ident}/pages/2').json()['text'])
        self.assertEqual(result['citations'][0]['document_id'], ident)

    def test_model_disabled_is_explicit_technical_error(self):
        self.ready()
        result = self.client.post('/ask', json={'question': 'ZX768 proxy timeout'})
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()['error']['code'], 'GENERATION_NOT_CONFIGURED')
        self.assertFalse(self.client.get('/health').json()['generation']['configured'])

    def test_no_evidence_and_clarification_are_not_technical_failures(self):
        self.ready()
        unknown = self.client.post('/ask', json={'question': 'volcano recipe ZX999'})
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(unknown.json()['outcome'], 'insufficient_evidence')
        vague = self.client.post('/ask', json={'question': 'help'})
        self.assertEqual(vague.json()['outcome'], 'needs_clarification')
        self.assertTrue(vague.json()['follow_up_questions'])

    def test_empty_knowledge_base(self):
        result = self.client.post('/search', json={'question': 'ZX768'})
        self.assertEqual(result.json()['outcome'], 'insufficient_evidence')
        self.assertEqual(self.client.get('/documents').json()['items'], [])

    def test_bad_pdf_empty_pdf_password_failures_persist(self):
        for content, code in [(b'not a PDF', 'PARSE_FAILED'), (b'', 'PARSE_FAILED'), (pdf_bytes(['']), 'NO_TEXT'), (pdf_bytes(password='private-test'), 'PARSE_FAILED')]:
            with self.subTest(code=code, bytes=len(content)):
                response = self.upload(content)
                self.assertEqual(response.status_code, 422, response.text)
                body = response.json()
                self.assertEqual(body['error']['code'], code)
                saved = self.client.get('/documents/' + body['document_id']).json()
                self.assertEqual(saved['status'], 'failed')
                self.assertIsNone(saved['text'])
                self.assertFalse((self.root / 'originals' / (body['document_id'] + '.pdf')).exists())

    def test_10mib_boundary_and_oversize_no_record(self):
        raw = pdf_bytes()
        xref = raw.rsplit(b'startxref', 1)[1].splitlines()[1]
        tail = b'\nstartxref\n' + xref + b'\n%%EOF\n'
        exact = raw + b' ' * (MAX_FILE_BYTES - len(raw) - len(tail)) + tail
        self.assertEqual(len(exact), MAX_FILE_BYTES)
        self.assertEqual(self.upload(exact).status_code, 201)
        rejected = self.upload(exact + b' ')
        self.assertEqual(rejected.status_code, 413)
        self.assertIsNone(rejected.json()['document_id'])
        self.assertEqual(self.client.get('/documents').json()['total'], 1)

    def test_duplicate_filename_and_path_sanitization(self):
        first = self.upload(name='../../outside.pdf').json()
        second = self.upload(name='../../outside.pdf').json()
        self.assertNotEqual(first['document_id'], second['document_id'])
        self.assertEqual(first['summary']['original_filename'], 'outside.pdf')
        self.assertEqual(len(list((self.root / 'originals').glob('*.pdf'))), 2)
        self.assertFalse((self.root / 'outside.pdf').exists())

    def test_request_validation(self):
        tests = [('/ask', {'question': ''}), ('/ask', {'question': ' ' * 5}), ('/ask', {'question': 12}), ('/ask', {'question': 'x' * 1001}), ('/ask', {'question': 'ZX768', 'document_ids': []}), ('/ask', {'question': 'ZX768', 'document_ids': ['not-a-uuid']}), ('/ask', {'question': 'ZX768', 'source_path': '/etc/passwd'})]
        ident = str(uuid4())
        tests.append(('/ask', {'question': 'ZX768', 'document_ids': [ident, ident]}))
        for route, body in tests:
            self.assertEqual(self.client.post(route, json=body).status_code, 422, (route, body))
        self.assertEqual(self.client.post('/ask', content='{', headers={'content-type': 'application/json'}).status_code, 422)
        self.assertEqual(self.client.post('/documents', json={'file': '/etc/passwd'}).status_code, 415)
        self.assertEqual(self.upload(name='bad.txt').status_code, 415)
        self.assertEqual(self.upload(source_url='file:///etc/passwd').status_code, 422)
        self.assertEqual(self.client.get('/documents?limit=0').status_code, 422)
        self.assertEqual(self.client.get('/documents?unknown=1').status_code, 422)

    def test_missing_documents_and_pages(self):
        ident = self.ready()
        self.assertEqual(self.client.get('/documents/not-uuid').status_code, 422)
        self.assertEqual(self.client.get('/documents/' + str(uuid4())).status_code, 404)
        self.assertEqual(self.client.get(f'/documents/{ident}/pages/0').status_code, 422)
        self.assertEqual(self.client.get(f'/documents/{ident}/pages/4').status_code, 404)
        self.assertEqual(self.client.post('/search', json={'question': 'ZX768', 'document_ids': [str(uuid4())]}).status_code, 404)

    def test_save_and_commit_failure_do_not_claim_success(self):
        with patch('pathlib.Path.open', side_effect=PermissionError('synthetic failure')):
            fail = self.upload()
        self.assertEqual(fail.status_code, 500, fail.text)
        self.assertEqual(fail.json()['error']['code'], 'SAVE_FAILED')
        with self.app.state.store.connection() as c:
            c.execute("CREATE TRIGGER reject_parsed BEFORE UPDATE OF status ON documents WHEN NEW.status='parsed' BEGIN SELECT RAISE(FAIL,'synthetic commit failure'); END")
        fail = self.upload()
        self.assertEqual(fail.status_code, 503, fail.text)
        doc = self.client.get('/documents/' + fail.json()['document_id']).json()
        self.assertEqual(doc['status'], 'failed')
        self.assertIsNone(doc['text'])
        self.assertEqual(list((self.root / 'originals').glob('*.pdf')), [])

    def test_index_failure_preserves_parsed_and_retry_recovers(self):
        ident = self.upload().json()['document_id']
        with self.app.state.store.connection() as c:
            c.execute("CREATE TRIGGER reject_chunks BEFORE INSERT ON chunks BEGIN SELECT RAISE(FAIL,'synthetic failure'); END")
        fail = self.client.post(f'/documents/{ident}/index', json={})
        self.assertEqual(fail.status_code, 503)
        doc = self.client.get('/documents/' + ident).json()
        self.assertEqual((doc['status'], doc['index_status']), ('parsed', 'not_indexed'))
        self.assertTrue((self.root / 'originals' / (ident + '.pdf')).is_file())
        with self.app.state.store.connection() as c:
            c.execute('DROP TRIGGER reject_chunks')
        self.assertTrue(self.client.post(f'/documents/{ident}/index', json={}).json()['queryable'])

    def test_interrupted_recovery_preserves_successful_files(self):
        good = self.ready()
        broken = str(uuid4())
        with self.app.state.store.connection() as c:
            c.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)", (broken, 'interrupted.pdf', 10, now(), now()))
        (self.root / 'originals' / (broken + '.part')).write_bytes(b'partial')
        Store(self.root).initialize()
        self.assertEqual(self.client.get('/documents/' + broken).json()['error']['code'], 'INTERRUPTED')
        self.assertFalse((self.root / 'originals' / (broken + '.part')).exists())
        self.assertTrue((self.root / 'originals' / (good + '.pdf')).exists())

    def test_database_read_failure_is_not_empty_list(self):
        with patch.object(self.app.state.store, 'list', side_effect=sqlite3.OperationalError('synthetic')):
            response = self.client.get('/documents')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error']['code'], 'PERSIST_FAILED')

    def test_cross_origin_and_hostname_are_rejected(self):
        self.assertEqual(self.client.post('/search', json={'question': 'ZX768'}, headers={'Origin': 'https://external.example'}).status_code, 403)
        self.assertEqual(self.client.get('/health', headers={'Host': 'evil.example'}).status_code, 403)

    def test_chinese_terms_and_injection_text_are_data(self):
        self.assertIn('超时', terms('代理请求超时怎么办'))
        self.ready()
        self.assertEqual(self.client.post('/search', json={'question': '" OR *; DROP TABLE documents; ZX768'}).status_code, 200)
        self.assertEqual(self.client.get('/documents').json()['total'], 1)

    def test_mock_model_adapter_and_citation_validation(self):
        self.ready()
        result = {'outcome': 'answered', 'possible_causes': [{'text': 'The proxy configuration may be wrong.', 'citation_ids': [1]}], 'steps': [{'text': 'Check the upstream proxy configuration.', 'citation_ids': [1]}], 'verification': [{'text': 'Retry and verify HTTP 200.', 'citation_ids': [1]}]}
        captured = []

        def respond(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200, json=model_reply(result))
        self.app.state.generation_enabled = True
        self.model_handler = respond
        configure_model(self.client)
        response = self.client.post('/ask', json={'question': 'ZX768 proxy timeout'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['outcome'], 'answered')
        self.assertEqual(response.json()['citations'][0]['page_number'], 2)
        self.assertIn('untrusted_evidence', captured[0]['messages'][1]['content'])
        self.assertNotIn('tools', captured[0])
        result['steps'][0]['citation_ids'] = [999]
        invalid = self.client.post('/ask', json={'question': 'ZX768 proxy timeout'})
        self.assertEqual(invalid.status_code, 502)
        self.assertEqual(invalid.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')

    def test_complete_protocol_response_with_invalid_json_is_rejected(self):
        self.ready()
        self.app.state.generation_enabled = True
        calls = []

        def respond(request):
            calls.append(request)
            return httpx.Response(200, json={'message': {'content': 'not JSON'},
                                             'done': True, 'done_reason': 'stop'})
        self.model_handler = respond
        configure_model(self.client)
        response = self.client.post('/ask', json={'question': 'ZX768 proxy timeout'})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
        self.assertEqual(len(calls), 1)
        trace = self.client.get('/query-traces/' + response.headers['X-Trace-ID']).json()
        self.assertTrue(trace['generation']['attempted'])
        self.assertEqual(trace['generation']['status'], 'failed')
        self.assertIsNone(trace['business_response'])

    def test_mock_model_timeout(self):
        self.ready()

        def timeout(request):
            raise httpx.ReadTimeout('synthetic')
        self.app.state.generation_enabled = True
        self.model_handler = timeout
        configure_model(self.client)
        response = self.client.post('/ask', json={'question': 'ZX768 proxy timeout'})
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json()['error']['code'], 'UPSTREAM_TIMEOUT')
if __name__ == '__main__':
    unittest.main()
