from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Small regressions from the authorized readability review; synthetic only."""
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from rag_app.api import create_app
from tests.fixtures import pdf_bytes
from tests.model_fixture import model_settings

class ReviewFixTests(unittest.TestCase):

    def test_malformed_source_url_is_validation_error_without_record(self):
        with tempfile.TemporaryDirectory() as root:
            app = create_app(Path(root), generation_enabled=False)
            with TestClient(app) as client:
                response = client.post('/documents', files={'file': ('synthetic.pdf', pdf_bytes(), 'application/pdf')}, data={'source_url': 'http://['})
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()['error']['code'], 'INVALID_REQUEST')
                self.assertEqual(app.state.store.list()['total'], 0)

    def test_malformed_model_url_rejected_and_health_stays_available(self):
        with tempfile.TemporaryDirectory() as root:
            with TestClient(create_app(Path(root), generation_enabled=True)) as client:
                rejected = client.post('/model-session', json=model_settings(endpoint='http://['),
                                       headers={'X-Model-Revision': 'none'})
                self.assertEqual(rejected.status_code, 422)
                self.assertEqual(rejected.json()['error']['code'], 'MODEL_ENDPOINT_NOT_ALLOWED')
                self.assertIsNone(client.get('/model-session').json()['config_revision'])
                response = client.get('/health')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['generation'], {'configured': False, 'enabled': True})

    def test_existing_database_handler_also_marks_query_trace(self):
        with tempfile.TemporaryDirectory() as root:
            app = create_app(Path(root), generation_enabled=False)
            with TestClient(app) as client:

                def fail(store, question, ids, *, trace, mode, encoder):
                    trace['status'] = 'running'
                    raise sqlite3.OperationalError('synthetic private message')
                with patch('rag_app.answering.search_documents', fail):
                    response = client.post('/search', json={'question': 'ZX768'})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['error']['code'], 'PERSIST_FAILED')
                trace = json.loads(app.state.traces.read(response.headers['X-Trace-ID']))
                self.assertEqual(trace['error_code'], 'PERSIST_FAILED')
                self.assertEqual(trace['retrieval']['status'], 'failed')
                self.assertNotIn('synthetic private message', json.dumps(trace))

    def test_middleware_fallback_keeps_unexpected_error_and_trace_contract(self):
        with tempfile.TemporaryDirectory() as root:
            app = create_app(Path(root), generation_enabled=False)
            with TestClient(app, raise_server_exceptions=False) as client:

                def fail(store, question, ids, *, trace, mode, encoder):
                    trace['status'] = 'running'
                    raise RuntimeError('synthetic private message')
                with patch('rag_app.answering.search_documents', fail):
                    response = client.post('/search', json={'question': 'ZX768'})
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json()['error']['code'], 'INTERNAL_ERROR')
                trace = json.loads(app.state.traces.read(response.headers['X-Trace-ID']))
                self.assertEqual(trace['error_code'], 'INTERNAL_ERROR')
                self.assertEqual(trace['retrieval']['status'], 'failed')
                self.assertIsNone(trace['business_response'])
if __name__ == '__main__':
    unittest.main()
