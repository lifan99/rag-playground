"""Unexpected query diagnostics retain classification, never exception contents."""
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model


PRIVATE = 'synthetic-private-query-exception-canary'


class QueryFailureDiagnosticTests(unittest.TestCase):
    def test_generation_failures_log_distinct_types_and_matching_trace_without_secrets(self):
        current_error = ValueError
        async def fail(request):
            raise current_error('Authorization: Bearer ' + PRIVATE)

        with tempfile.TemporaryDirectory() as directory:
            app = create_app(directory, generation_enabled=True, model_transport=httpx.MockTransport(fail))
            with TestClient(app, raise_server_exceptions=True) as client:
                document = app.state.store.ingest(pdf_bytes(), 'synthetic.pdf')['document_id']
                rebuild(app.state.store, [document])
                configure_model(client, 'openai', api_key=PRIVATE)
                for current_error in (ValueError, TypeError):
                    with self.subTest(error=current_error.__name__), self.assertLogs('rag_app.api', level='ERROR') as logs:
                        response = client.post('/ask', json={'question': 'ZX768 proxy timeout'})
                    self.assertEqual(response.status_code, 500)
                    self.assertEqual(response.json()['error']['code'], 'INTERNAL_ERROR')
                    ident = response.headers['X-Trace-ID']
                    trace_response = client.get('/query-traces/' + ident)
                    self.assertEqual(trace_response.status_code, 200)
                    trace = trace_response.json()
                    self.assertEqual(trace['generation']['status'], 'failed')
                    self.assertTrue(trace['generation']['attempted'])
                    self.assertEqual(trace['error_code'], 'INTERNAL_ERROR')
                    self.assertEqual(len(logs.records), 1)
                    record = logs.records[0]
                    self.assertEqual(record.getMessage(),
                        f'operation=query_ask stage=generation trace_id={ident} exception_type={current_error.__name__}')
                    self.assertIsNone(record.exc_info)
                    self.assertIsNone(record.stack_info)
                    self.assertNotIn(PRIVATE, response.text + trace_response.text + '\n'.join(logs.output))
                    self.assertNotIn('Authorization', record.getMessage())
                    self.assertNotIn('Traceback', '\n'.join(logs.output))
                # Both calls reached the transport: the first failure did not strand the session.

    def test_retrieval_failure_is_classified_separately_and_preserves_safe_public_error(self):
        with tempfile.TemporaryDirectory() as directory:
            with TestClient(create_app(directory), raise_server_exceptions=True) as client:
                with patch('rag_app.answering.search_documents', side_effect=RuntimeError(PRIVATE)), \
                     self.assertLogs('rag_app.api', level='ERROR') as logs:
                    response = client.post('/search', json={'question': 'public synthetic question'})
                self.assertEqual(response.status_code, 500)
                ident = response.headers['X-Trace-ID']
                trace_response = client.get('/query-traces/' + ident)
                self.assertEqual(trace_response.status_code, 200)
                self.assertEqual(trace_response.json()['generation']['execution_kind'], 'not_called')
                self.assertEqual(logs.records[0].getMessage(),
                    f'operation=query_search stage=retrieval trace_id={ident} exception_type=RuntimeError')
                self.assertNotIn(PRIVATE, response.text + trace_response.text + '\n'.join(logs.output))
                self.assertIsNone(logs.records[0].exc_info)

    def test_unsafe_custom_exception_class_name_is_not_a_log_injection_channel(self):
        unusual = type(PRIVATE + '\nforged-log-line', (Exception,), {})
        with tempfile.TemporaryDirectory() as directory:
            with TestClient(create_app(directory), raise_server_exceptions=True) as client:
                with patch('rag_app.answering.search_documents', side_effect=unusual(PRIVATE)), \
                     self.assertLogs('rag_app.api', level='ERROR') as logs:
                    response = client.post('/search', json={'question': 'public synthetic question'})
                self.assertEqual(response.status_code, 500)
                self.assertTrue(logs.records[0].getMessage().endswith('exception_type=Exception'))
                self.assertNotIn(PRIVATE, '\n'.join(logs.output))
                self.assertNotIn('forged-log-line', '\n'.join(logs.output))


if __name__ == '__main__':
    unittest.main()
