"""Agent retrieval defaults and stored conversation modes, through the public API."""
import tempfile
import unittest

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply
from tests.test_retrieval_api import FakeEncoder


class AgentRetrievalModeTests(unittest.TestCase):
    def open_client(self, encoder):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        answer = {'outcome': 'insufficient_evidence', 'message': 'Missing details.'}
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=model_reply(answer, 'openai')))
        app = create_app(folder, embedding_encoder=encoder, generation_enabled=True, model_transport=transport)
        client = self.enterContext(TestClient(app))
        response = client.post('/documents', files={'file': ('test.pdf', pdf_bytes(), 'application/pdf')})
        response.raise_for_status()
        ident = response.json()['document_id']
        client.post(f'/documents/{ident}/index', json={}).raise_for_status()
        if encoder is not None:
            client.post('/retrieval/index', json={}).raise_for_status()
        configure_model(client, 'openai', context_window=16384)
        client.get('/conversations').raise_for_status()
        return client

    def retrieval(self, client, endpoint='/ask', **options):
        response = client.post(endpoint, json={'question': 'ZX768', **options})
        self.assertEqual(response.status_code, 200, response.text)
        trace = client.get('/query-traces/' + response.headers['X-Trace-ID'])
        trace.raise_for_status()
        return trace.json()['retrieval']['config']['mode']

    def test_agent_prefers_fusion_and_honors_explicit_mode(self):
        client = self.open_client(FakeEncoder())
        self.assertEqual(self.retrieval(client, generation_strategy='agent'), 'hybrid')
        for mode in ('lexical', 'dense', 'hybrid'):
            with self.subTest(mode=mode):
                self.assertEqual(self.retrieval(client, generation_strategy='agent', retrieval_mode=mode), mode)
        self.assertEqual(self.retrieval(client, generation_strategy='fixed'), 'lexical')
        self.assertEqual(self.retrieval(client, '/search'), 'lexical')

    def test_standalone_agent_rejects_credential_before_recording_query(self):
        client = self.open_client(None)
        key = 'SYNTHETIC_KEY_FOR_AGENT_QUERY_TEST'
        configure_model(client, 'openai', api_key=key, context_window=16384)
        response = client.post('/ask', json={'question': 'ZX768 ' + key, 'generation_strategy': 'agent'})
        trace = client.get('/query-traces/' + response.headers['X-Trace-ID'])
        trace.raise_for_status()
        with self.subTest(surface='response'):
            self.assertNotIn(key, response.text)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()['error']['code'], 'CREDENTIAL_IN_QUESTION')
        with self.subTest(surface='trace'):
            self.assertNotIn(key, trace.text)
            self.assertIsNone(trace.json()['query'])
            self.assertEqual(trace.json()['retrieval']['status'], 'not_started')

    def test_no_encoder_uses_lexical(self):
        client = self.open_client(None)
        self.assertEqual(self.retrieval(client, generation_strategy='agent'), 'lexical')
        created = client.post('/conversations', json={'generation_strategy': 'agent'})
        self.assertEqual(created.json()['settings']['retrieval_mode'], 'lexical')

    def test_conversation_inherits_saved_mode_and_rejects_explicit_changes(self):
        client = self.open_client(FakeEncoder())
        for options, expected in (({}, 'hybrid'), ({'retrieval_mode': 'lexical'}, 'lexical'),
                                  ({'retrieval_mode': 'dense'}, 'dense')):
            with self.subTest(options=options):
                created = client.post('/conversations', json={'generation_strategy': 'agent', **options})
                created.raise_for_status()
                record = created.json()
                self.assertEqual(record['settings']['retrieval_mode'], expected)
                turn = {'generation_strategy': 'agent', 'conversation_id': record['id']}
                self.assertEqual(self.retrieval(client, **turn), expected)
                other_mode = 'lexical' if expected != 'lexical' else 'hybrid'
                changed = client.post('/ask', json={'question': 'ZX768', **turn, 'retrieval_mode': other_mode})
                self.assertEqual(changed.status_code, 409, changed.text)
                self.assertEqual(changed.json()['error']['code'], 'CONVERSATION_SCOPE_CHANGED')
