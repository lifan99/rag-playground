import asyncio
import json
from pathlib import Path
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

from rag_app.api import create_app
from rag_app.retrieval.context import messages_for
from rag_app.retrieval.model_call import estimated_tokens
from rag_app.conversations import Conversations, context_messages, MAX_HISTORY_BYTES
from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model
from tests import test_tool_loop as tool_fixtures
from tests.test_tool_loop import envelope, tool


class ConversationVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root)
        self.store.initialize()
        self.doc = self.store.ingest(pdf_bytes(['Source text.']), 'source.pdf')['document_id']
        self.owner = str(uuid4())
        async with Conversations(self.root, self.store).open() as history:
            self.original = await history.create(self.owner, {})
            await history.append(self.owner, self.original, 'Original question?', result={
                'outcome': 'answered', 'answer': 'Source text.', 'citations': [],
            }, source_refs=[{'document_id': self.doc, 'page_number': 1}])
        self.ident = self.original['id']

    async def test_busy_startup_preserves_checkpoint_after_restart(self):
        with self.store.gate.exclusive():
            async with Conversations(self.root, self.store).open() as history:
                with self.assertRaises(ServiceError) as caught:
                    await history.get(self.owner, self.ident)
                self.assertEqual(caught.exception.code, 'DOCUMENT_BUSY')
        async with Conversations(self.root, self.store).open() as history:
            self.assertEqual(await history.get(self.owner, self.ident), self.original)

    async def test_transient_failure_hides_only_its_title_and_allows_owner_to_delete(self):
        async with Conversations(self.root, self.store).open() as history:
            other = await history.create(self.owner, {})
        with self.store.connection() as connection:
            connection.execute('DELETE FROM source_units WHERE document_id=?', (self.doc,))
        async with Conversations(self.root, self.store).open() as history:
            items = {item['id']: item for item in await history.list(self.owner)}
            self.assertEqual(items[other['id']]['title'], other['title'])
            self.assertNotEqual(items[self.ident]['title'], self.original['title'])
            await history.create(self.owner, {})
            with self.assertRaises(ServiceError) as blocked:
                await history.get(self.owner, self.ident)
            self.assertEqual(blocked.exception.code, 'SOURCE_UNIT_UNAVAILABLE')
            with self.assertRaises(ServiceError) as foreign:
                await history.delete(str(uuid4()), self.ident)
            self.assertEqual(foreign.exception.http_status, 404)
            await history.delete(self.owner, self.ident)
            with self.assertRaises(ServiceError) as gone:
                await history.get(self.owner, self.ident)
            self.assertEqual(gone.exception.http_status, 404)

    async def test_list_hides_deferred_title_after_source_disappears(self):
        history = Conversations(self.root, self.store)
        with self.store.gate.exclusive():
            await self.enterAsyncContext(history.open())
            listed = await history.list(self.owner)
            self.assertNotEqual(listed[0]['title'], self.original['title'])
        with self.store.connection() as connection:
            connection.execute('DELETE FROM pages WHERE document_id=?', (self.doc,))
        listed = await history.list(self.owner)
        self.assertEqual([item['id'] for item in listed], [self.ident])
        self.assertNotEqual(listed[0]['title'], self.original['title'])
        saved = await history.get(self.owner, self.ident)
        self.assertEqual(saved['turns'][0]['status'], 'source_invalid')
        self.assertIsNone(saved['turns'][0]['result'])

    async def test_unavailable_source_unit_blocks_read_without_erasing_history(self):
        async with Conversations(self.root, self.store).open() as history:
            with self.store.connection() as connection:
                unit = connection.execute('SELECT * FROM source_units WHERE document_id=?', (self.doc,)).fetchone()
                connection.execute('DELETE FROM source_units WHERE document_id=?', (self.doc,))
            with self.assertRaises(ServiceError) as caught:
                await history.get(self.owner, self.ident)
            self.assertEqual(caught.exception.code, 'SOURCE_UNIT_UNAVAILABLE')
            with self.store.connection() as connection:
                connection.execute('INSERT INTO source_units VALUES(?,?,?)', tuple(unit))
        async with Conversations(self.root, self.store).open() as history:
            self.assertEqual(await history.get(self.owner, self.ident), self.original)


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

    def test_switch_then_reference_uses_the_new_subject_even_after_many_old_hits(self):
        store = self.app.state.store
        old = 'Cedar river crossing ticket hours and directions'
        store.ingest(pdf_bytes([f'{old} station {n}.' for n in range(36)]), 'crossings.pdf')
        current = '陶窑每周四检修，常规开放至傍晚。'
        store.ingest(current.encode(), 'notice.txt')
        rebuild(store)
        self.client.get('/conversations').raise_for_status()
        for strategy in ('fixed', 'agent'):
            settings = {'generation_strategy': strategy}
            thread = self.client.post('/conversations', json=settings).json()['id']
            self.requests.clear()
            self.responses = [envelope() for _ in range(6)]
            for question in (old, '陶窑几点关门？', '那它呢？', '它？', '那这个呢？', '远洋船舶排水量是多少？'):
                response = self.client.post('/ask', json={**settings, 'question': question, 'conversation_id': thread})
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['outcome'], 'insufficient_evidence')
            self.assertEqual(len(self.requests), 5)
            for request in self.requests[1:]:
                messages = request['messages']
                self.assertIn(old, [m['content'] for m in messages if m['role'] == 'user'])
                packet = json.loads(messages[-1]['content'])
                self.assertEqual([c['quote'] for c in packet['untrusted_evidence']], [current])

    def test_clarification_and_condition_retrieve_the_subject_in_both_strategies(self):
        store = self.app.state.store
        text = 'Orchid shuttle: east entrance on weekdays, west entrance on weekends.'
        store.ingest(text.encode(), 'transit.txt')
        rebuild(store)
        self.client.get('/conversations').raise_for_status()
        for strategy in ('fixed', 'agent'):
            settings = {'generation_strategy': strategy}
            thread = self.client.post('/conversations', json=settings).json()['id']
            self.responses = [envelope(answer={'outcome': 'needs_clarification', 'message': 'Which day?',
                              'follow_up_questions': ['Which day are you travelling?']}), envelope(), envelope()]
            self.requests.clear()
            for question in ('Which entrance does Orchid shuttle use?', 'Saturday', '工作日呢？'):
                response = self.client.post('/ask', json={**settings, 'question': question, 'conversation_id': thread})
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(self.requests), 3)
            for request in self.requests:
                packet = json.loads(request['messages'][-1]['content'])
                self.assertIn(text, [c['quote'] for c in packet['untrusted_evidence']])

    def test_an_unrelated_shared_verb_cannot_displace_the_subject_of_a_pronoun(self):
        store = self.app.state.store
        subject = '腕带须于闭园前投入红箱。'
        store.ingest(subject.encode(), 'entry.txt')
        store.ingest('画板归还到木柜。'.encode(), 'studio.txt')
        rebuild(store)
        self.client.get('/conversations').raise_for_status()
        for strategy in ('fixed', 'agent'):
            settings = {'generation_strategy': strategy}
            thread = self.client.post('/conversations', json=settings).json()['id']
            self.responses = [envelope(), envelope()]
            self.requests.clear()
            for question in ('腕带放哪里？', '那我何时把它归还？'):
                response = self.client.post('/ask', json={**settings, 'question': question, 'conversation_id': thread})
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(self.requests), 2)
            packet = json.loads(self.requests[-1]['messages'][-1]['content'])
            self.assertIn(subject, [c['quote'] for c in packet['untrusted_evidence']])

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

    def test_agent_followup_with_corrected_alarm_retrieves_its_manual(self):
        store = self.app.state.store
        old_page = 'E1062 E1063: inspect the alarm ledger.'
        new_page = 'VQ742 bypass valve: verify that the amber indicator stays on.'
        old_doc = store.ingest(pdf_bytes([old_page]), 'alarm-ledger.pdf')['document_id']
        new_doc = store.ingest(pdf_bytes(['Cover.', new_page]), 'valve-guide.pdf')['document_id']
        rebuild(store, [old_doc, new_doc])

        self.client.get('/conversations').raise_for_status()
        conversation = self.client.post('/conversations', json={'generation_strategy': 'agent'})
        conversation.raise_for_status()
        settings = {'conversation_id': conversation.json()['id'], 'generation_strategy': 'agent'}
        self.responses = [envelope(answer={'outcome': 'answered', 'short_answer': {
            'text': text, 'citation_ids': [1]}}) for text in ('核对告警记录。', '确认琥珀色指示灯常亮。')]

        alarm_log = ' '.join(f'E{n}' for n in range(1000, 1064))
        first = self.client.post('/ask', json={**settings, 'question': alarm_log})
        first.raise_for_status()
        self.assertEqual(first.json()['citations'][0]['document_id'], old_doc)

        correction = '更正，实际是 VQ742 bypass valve，要看哪个指示灯？'
        followup = self.client.post('/ask', json={**settings, 'question': correction})
        followup.raise_for_status()
        self.assertEqual(len(self.requests), 2)
        prompt = json.loads(self.requests[1]['messages'][-1]['content'])
        shown = [(c['document_id'], c['page_number'], c['quote']) for c in prompt['untrusted_evidence']]
        self.assertIn((new_doc, 2, new_page), shown)
        result = followup.json()
        citation, = result['citations']
        self.assertEqual((citation['document_id'], citation['page_number'], citation['quote']),
                         (new_doc, 2, new_page))
        agent = result['generation']['agent']
        self.assertEqual((agent['model_rounds'], agent['tool_calls']), (1, 0))

    def test_library_selection_keeps_answers_and_history_with_the_chosen_manual(self):
        store = self.app.state.store
        question = 'On MX20 checkout, what does the ready lamp show?'
        manuals = [
            ('mx20-amber.pdf', 2, 'MX20 checkout: the ready lamp stays amber.'),
            ('mx20-green.pdf', 3, 'MX20 checkout: the ready lamp flashes green twice.'),
        ]
        docs = [store.ingest(pdf_bytes(['Cover.'] * (page - 1) + [quote]), filename,
                             version=filename.removesuffix('.pdf'))['document_id']
                for filename, page, quote in manuals]
        rebuild(store, docs)
        self.client.get('/conversations').raise_for_status()

        threads = []
        for (filename, page, quote), expected_doc in zip(manuals, docs):
            found = self.client.get('/library', params={'q': filename})
            self.assertEqual(found.status_code, 200, found.text)
            item, = found.json()['items']
            self.assertEqual(item['document_id'], expected_doc)
            scope = {'document_ids': [item['document_id']]}
            created = self.client.post('/conversations', json=scope)
            created.raise_for_status()
            thread = created.json()['id']
            threads.append(thread)
            answer = {'outcome': 'answered', **{
                field: [{'text': quote, 'citation_ids': [1]}]
                for field in ('possible_causes', 'steps', 'verification')}}
            self.responses = [envelope(answer=answer), envelope(answer=answer)]
            for turn, text in enumerate((question, '那怎么确认？')):
                response = self.client.post('/ask', json={**scope, 'conversation_id': thread, 'question': text})
                self.assertEqual(response.status_code, 200, response.text)
                messages = self.requests[-1]['messages']
                roles = ['system', 'user'] if turn == 0 else ['system', 'user', 'assistant', 'user']
                self.assertEqual([message['role'] for message in messages], roles)
                evidence = json.loads(messages[-1]['content'])['untrusted_evidence']
                self.assertEqual({row['document_version'] for row in evidence}, {filename.removesuffix('.pdf')})
                self.assertIn((page, quote), [(row['page_number'], row['quote']) for row in evidence])
                citation, = response.json()['citations']
                self.assertEqual((citation['document_id'], citation['page_number'], citation['quote']),
                                 (expected_doc, page, quote))

        self.assertNotEqual(threads[0], threads[1])
        for thread, doc in zip(threads, docs):
            saved = self.client.get('/conversations/' + thread).json()
            self.assertEqual(saved['settings']['document_ids'], [doc])
            self.assertEqual([turn['question'] for turn in saved['turns']], [question, '那怎么确认？'])

        self.client.request('DELETE', '/documents/' + docs[1], json={}).raise_for_status()
        unavailable = self.client.get('/library/' + docs[1])
        self.assertEqual(unavailable.status_code, 404)
        self.assertEqual(unavailable.json()['error']['code'], 'LIBRARY_DOCUMENT_UNAVAILABLE')
        blocked = self.client.post('/ask', json={'document_ids': [docs[1]], 'conversation_id': threads[1],
                                                'question': question})
        self.assertEqual(blocked.status_code, 410, blocked.text)
        self.assertEqual(blocked.json()['error']['code'], 'DOCUMENT_DELETED')
        self.assertEqual(len(self.requests), 4)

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

    def test_fixed_followup_keeps_latest_pair_and_whole_quote_in_small_window(self):
        quote = 'HV204 pump startup: wait for a steady green lamp before opening the valve.'
        store = self.app.state.store
        doc = store.ingest(pdf_bytes(['Cover.', quote]), 'pump-guide.pdf')['document_id']
        rebuild(store, [doc])
        configure_model(self.client, 'openai', context_window=4096, max_output_tokens=512)
        self.client.get('/conversations').raise_for_status()
        created = self.client.post('/conversations', json={})
        created.raise_for_status()
        conversation = created.json()['id']

        answer = {'outcome': 'answered',
                  'possible_causes': [{'text': 'The pump is starting.', 'citation_ids': [1]}],
                  'steps': [{'text': 'Watch the green lamp.', 'citation_ids': [1]}],
                  'verification': [{'text': 'The lamp stays green.', 'citation_ids': [1]}]}
        self.responses = [envelope(answer=answer) for _ in range(3)]
        report = 'HV204 startup log: ' + ' '.join(f'r{i:03}' for i in range(110))
        question = 'For the HV204 panel, what indicates that the valve can open?'
        followup = '那怎么确认？'
        for turn_number, text in enumerate((report, question, followup), start=1):
            if turn_number == 3:
                # Fit one complete prior exchange, independent of the system prompt length.
                one_pair = estimated_tokens(self.requests[-1]['messages'])
                configure_model(self.client, 'openai', context_window=one_pair + 512 + 256,
                                max_output_tokens=512)
            response = self.client.post('/ask', json={'conversation_id': conversation, 'question': text})
            self.assertEqual(response.status_code, 200, f'第 {turn_number} 轮：{response.text}')
            self.assertEqual(len(self.requests), turn_number)

        self.assertEqual(self.requests[1]['messages'][1]['content'], report)
        messages = self.requests[2]['messages']
        self.assertEqual([m['role'] for m in messages], ['system', 'user', 'assistant', 'user'])
        self.assertEqual(messages[1]['content'], question)
        self.assertIn('Watch the green lamp.', messages[2]['content'])
        prompt = json.loads(messages[3]['content'])
        self.assertEqual(prompt['question'], followup)
        self.assertIn((2, quote), [(c['page_number'], c['quote']) for c in prompt['untrusted_evidence']])
        cited, = response.json()['citations']
        self.assertEqual((cited['document_id'], cited['page_number'], cited['quote']), (doc, 2, quote))
        saved = self.client.get('/conversations/' + conversation).json()
        self.assertEqual([turn['question'] for turn in saved['turns']], [report, question, followup])

        # 继续缩小窗口后，最近一轮与原文无法共存。应明确报预算不足，不能偷偷改成单轮再发送。
        without_history = estimated_tokens(messages_for('HV204 valve?', [cited]))
        configure_model(self.client, 'openai', context_window=without_history + 512 + 256, max_output_tokens=512)
        blocked = self.client.post('/ask', json={'conversation_id': conversation, 'question': 'HV204 valve?'})
        self.assertEqual(blocked.status_code, 413, blocked.text)
        self.assertEqual(blocked.json()['error']['code'], 'CONTEXT_BUDGET_EXCEEDED')
        self.assertEqual(len(self.requests), 3)
        # 同样的问题脱离会话时能发送，确认预算差额来自必须保留的最近一轮。
        self.responses = [envelope(answer=answer)]
        standalone = self.client.post('/ask', json={'question': 'HV204 valve?'})
        self.assertEqual(standalone.status_code, 200, standalone.text)
        self.assertEqual(len(self.requests), 4)

    def create_relay_conversation(self):
        pages = ['ZX768 proxy timeout identifies the FLINT relay.',
                 'FLINT relay acceptance requires a steady green lamp.']
        store = self.app.state.store
        self.doc = store.ingest(pdf_bytes(pages), 'relay.pdf')['document_id']
        rebuild(store, [self.doc])
        return self.create()

    @staticmethod
    def relay_search():
        return tool(args={'citation_id': 1, 'fact': 'FLINT relay', 'need': 'acceptance'})

    def test_agent_history_never_has_a_dangling_tool_exchange(self):
        ident = self.create_relay_conversation()
        self.responses = [envelope(self.relay_search()), envelope(), envelope()]
        first = self.ask(ident)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['generation']['agent']['actions'][0]['status'], 'completed')
        second = self.ask(ident, '那如何验证？')
        self.assertEqual(second.status_code, 200, second.text)
        history = self.requests[2]['messages']
        self.assertEqual([m['role'] for m in history], ['system', 'user', 'assistant', 'user'])
        self.assertNotIn('tool_calls', json.dumps(history))
        saved = self.client.get('/conversations/' + ident).json()
        self.assertEqual(saved['turns'][0]['result']['generation']['agent']['framework'], 'native_tool_calls')
        self.assertNotIn('queries', saved['turns'][0]['agent'])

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
        ident = self.create_relay_conversation()
        self.responses = [envelope(self.relay_search()), envelope(answer={'secret': 'UNVALIDATED_SECRET_SENTINEL'}),
                          envelope()]
        failure = self.ask(ident)
        self.assertEqual(failure.status_code, 502, failure.text)
        failed_turn = self.client.get('/conversations/' + ident).json()['turns'][0]
        self.assertNotIn('FLINT relay', json.dumps(failed_turn))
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
        import rag_app.answering as answering
        ident = self.create_relay_conversation()
        self.responses = [envelope(self.relay_search())]
        original = answering.search_documents
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def delayed(store, query, *args, **kwargs):
            if query != 'FLINT relay acceptance':
                return original(store, query, *args, **kwargs)
            entered.set()
            try:
                release.wait(5)
                return original(store, query, *args, **kwargs)
            finally:
                finished.set()
        try:
            with patch.object(answering, 'search_documents', side_effect=delayed), ThreadPoolExecutor(max_workers=1) as pool:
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
