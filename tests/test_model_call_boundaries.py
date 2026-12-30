"""Local programming failures must not be relabelled as malformed upstream output."""
import json
import tempfile
import time
import unittest

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.errors import ServiceError
from rag_app.model_session import ModelConfig
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.model_call import ModelClient
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model


class ModelCallBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_transport_errors_propagate_without_protocol_relabel(self):
        config = ModelConfig('synthetic', 'openai', 'synthetic', 'https://model.invalid', None)
        for error_type in (ValueError, KeyError, IndexError, TypeError):
            with self.subTest(error_type=error_type.__name__):
                original_error = error_type('synthetic local implementation failure')

                async def fail_locally(request):
                    raise original_error

                attempt = {}
                async with httpx.AsyncClient(transport=httpx.MockTransport(fail_locally)) as client:
                    with self.assertRaises(error_type) as failure:
                        await ModelClient(client).call(
                            [{'role': 'user', 'content': 'public synthetic input'}],
                            'text', config, time.monotonic() + 2, attempt=attempt,
                        )
                self.assertIs(failure.exception, original_error)
                self.assertTrue(attempt['attempted'])
                self.assertEqual(attempt['execution_kind'], 'mock_or_custom_transport')

    async def test_ollama_schema_is_local_only_and_counts_towards_the_request_budget(self):
        remote = ModelConfig('synthetic', 'openai', 'example', 'https://model.invalid', None)
        local = ModelConfig('synthetic', 'ollama', 'example', 'http://127.0.0.1:11434', None)
        schema = {'type': 'string', 'description': '词' * local.context_window}
        messages = [{'role': 'user', 'content': 'test'}]

        def unexpected(request):
            self.fail('No network requests expected')

        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
            for config, mode, error in [(remote, 'json', ValueError), (local, 'text', ValueError),
                                        (local, 'json', ServiceError)]:
                with self.subTest(protocol=config.protocol, mode=mode), self.assertRaises(error) as failure:
                    await ModelClient(client).call(messages, mode, config, time.monotonic() + 2,
                                                   ollama_schema=schema)
                if error is ServiceError:
                    self.assertEqual(failure.exception.code, 'CONTEXT_BUDGET_EXCEEDED')

    async def test_malformed_protocol_responses_keep_the_public_error_contract(self):
        for protocol in ('openai', 'ollama'):
            for body in (b'not-json', b'null', b'{}', b'{"choices": []}'):
                with self.subTest(protocol=protocol, body=body):
                    config = ModelConfig('synthetic', protocol, 'synthetic', 'https://model.invalid', None)
                    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
                    async with httpx.AsyncClient(transport=transport) as client:
                        with self.assertRaises(ServiceError) as failure:
                            await ModelClient(client).call(
                                [{'role': 'user', 'content': 'public synthetic input'}],
                                'text', config, time.monotonic() + 2,
                            )
                    self.assertEqual(failure.exception.http_status, 502)
                    self.assertEqual(failure.exception.body(), {
                        'document_id': None,
                        'status': 'failed',
                        'error': {
                            'code': 'GENERATION_INVALID_OUTPUT',
                            'message': '上游响应结构不符合所选协议。',
                        },
                    })


class LocalModelFailureHTTPTests(unittest.TestCase):
    def test_local_failure_remains_private_records_attempt_and_releases_session(self):
        marker = 'synthetic-private-local-error-marker'
        failures = [ValueError(marker), KeyError(marker), TypeError(marker)]
        call_count = 0

        async def fail_locally(request):
            nonlocal call_count
            error = failures[call_count]
            call_count += 1
            raise error

        with tempfile.TemporaryDirectory() as directory:
            app = create_app(directory, generation_enabled=True, model_transport=httpx.MockTransport(fail_locally))
            with TestClient(app, raise_server_exceptions=False) as client:
                document_id = app.state.store.ingest(pdf_bytes(), 'synthetic.pdf')['document_id']
                rebuild(app.state.store, [document_id])
                configure_model(client)
                for error in failures:
                    with self.subTest(error_type=type(error).__name__):
                        response = client.post('/ask', json={'question': 'ZX768 proxy timeout'})
                        self.assertEqual(response.status_code, 500, response.text)
                        self.assertEqual(response.json()['error']['code'], 'INTERNAL_ERROR')
                        self.assertNotIn(marker, response.text)
                        trace_response = client.get('/query-traces/' + response.headers['X-Trace-ID'])
                        self.assertEqual(trace_response.status_code, 200)
                        trace = trace_response.json()
                        self.assertNotIn(marker, json.dumps(trace))
                        self.assertEqual(trace['generation']['status'], 'failed')
                        self.assertTrue(trace['generation']['attempted'])
                        self.assertEqual(trace['generation']['execution_kind'], 'mock_or_custom_transport')
                        self.assertNotIn('validation_reason', trace['generation'])
                        self.assertIsNone(trace['business_response'])
                        self.assertFalse(trace['evaluation']['eligible_for_live_answer_evaluation'])
                # Three failures reaching the transport also prove no stale busy flag blocked the next call.
                self.assertEqual(call_count, 3)


if __name__ == '__main__':
    unittest.main()
