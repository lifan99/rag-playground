import asyncio
import json
from pathlib import Path
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from rag_app.api import create_app
from rag_app.conversations import context_messages, MAX_HISTORY_BYTES
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model
from tests import test_tool_loop as tool_fixtures
from tests.test_tool_loop import envelope, tool


class ConversationHTTPTests(unittest.TestCase):
    setUp = tool_fixtures.ToolLoopHTTPTests.setUp

    def create(self, strategy='agent'):
        self.client.get('/conversations')
        response = self.client.post('/conversations', json={'document_ids': [self.doc], 'generation_strategy': strategy})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['id']

    def ask(self, conversation_id, question='ZX768 proxy timeout', strategy='agent'):
        return self.client.post('/ask', json={'question': question, 'document_ids': [self.doc],
            'generation_strategy': strategy, 'conversation_id': conversation_id})

    def test_current_question_keeps_lexical_budget_after_long_history(self):
        previous=' '.join('history'+str(i) for i in range(64))
        old=self.app.state.store.ingest(pdf_bytes([previous]),'old-topic.pdf')['document_id']
        rebuild(self.app.state.store,[old,self.doc])
        for strategy in ('fixed','fixed_retry'):
            with self.subTest(strategy=strategy):
                self.client.get('/conversations')
                scope=[old,self.doc]
                ident=self.client.post('/conversations',json={'document_ids':scope,'generation_strategy':strategy}).json()['id']
                self.responses=[envelope(),envelope()]
                def ask(question):
                    return self.client.post('/ask',json={'question':question,'document_ids':scope,
                        'generation_strategy':strategy,'conversation_id':ident})
                self.assertEqual(ask(previous).status_code,200)
                response=ask('ZX768 proxy timeout')
                self.assertEqual(response.status_code,200,response.text)
                trace=self.client.get('/query-traces/'+response.headers['X-Trace-ID']).json()
                self.assertEqual(trace['retrieval']['query_terms'][:3],['zx768','proxy','timeout'])
                sent=json.loads(self.requests[-1]['messages'][-1]['content'])['untrusted_evidence']
                self.assertTrue(any('ZX768' in c['quote'] for c in sent))

    def test_followup_retrieves_subject_and_preserves_separate_roles(self):
        ident = self.create('fixed')
        self.responses = [envelope(), envelope()]
        first = self.ask(ident, strategy='fixed')
        self.assertEqual(first.status_code, 200, first.text)
        second = self.ask(ident, question='那应该怎样确认成功？', strategy='fixed')
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(len(self.requests), 2)
        messages = self.requests[-1]['messages']
        self.assertEqual([m['role'] for m in messages], ['system', 'user', 'assistant', 'user'])
        self.assertEqual(messages[1]['content'], 'ZX768 proxy timeout')
        self.assertNotIn('[1]', messages[2]['content'])
        self.assertEqual(json.loads(messages[-1]['content'])['question'], '那应该怎样确认成功？')
        saved = self.client.get('/conversations/' + ident).json()
        self.assertEqual(len(saved['turns']), 2)
        self.assertEqual([t['result']['citations'][0]['citation_id'] for t in saved['turns']], [1, 1])

    def test_agent_history_never_has_a_dangling_tool_exchange(self):
        ident = self.create()
        self.responses = [envelope(tool()), envelope(), envelope(tool(ident='call_new')), envelope()]
        self.assertEqual(self.ask(ident).status_code, 200)
        second = self.ask(ident, '那如何验证？')
        self.assertEqual(second.status_code, 200, second.text)
        history = self.requests[2]['messages']
        self.assertEqual([m['role'] for m in history], ['system', 'user', 'assistant', 'user'])
        self.assertNotIn('tool_calls', json.dumps(history))
        saved = self.client.get('/conversations/' + ident).json()
        self.assertEqual(saved['turns'][0]['result']['generation']['agent']['framework'], 'langchain.create_agent')

    def test_clarification_keeps_topic_and_questions_without_reusing_old_evidence(self):
        ident = self.create('fixed')
        self.responses = [envelope(answer={'outcome': 'needs_clarification', 'message': 'Please confirm your environment.',
            'follow_up_questions': ['Which operating system are you using?']}), envelope()]
        first = self.ask(ident, strategy='fixed')
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['outcome'], 'needs_clarification')
        second = self.ask(ident, 'Windows 11', strategy='fixed')
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(len(self.requests), 2)
        messages = self.requests[-1]['messages']
        self.assertEqual(messages[1]['content'], 'ZX768 proxy timeout')
        self.assertIn('Which operating system', messages[2]['content'])
        self.assertNotIn('untrusted_evidence', messages[2]['content'])
        self.assertTrue(json.loads(messages[-1]['content'])['untrusted_evidence'])
        self.assertEqual(self.client.request('DELETE', '/documents/' + self.doc, json={}).status_code, 200)
        record = self.client.get('/conversations/' + ident).json()
        self.assertEqual([turn['status'] for turn in record['turns']], ['source_invalid', 'source_invalid'])

    def test_new_conversation_and_browser_ownership(self):
        first, second = self.create('fixed'), self.create('fixed')
        self.responses = [envelope(), envelope()]
        self.assertEqual(self.ask(first, strategy='fixed').status_code, 200)
        self.assertEqual(self.ask(second, strategy='fixed').status_code, 200)
        self.assertEqual(len(self.requests[-1]['messages']), 2)
        cookie = self.client.cookies.get('rag_conversation_owner')
        self.client.cookies.delete('rag_conversation_owner')
        self.client.get('/conversations')
        self.assertEqual(self.client.get('/conversations/' + first).status_code, 404)
        self.assertEqual(self.client.get('/conversations').json()['conversations'], [])
        self.client.cookies.set('rag_conversation_owner', cookie)

    def test_scope_change_rejected_before_model(self):
        ident = self.create('fixed')
        response = self.client.post('/ask', json={'question': 'ZX768', 'document_ids': [self.other], 'conversation_id': ident})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.requests, [])

    def test_failure_then_success_does_not_persist_invalid_body(self):
        ident = self.create()
        self.responses = [envelope(tool()), envelope(answer={'secret': 'UNVALIDATED_SECRET_SENTINEL'}),
                          envelope(tool(ident='fresh')), envelope()]
        self.assertEqual(self.ask(ident).status_code, 502)
        success = self.ask(ident)
        self.assertEqual(success.status_code, 200, success.text)
        self.assertEqual(len(self.requests[2]['messages']), 2)
        saved = self.client.get('/conversations/' + ident).json()
        self.assertEqual([t['status'] for t in saved['turns']], ['failed', 'completed'])
        for path in Path(self.temp.name).glob('conversations.sqlite3*'):
            self.assertNotIn(b'UNVALIDATED_SECRET_SENTINEL', path.read_bytes())
            self.assertNotIn(b'PRIVATE_REASONING_NOT_PERSISTED', path.read_bytes())

    def test_same_thread_busy_and_delete_busy(self):
        ident = self.create()
        owner = self.client.cookies.get('rag_conversation_owner')
        key = owner + ':' + ident
        self.app.state.conversations.busy.add(key)
        try:
            self.assertEqual(self.ask(ident).status_code, 409)
            self.assertEqual(self.client.request('DELETE', '/conversations/' + ident, json={}).status_code, 409)
        finally:
            self.app.state.conversations.busy.remove(key)
        self.assertEqual(self.requests, [])

    def test_concurrent_turn_cancel_and_late_tool_cannot_commit_or_restore_deleted_chat(self):
        import rag_app.retrieval.tool_loop as loop
        ident = self.create()
        original = loop.search
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            entered.set()
            try:
                release.wait(5)
                return original(*args, **kwargs)
            finally:
                finished.set()
        try:
            with patch.object(loop, 'search', side_effect=delayed), ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(self.ask, ident)
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.ask(ident).status_code, 409)
                self.assertEqual(self.client.get('/conversations/' + ident).status_code, 409)
                self.assertEqual(self.client.request('DELETE', '/conversations/' + ident, json={}).status_code, 409)
                self.assertEqual(self.client.request('DELETE', '/model-session', json={}).status_code, 200)
                stopped = first.result(3)
                self.assertEqual(stopped.status_code, 409, stopped.text)
                record = self.client.get('/conversations/' + ident).json()
                self.assertEqual(len(record['turns']), 1)
                self.assertEqual(record['turns'][0]['status'], 'failed')
                self.assertEqual(context_messages(record['turns']), [])
                self.assertEqual(self.client.request('DELETE', '/conversations/' + ident, json={}).status_code, 200)
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(self.client.get('/conversations/' + ident).status_code, 404)
            self.assertEqual(len(self.requests), 1)
        finally:
            release.set()

    def test_document_deletion_purges_all_saved_source_content(self):
        ident = self.create('fixed')
        self.responses = [envelope()]
        self.assertEqual(self.ask(ident, strategy='fixed').status_code, 200)
        response = self.client.request('DELETE', '/documents/' + self.doc, json={})
        self.assertEqual(response.status_code, 200, response.text)
        saved = self.client.get('/conversations/' + ident).json()
        self.assertEqual(saved['turns'][0]['status'], 'source_invalid')
        self.assertIsNone(saved['turns'][0]['result'])
        self.assertEqual(context_messages(saved['turns']), [])
        self.assertNotIn('Check the proxy setting.', json.dumps(saved))

    def test_delete_conversation_does_not_replay(self):
        ident = self.create()
        response = self.client.request('DELETE', '/conversations/' + ident, json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get('/conversations/' + ident).status_code, 404)
        self.assertEqual(self.requests, [])

    def test_revision_change_invalidates_even_unchanged_quote(self):
        ident = self.create('fixed')
        self.responses = [envelope()]
        self.assertEqual(self.ask(ident, strategy='fixed').status_code, 200)
        with self.app.state.store.connection() as connection:
            connection.execute('UPDATE document_evidence SET revision_id=? WHERE document_id=?', ('changed-revision', self.doc))
        saved = self.client.get('/conversations/' + ident).json()
        self.assertEqual(saved['turns'][0]['status'], 'source_invalid')
        self.assertEqual(context_messages(saved['turns']), [])

    def test_active_credential_question_is_not_persisted(self):
        ident = self.create('fixed')
        # Fixture key lives only in the model session. Its full value must not
        # enter question traces, title, message or SQLite checkpoint bytes.
        key = 'KEY_FOR_CONVERSATION_PERSISTENCE_TEST'
        configure_model(self.client, 'openai', api_key=key, context_window=16384)
        response = self.ask(ident, question='ZX768 ' + key, strategy='fixed')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.client.get('/conversations/' + ident).json()['turns'], [])
        for path in Path(self.temp.name).glob('conversations.sqlite3*'):
            self.assertNotIn(key.encode(), path.read_bytes())

    def test_model_history_keeps_bounded_complete_pairs(self):
        turns = [{'status': 'completed', 'question': str(i), 'result': {'outcome': 'answered', 'answer': 'Background [1]'}} for i in range(20)]
        history = context_messages(turns)
        self.assertEqual(len(history), 8)
        self.assertEqual(history[0].content, '16')
        self.assertTrue(all(isinstance(m, HumanMessage if i % 2 == 0 else AIMessage) for i, m in enumerate(history)))
        turns[-1]['result']['answer'] = '大' * MAX_HISTORY_BYTES
        self.assertEqual(context_messages(turns), [])

    def test_restart_recovers_history_without_model_configuration_or_calls(self):
        ident = self.create('fixed')
        self.responses = [envelope()]
        self.assertEqual(self.ask(ident, strategy='fixed').status_code, 200)
        owner = self.client.cookies.get('rag_conversation_owner')
        # A second app instance only reads committed history, never resumes work.
        app = create_app(self.temp.name, generation_enabled=True, model_transport=httpx.MockTransport(lambda _: self.fail('restart called model')))
        with TestClient(app) as client:
            client.cookies.set('rag_conversation_owner', owner)
            saved = client.get('/conversations/' + ident)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(len(saved.json()['turns']), 1)
            self.assertEqual(client.get('/model-session').json()['state'], 'unconfigured')
        self.assertEqual(len(self.requests), 1)
