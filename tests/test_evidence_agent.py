"""Exercise /ask against real PDF pages, SQLite FTS5 and reciprocal rank fusion."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.retrieval.search import validate_search_scope
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply
from tests.test_retrieval_api import FakeEncoder


LOOKUP = 'Which component does E15 identify on ZX768?'
QUESTION = LOOKUP + ' How is its replacement checked?'
NEED = 'acceptance procedure'


class RecordingEncoder(FakeEncoder):
    """Deterministic synthetic vectors; observe the input to the real dense branch."""
    def __init__(self):
        self.queries = []

    def encode(self, texts, role):
        if role == 'query':
            self.queries.extend(texts)
        return super().encode(texts, role)


class EvidenceModel:
    """Offline stand-in. It sees only the evidence sent over the model protocol."""
    def __init__(self):
        self.shown = []
        self.override = None

    def __call__(self, request):
        body = json.loads(request.content)
        sources = []
        question = None
        for message in body['messages']:
            if message['role'] not in ('user', 'tool'):
                continue
            payload = json.loads(message['content'])
            sources.extend(payload.get('untrusted_evidence', []))
            if 'question' in payload:
                question = payload['question']
        self.shown.append(sources)
        if self.override:
            return httpx.Response(200, json=self.override(sources))
        mapping = next((s for s in sources if 'E15 identifies the ' in s['quote']), None)
        if mapping:
            component = re.search(r'E15 identifies the (.+?)\.', mapping['quote'])[1]
            procedure = next((s for s in sources if s['quote'].startswith(component + ' acceptance:')), None)
            if question == LOOKUP or procedure:
                mapping_line = {'text': mapping['quote'], 'citation_ids': [mapping['citation_id']]}
                claims = [mapping_line]
                if procedure:
                    claims.append({'text': procedure['quote'], 'citation_ids': [procedure['citation_id']]})
                if body.get('tools'):
                    answer = {'outcome': 'answered', 'claims': claims}
                else:
                    answer = {'outcome': 'answered', 'possible_causes': [mapping_line],
                              'steps': [claims[-1]], 'verification': [claims[-1]]}
                return httpx.Response(200, json=model_reply(answer, 'openai'))
            searched = any(m['role'] == 'tool' for m in body['messages'])
            if body.get('tools') and not searched:
                return httpx.Response(200, json=followup(mapping['citation_id'], component))
        return httpx.Response(200, json=model_reply({
            'outcome': 'insufficient_evidence', 'message': 'The required acceptance record is missing.',
            'follow_up_questions': [],
        }, 'openai'))


def followup(citation_id, fact):
    args = {'citation_id': citation_id, 'fact': fact, 'need': NEED}
    call = {'id': 'look_up_acceptance', 'type': 'function', 'function': {
        'name': 'search_documents', 'arguments': json.dumps(args),
    }}
    return {'choices': [{'message': {'content': None, 'tool_calls': [call]}, 'finish_reason': 'tool_calls'}]}


class EvidenceAgentHTTPTests(unittest.TestCase):
    def corpus(self, component='alpha cartridge'):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.model = EvidenceModel()
        self.encoder = RecordingEncoder()
        app = create_app(Path(directory.name), generation_enabled=True, embedding_encoder=self.encoder,
                         model_transport=httpx.MockTransport(self.model))
        self.store = app.state.store
        self.client = self.enterContext(TestClient(app))
        chart = ['Fault chart.', f'ZX768 component chart: E15 identifies the {component}.']
        # Initial retrieval has more relevant chart pages than available citation slots.
        chart += [f'E15 log entry {i}. Inspection date unavailable.' for i in range(7)]
        self.chart = self.register('chart.pdf', chart)
        self.acceptance = self.register('acceptance.pdf', [
            'Service records.',
            'alpha cartridge acceptance: Hold 12 kPa for 40 seconds.',
            'beta relay acceptance: Confirm 3 green pulses.',
        ])
        built = self.client.post('/retrieval/index', json={})
        self.assertEqual(built.status_code, 200, built.text)
        configure_model(self.client, 'openai', context_window=16384, max_output_tokens=512)

    def upload(self, name, pages):
        uploaded = self.client.post('/documents', files={'file': (name, pdf_bytes(pages, title=name), 'application/pdf')})
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        return uploaded.json()['document_id']

    def register(self, name, pages):
        ident = self.upload(name, pages)
        indexed = self.client.post(f'/documents/{ident}/index', json={})
        self.assertEqual(indexed.status_code, 200, indexed.text)
        return ident

    def ask(self, strategy, question=QUESTION, scope=None):
        self.encoder.queries.clear()
        self.model.shown.clear()
        return self.client.post('/ask', json={'question': question, 'document_ids': scope,
                                             'retrieval_mode': 'hybrid', 'generation_strategy': strategy})

    def assert_query_trace(self, response, queries, reason):
        self.assertEqual(self.encoder.queries, queries)
        state = response.json()['generation']['agent']
        self.assertEqual(state['queries'], queries)
        self.assertEqual(state['max_queries'], 3)
        self.assertEqual(state['stop_reason'], reason)

    def assert_multihop(self, component, target_page, fact):
        self.corpus(component)
        fixed = self.ask('fixed')
        self.assertEqual(fixed.status_code, 200, fixed.text)
        self.assertEqual(fixed.json()['outcome'], 'insufficient_evidence')
        self.assertEqual(self.encoder.queries, [QUESTION])
        self.assertTrue(any(component in s['quote'] for s in self.model.shown[0]))
        self.assertFalse(any('acceptance:' in s['quote'] for s in self.model.shown[0]))

        fixed_first_pages = [(c['page_number'], c['quote']) for c in self.model.shown[0]]
        response = self.ask('agent')
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_query_trace(response, [QUESTION, component + ' ' + NEED], 'answered')
        self.assertTrue(all(s['document_id'] == self.chart for s in self.model.shown[0]))
        self.assertEqual([(c['page_number'], c['quote']) for c in self.model.shown[0]], fixed_first_pages)
        body = response.json()
        self.assertEqual(body['outcome'], 'answered')
        self.assertIn(fact, body['answer'])
        self.assertEqual([(c['document_id'], c['page_number']) for c in body['citations']],
                         [(self.chart, 2), (self.acceptance, target_page)])
        self.assertEqual(body['answer'].splitlines(),
                         [f"- {c['quote']} [{c['citation_id']}]" for c in body['citations']])
        self.assertEqual([c['document_title'] for c in body['citations']], ['chart.pdf', 'acceptance.pdf'])
        for c in body['citations']:
            page = self.client.get(f"/documents/{c['document_id']}/pages/{c['page_number']}").json()
            self.assertIn(c['quote'], page['text'])

    def test_acceptance_comes_from_second_authorized_document(self):
        self.assert_multihop('alpha cartridge', 2, '12 kPa for 40 seconds')

    def test_changing_only_the_chart_changes_search_and_answer(self):
        self.assert_multihop('beta relay', 3, '3 green pulses')

    def test_simple_lookup_stops_at_chart_page_for_both_strategies(self):
        self.corpus()
        for strategy in ('fixed', 'agent'):
            with self.subTest(strategy=strategy):
                r = self.ask(strategy, LOOKUP)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(self.encoder.queries, [LOOKUP])
                self.assertEqual(r.json()['outcome'], 'answered')
                self.assertEqual([(c['document_id'], c['page_number']) for c in r.json()['citations']],
                                 [(self.chart, 2)])
                if strategy == 'agent':
                    self.assert_query_trace(r, [LOOKUP], 'answered')

    def test_chart_only_scope_abstains_and_never_shows_acceptance(self):
        self.corpus()
        r = self.ask('agent', scope=[self.chart])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['outcome'], 'insufficient_evidence')
        self.assertFalse(r.json()['citations'])
        self.assertEqual(self.encoder.queries, [QUESTION, 'alpha cartridge ' + NEED])
        self.assertIn(r.json()['generation']['agent']['stop_reason'], ('no_new_evidence', 'insufficient_evidence'))
        self.assertTrue(all(s['document_id'] == self.chart for batch in self.model.shown for s in batch))

    def test_newly_indexed_document_cannot_enter_a_running_question(self):
        self.corpus()

        late = self.upload('late.pdf', ['alpha cartridge acceptance: Unpublished replacement rule.'])
        # Publish the additional document through the explicit vector-rebuild endpoint.
        rebuilt = self.client.post('/retrieval/index', json={})
        self.assertEqual(rebuilt.status_code, 200, rebuilt.text)
        with self.store.connection() as db:
            db.execute("UPDATE documents SET index_status='not_indexed' WHERE document_id=?", (late,))

        def add_manual_after_first_read(sources):
            # Normal in-process rebuilds hold the service gate. At the database boundary,
            # reproduce a newly published generation while a model response is in flight.
            with self.store.connection() as db:
                db.execute("UPDATE documents SET index_status='ready' WHERE document_id=?", (late,))
                db.execute("UPDATE index_metadata SET index_id=? WHERE singleton=1", (uuid4().hex,))
            mapping = next(s for s in sources if 'E15 identifies' in s['quote'])
            return followup(mapping['citation_id'], 'alpha cartridge')

        self.model.override = add_manual_after_first_read
        with patch('rag_app.retrieval.search.validate_search_scope', wraps=validate_search_scope) as validated:
            r = self.ask('agent')
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()['error']['code'], 'SOURCE_IDENTITY_INVALID')
        self.assertEqual(len(self.model.shown), 1)
        scopes = [call.args[1] for call in validated.call_args_list]
        self.assertIsNone(scopes[0])
        self.assertEqual(set(scopes[-1]), {self.chart, self.acceptance})

    def test_invented_bridge_and_unseen_final_citation_are_rejected(self):
        self.corpus()
        for invalid in (lambda sources: followup(sources[0]['citation_id'], 'invented-valve'),
                        lambda sources: model_reply({'outcome': 'answered', 'short_answer': {
                            'text': 'Unsupported page.', 'citation_ids': [999]}}, 'openai')):
            with self.subTest(invalid=invalid):
                self.model.override = invalid
                r = self.ask('agent')
                self.assertEqual(r.status_code, 502, r.text)
                self.assertEqual(self.encoder.queries, [QUESTION])
                self.assertNotIn('citations', r.json())

    def test_agent_rejects_missing_references_and_mixed_answer_formats(self):
        self.corpus()
        valid = {'text': 'A chart is available.', 'citation_ids': [1]}
        legacy = {key: [valid] for key in ('possible_causes', 'steps', 'verification')}
        cases = {
            'unseen': {'claims': [{'text': 'Unknown.', 'citation_ids': [999]}]},
            'one uncited claim': {'claims': [valid, {'text': 'Unknown.', 'citation_ids': []}]},
            'no claims': {'claims': []},
            'duplicate references': {'claims': [{'text': 'Unknown.', 'citation_ids': [1, 1]}]},
            'short and claims': {'short_answer': valid, 'claims': [valid]},
            'legacy and claims': {**legacy, 'claims': [valid]},
            'short and legacy': {'short_answer': valid, **legacy},
            'abstention with claims': {'outcome': 'insufficient_evidence',
                                       'message': 'Missing procedure.', 'claims': [valid]},
            'clarification with claims': {'outcome': 'needs_clarification', 'message': 'Which model?',
                                          'follow_up_questions': ['Which model?'], 'claims': [valid]},
        }
        for label, fields in cases.items():
            with self.subTest(case=label):
                payload = {'outcome': 'answered', **fields}
                self.model.override = lambda sources: model_reply(payload, 'openai')
                response = self.ask('agent', LOOKUP)
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
                self.assertNotIn('citations', response.json())

    def test_fixed_protocol_requires_its_existing_answer_format(self):
        self.corpus()
        self.model.override = lambda sources: model_reply({
            'outcome': 'answered', 'claims': [{'text': sources[0]['quote'],
                                               'citation_ids': [sources[0]['citation_id']]}],
        }, 'openai')
        response = self.ask('fixed', LOOKUP)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()['error']['code'], 'GENERATION_INVALID_OUTPUT')
