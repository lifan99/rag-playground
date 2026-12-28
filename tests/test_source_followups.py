"""访客从旧轮原文追问。PDF、搜索、会话、原文读取均走实际实现，只替换模型传输。"""
import json
import tempfile
import unittest

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply
from tests.test_multiformat_ingestion import report_docx


FIRST = 'AC17 ready signal: wait for a steady amber light.'
SECOND = 'BD28 mixer ready signal: wait until the blue light flashes twice.'
INTERVAL = 'The AC17 calibration interval is twelve months.'


class SourceFollowupHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.requests = []
        self.answer_quote = FIRST
        self.short_answer = False
        self.clarification = False

        def model(request):
            body = json.loads(request.content)
            self.requests.append(body)
            prompt = json.loads(body['messages'][-1]['content'])
            shown = next((c for c in prompt['untrusted_evidence'] if c['quote'] == self.answer_quote), None)
            if self.clarification:
                answer = {'outcome': 'needs_clarification', 'message': 'Which lamp did you see?',
                          'follow_up_questions': ['Was it steady or flashing?']}
            elif shown is None:
                answer = {'outcome': 'insufficient_evidence', 'message': 'Requested passage missing.'}
            else:
                statement = {'text': shown['quote'], 'citation_ids': [shown['citation_id']]}
                answer = {'outcome': 'answered'}
                if self.short_answer:
                    answer['short_answer'] = statement
                else:
                    answer.update({key: [statement] for key in ('possible_causes', 'steps', 'verification')})
            return httpx.Response(200, json=model_reply(answer, 'openai'))

        app = create_app(temp.name, generation_enabled=True, model_transport=httpx.MockTransport(model))
        self.client = self.enterContext(TestClient(app))
        store = app.state.store
        self.first_doc = store.ingest(pdf_bytes(['Cover.', FIRST, INTERVAL]), 'amber-guide.pdf')['document_id']
        self.second_doc = store.ingest(pdf_bytes(['Cover.', 'Contents.', SECOND]), 'blue-guide.pdf')['document_id']
        rebuild(store, [self.first_doc, self.second_doc])
        configure_model(self.client, 'openai', context_window=16384, max_output_tokens=512)
        self.client.get('/conversations').raise_for_status()
        self.conversation = self.client.post('/conversations', json={}).json()['id']

    def ask(self, question, **fields):
        return self.client.post('/ask', json={'conversation_id': self.conversation, 'question': question, **fields})

    def history(self):
        return self.client.get('/conversations/' + self.conversation).json()['turns']

    def first_anchor(self):
        result = self.ask('AC17 ready signal?')
        self.assertEqual(result.status_code, 200, result.text)
        cite, = result.json()['citations']
        self.assertEqual((cite['citation_id'], cite['document_id'], cite['page_number'], cite['quote']),
                         (1, self.first_doc, 2, FIRST))
        return {'turn_id': self.history()[0]['id'], 'citation_id': cite['citation_id']}

    def test_word_table_uses_its_section_in_fixed_model_requests(self):
        store = self.client.app.state.store
        document = store.ingest(report_docx(), 'report.docx')['document_id']
        rebuild(store, [document])
        query = {'question': '华东 FY25', 'document_ids': [document]}
        self.answer_quote = '地区 = 华东 | FY24（万元） = 12.4 | FY25（万元） = 21.4'
        self.conversation = self.client.post('/conversations', json={'document_ids': [document]}).json()['id']

        def check_location(**fields):
            reply = self.client.post('/ask', json={**query, **fields})
            self.assertEqual(reply.status_code, 200, reply.text)
            citation, = reply.json()['citations']
            self.assertEqual((citation['section'], citation['page_number']), ('表 1，第 2 行', 3))
            prompt = json.loads(self.requests[-1]['messages'][-1]['content'])
            sent = next(c for c in prompt['untrusted_evidence'] if c['quote'] == self.answer_quote)
            self.assertEqual(sent['section'], citation['section'])
            self.assertNotIn('page_number', sent)

        check_location(conversation_id=self.conversation)
        anchor = {'turn_id': self.history()[0]['id'], 'citation_id': 1}
        check_location(conversation_id=self.conversation, source_anchor=anchor)
        check_location(generation_strategy='fixed_retry')

    def test_older_reference_remains_distinct_and_can_use_the_same_manual(self):
        anchor = self.first_anchor()
        self.answer_quote = SECOND
        other = self.ask('What is the BD28 mixer ready signal?')
        self.assertEqual(other.status_code, 200, other.text)
        cite, = other.json()['citations']
        self.assertEqual((cite['citation_id'], cite['document_id'], cite['page_number'], cite['quote']),
                         (1, self.second_doc, 3, SECOND))

        self.answer_quote = FIRST
        self.short_answer = True
        exact = self.ask('这里具体指什么？', source_anchor=anchor)
        self.assertEqual(exact.status_code, 200, exact.text)
        self.assertEqual(exact.json()['answer'], FIRST + ' [1]')
        cite, = exact.json()['citations']
        self.assertEqual((cite['document_id'], cite['page_number'], cite['quote']), (self.first_doc, 2, FIRST))
        packet = json.loads(self.requests[-1]['messages'][-1]['content'])
        focus = next(c for c in packet['untrusted_evidence'] if c['citation_id'] == packet['focus_citation_id'])
        self.assertEqual((focus['page_number'], focus['quote']), (2, FIRST))
        self.assertNotIn(SECOND, [c['quote'] for c in packet['untrusted_evidence']])
        saved = self.history()[-1]
        self.assertEqual(saved['source_anchor'], anchor)
        self.assertIn((self.first_doc, 2), [(c['document_id'], c['page_number']) for c in saved['sources']])

        self.answer_quote = INTERVAL
        related = self.ask('What is the calibration interval?', source_anchor=anchor)
        self.assertEqual(related.status_code, 200, related.text)
        cite, = related.json()['citations']
        self.assertEqual((cite['document_id'], cite['page_number'], cite['quote']), (self.first_doc, 3, INTERVAL))
        packet = json.loads(self.requests[-1]['messages'][-1]['content'])
        focus = next(c for c in packet['untrusted_evidence'] if c['citation_id'] == packet['focus_citation_id'])
        self.assertEqual(focus['quote'], FIRST)
        quotes = {c['quote'] for c in packet['untrusted_evidence']}
        self.assertTrue({FIRST, INTERVAL} <= quotes)
        self.assertNotIn(SECOND, quotes)
        sources = self.history()[-1]['sources']
        self.assertEqual({(c['document_id'], c['page_number']) for c in sources},
                         {(self.first_doc, 2), (self.first_doc, 3)})
        self.assertEqual(len(self.requests), 4)

    def test_removed_reference_does_not_fall_back_to_another_matching_manual(self):
        anchor = self.first_anchor()
        self.clarification = True
        clarification = self.ask('Which signal?', source_anchor=anchor)
        self.assertEqual(clarification.status_code, 200, clarification.text)
        self.assertEqual(clarification.json()['outcome'], 'needs_clarification')
        self.assertEqual(clarification.json()['citations'], [])
        turn = self.history()[-1]
        self.assertEqual(turn['source_anchor'], anchor)
        self.assertIn((self.first_doc, 2), [(c['document_id'], c['page_number']) for c in turn['sources']])

        self.client.request('DELETE', '/documents/' + self.first_doc, json={}).raise_for_status()
        self.assertEqual([t['status'] for t in self.history()], ['source_invalid', 'source_invalid'])
        self.clarification = False
        self.answer_quote = SECOND
        response = self.ask('BD28 mixer ready signal?', source_anchor=anchor)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['error']['code'], 'SOURCE_ANCHOR_UNAVAILABLE')
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(self.history()), 2)

    def selected_manual(self):
        quote = 'A steady blue READY light confirms that calibration is complete.'
        store = self.client.app.state.store
        manual = store.ingest(pdf_bytes(['Cover.', 'Contents.', quote]), 'control-b2.pdf', version='B2')['document_id']
        rebuild(store, [manual])
        scope = {'document_ids': [manual]}
        self.conversation = self.client.post('/conversations', json=scope).json()['id']
        return manual, quote, scope

    def test_shared_label_in_a_selected_manual_can_answer_without_a_manual_anchor(self):
        manual, quote, scope = self.selected_manual()
        question = '校准完成后，READY 灯是什么颜色？'
        self.answer_quote = quote
        self.short_answer = True
        response = self.ask(question, **scope)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['outcome'], 'answered')
        cited, = response.json()['citations']
        self.assertEqual((cited['document_id'], cited['document_version'], cited['page_number'], cited['quote']),
                         (manual, 'B2', 3, quote))
        request, = self.requests
        packet = json.loads(request['messages'][-1]['content'])
        self.assertNotIn('focus_citation_id', packet)
        self.assertEqual([source['quote'] for source in packet['untrusted_evidence']], [quote])

    def test_found_manual_passage_answers_an_unmatched_question_in_the_same_conversation(self):
        manual, quote, scope = self.selected_manual()
        question = '校准完成后，就绪灯是什么颜色？'
        first = self.ask(question, **scope)
        self.assertEqual(first.json()['outcome'], 'insufficient_evidence')
        self.assertEqual(self.requests, [])
        hit, = self.client.get(f'/library/{manual}/find', params={'q':'ready'}).json()['items']
        anchor = {'document_id': manual, 'page_number': hit['page_number'],
                  'start_offset': hit['start_offset'], 'match': hit['match']}
        self.answer_quote = quote
        self.short_answer = True
        answer = self.ask(question, **scope, source_anchor=anchor)
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()['outcome'], 'answered')
        cited, = answer.json()['citations']
        self.assertEqual((cited['document_id'], cited['document_version'], cited['page_number'], cited['quote']),
                         (manual, 'B2', 3, quote))
        self.assertEqual(len(self.requests), 1)
        packet = json.loads(self.requests[0]['messages'][-1]['content'])
        focus, = packet['untrusted_evidence']
        self.assertEqual((focus['citation_id'], focus['quote']), (packet['focus_citation_id'], quote))
        saved = self.history()[-1]
        self.assertEqual(saved['source_anchor'], anchor)
        self.assertEqual([(p['document_id'],p['page_number']) for p in saved['sources']], [(manual, 3)])

        stale = self.ask(question, **scope, source_anchor={**anchor, 'start_offset':0})
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()['error']['code'], 'SOURCE_ANCHOR_UNAVAILABLE')
        self.assertEqual(len(self.requests), 1)
        self.client.request('DELETE', '/documents/' + manual, json={}).raise_for_status()
        invalid = self.history()[-1]
        self.assertEqual(invalid['status'], 'source_invalid')
        self.assertNotIn('source_anchor', invalid)

    def test_label_only_passage_can_still_be_insufficient_and_uses_only_preview_text(self):
        store = self.client.app.state.store
        text = 'Cover note. ' * 9 + 'READY is the label on the rear panel. ' + 'Inventory list. ' * 8
        manual = store.ingest(pdf_bytes([text]), 'labels.pdf')['document_id']
        rebuild(store, [manual])
        scope = {'document_ids': [manual]}
        self.conversation = self.client.post('/conversations', json=scope).json()['id']
        hit, = self.client.get(f'/library/{manual}/find', params={'q':'ready'}).json()['items']
        anchor = {'document_id': manual, 'page_number': 1, 'start_offset': hit['start_offset'], 'match': hit['match']}
        question = '校准完成后，READY 灯是什么颜色？'
        for fields, status, code in (({'page_number': 2}, 409, 'SOURCE_ANCHOR_UNAVAILABLE'),
                                     ({'document_id': self.second_doc}, 422, 'INVALID_REQUEST')):
            rejected = self.ask(question, **scope, source_anchor={**anchor, **fields})
            self.assertEqual(rejected.status_code, status, rejected.text)
            self.assertEqual(rejected.json()['error']['code'], code)
            self.assertEqual(self.requests, [])
        answer = self.ask(question, **scope, source_anchor=anchor)
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()['outcome'], 'insufficient_evidence')
        self.assertEqual(answer.json()['citations'], [])
        self.assertEqual(len(self.requests), 1)
        packet = json.loads(self.requests[0]['messages'][-1]['content'])
        first, = packet['untrusted_evidence']
        self.assertEqual(first['quote'], hit['before'] + hit['match'] + hit['after'])
        self.assertLess(len(first['quote']), len(text))
        self.assertEqual(self.history()[-1]['sources'][0]['document_id'], manual)

    def test_later_occurrence_on_the_same_page_is_the_focus_sent_and_saved(self):
        startup = 'During startup, READY is red for the lamp check.'
        calibration = 'Calibration is complete when rEaDy stays blue.'
        page_text = startup + ' Panel inspection note.' * 7 + ' ' + calibration
        store = self.client.app.state.store
        manual = store.ingest(pdf_bytes(['Cover.', 'Contents.', page_text]), 'two-lamps.pdf', version='B2')['document_id']
        rebuild(store, [manual])
        scope = {'document_ids': [manual]}
        self.conversation = self.client.post('/conversations', json=scope).json()['id']
        listed, = self.client.get(f'/library/{manual}/find', params={'q': 'ready'}).json()['items']
        self.assertEqual((listed['page_number'], listed['start_offset'], listed['match']),
                         (3, page_text.index('READY'), 'READY'))
        second = page_text.index('rEaDy')
        anchor = {'document_id': manual, 'page_number': 3, 'start_offset': second, 'match': 'rEaDy'}
        self.answer_quote = page_text[second-48:second+len('rEaDy')+48]
        self.short_answer = True

        reply = self.ask('完成校准时，READY 灯是什么颜色？', **scope, source_anchor=anchor)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()['outcome'], 'answered')
        self.assertEqual(len(self.requests), 1)
        packet = json.loads(self.requests[0]['messages'][-1]['content'])
        focus, = packet['untrusted_evidence']
        self.assertEqual(focus['citation_id'], packet['focus_citation_id'])
        self.assertIn(calibration, focus['quote'])
        self.assertNotIn('red', focus['quote'])
        cited, = reply.json()['citations']
        self.assertEqual((cited['document_id'], cited['document_version'], cited['page_number'], cited['quote']),
                         (manual, 'B2', 3, self.answer_quote))
        self.assertEqual(self.history()[-1]['source_anchor'], anchor)
