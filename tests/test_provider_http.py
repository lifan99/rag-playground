"""Named-provider HTTP contracts, synthetic PDF/credentials and MockTransport only."""
import json
from pathlib import Path
import tempfile
import unittest

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes


class ProviderHTTPTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.requests = []
        self.finish_reason = 'stop'
        self.secret = 'synthetic-provider-http-secret'

        async def respond(request):
            self.requests.append(request)
            content = json.dumps({'outcome': 'answered', **{
                name: [{'text': 'Check proxy configuration.', 'citation_ids': [1]}]
                for name in ('possible_causes', 'steps', 'verification')}})
            return httpx.Response(200, json={
                'choices': [{'message': {'content': content, 'reasoning_content': self.secret},
                             'finish_reason': self.finish_reason}],
                'usage': {'prompt_tokens': 111, 'completion_tokens': 42,
                          'prompt_tokens_details': {'cached_tokens': 20, 'cache_write_tokens': 10},
                          'completion_tokens_details': {'reasoning_tokens': 12}},
            })

        self.app = create_app(self.directory.name, generation_enabled=True,
                              model_transport=httpx.MockTransport(respond))
        self.client = TestClient(self.app)
        self.client.__enter__()
        ident = self.app.state.store.ingest(pdf_bytes(), 'synthetic.pdf')['document_id']
        rebuild(self.app.state.store, [ident])

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.directory.cleanup()

    def save(self, provider, option, revision='none', key=True):
        body = dict(provider_id=provider, protocol='openai', model='synthetic',
                    endpoint='https://same-destination.invalid/v1', context_window=32768,
                    max_output_tokens=8192, **option)
        if key:
            body['api_key'] = self.secret
        return self.client.post('/model-session', json=body,
                                headers={'X-Model-Revision': revision})

    def ask(self, revision):
        return self.client.post('/ask', json={'question': 'ZX768 proxy timeout'},
                                headers={'X-Model-Revision': revision})

    def test_switching_named_provider_requires_new_key_even_at_same_endpoint(self):
        first = self.save('qwen', {'enable_thinking': False})
        self.assertEqual(first.status_code, 200, first.text)
        revision = first.json()['config_revision']
        rejected = self.save('kimi', {'reasoning_effort': 'low'}, revision, key=False)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(self.client.get('/model-session').json()['provider_id'], 'qwen')
        self.assertEqual(self.requests, [])
        for provider, option, expected in (
            ('kimi', {'reasoning_effort': 'low'}, {'reasoning_effort': 'low'}),
            ('deepseek', {'thinking': 'disabled'}, {'thinking': {'type': 'disabled'}}),
            ('qwen', {'enable_thinking': False}, {'enable_thinking': False}),
        ):
            saved = self.save(provider, option, revision)
            self.assertEqual(saved.status_code, 200, saved.text)
            revision = saved.json()['config_revision']
            self.assertIsNone(saved.json()['last_verified_at'])
            response = self.ask(revision)
            self.assertEqual(response.status_code, 200, response.text)
            sent = json.loads(self.requests[-1].content)
            self.assertEqual({k: sent[k] for k in ('enable_thinking', 'thinking', 'reasoning_effort') if k in sent}, expected)
            self.assertEqual(response.json()['generation']['execution_kind'], 'mock_or_custom_transport')
            self.assertNotIn(self.secret, response.text + saved.text)
        self.assertEqual(len(self.requests), 3)

    def test_truncation_keeps_reported_usage_in_failed_trace_without_reasoning(self):
        saved = self.save('kimi', {'reasoning_effort': 'low'})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.finish_reason = 'length'
        response = self.ask(saved.json()['config_revision'])
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()['error']['code'], 'GENERATION_TRUNCATED')
        trace = self.client.get('/query-traces/' + response.headers['X-Trace-ID'])
        generation = trace.json()['generation']
        self.assertEqual(generation['status'], 'failed')
        self.assertEqual(generation['usage'], {'input_tokens': 111, 'output_tokens': 42})
        self.assertEqual(generation['usage_details']['reasoning_output_tokens'], 12)
        self.assertEqual(generation['usage_details']['cache_write_input_tokens'], 10)
        self.assertEqual(generation['cost_status'], 'unknown')
        self.assertIsNone(generation['cost'])
        self.assertFalse(trace.json()['evaluation']['eligible_for_live_answer_evaluation'])
        self.assertNotIn(self.secret, trace.text)
        self.assertNotIn('reasoning_content', trace.text)
        self.assertFalse(any(self.secret.encode() in p.read_bytes()
                             for p in Path(self.directory.name).rglob('*') if p.is_file()))

    def test_missing_named_mode_rejected_without_any_upstream_request(self):
        for provider in ('qwen', 'kimi', 'deepseek'):
            response = self.save(provider, {})
            self.assertEqual(response.status_code, 422, response.text)
            self.assertNotIn(self.secret, response.text)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.client.get('/model-session').json()['state'], 'unconfigured')
