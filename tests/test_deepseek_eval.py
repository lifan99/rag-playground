"""No-network checks for live grading, grounding and the product replay boundary."""
from contextlib import redirect_stdout
import io
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from evaluation import deepseek_eval as live
from rag_app.api import create_app
from tests.model_fixture import model_reply
from tests.test_tool_loop import envelope, hop


class BlindEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.case = dict(id='1', docs=[dict(id='d1', title='速查', text='UD551 名称为云杉。')],
                         question='UD551 名称？', expected='answered', gold='REFERENCE ONLY', required=['d1'])
        self.cases = self.root / 'examples.jsonl'
        self.cases.write_text(json.dumps(self.case), encoding='utf-8')
        self.run = self.root / 'experiment.jsonl'
        self.output = self.root / 'output.jsonl'

    def test_validation_does_not_prompt_or_send_by_default(self):
        with patch.object(live, 'getpass') as prompt, patch.object(live, 'replay') as send, redirect_stdout(io.StringIO()):
            live.main([str(self.cases), str(self.output)])
        prompt.assert_not_called()
        send.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_repeat_only_agent_and_grade_against_a_complete_run_without_dropping_cases(self):
        with patch.object(live, 'getpass', return_value='offline-placeholder'), \
                patch.object(live, 'replay', return_value=[]) as send:
            live.main([str(self.cases), str(self.output), '--mode', 'agent', '--live'])
        self.assertEqual(send.call_args.kwargs['modes'], ('agent',))
        cases = [self.case, dict(self.case, id='2')]
        records = [dict(id=case['id'], case_sha256=live.digest(case), mode=mode, answer=mode,
                        outcome='answered', citations=[], follow_up_questions=[])
                   for case in cases for mode in live.MODES]
        def save(path, results):
            path.write_text(''.join(json.dumps(row) + '\n' for row in results), encoding='utf-8')

        save(self.run, records)
        agents = [r for r in records if r['mode'] == 'agent']
        save(self.output, agents)
        runs = live.load_runs([self.run, self.output], cases, modes=('agent',))
        request, labels = live.blind(self.case, runs)
        self.assertEqual([r['answer'] for r in request['candidates']], ['agent', 'agent'])
        self.assertEqual({name for name, _ in labels.values()}, {'experiment', 'output'})
        with self.assertRaises(ValueError):
            live.load_runs([self.output], cases)
        for invalid in (agents[:1], agents + agents[:1], records[:-1], records + records[:1]):
            save(self.output, invalid)
            with self.assertRaises(ValueError):
                live.load_runs([self.output], cases, modes=('agent',))

    def test_real_ask_and_blind_grading_keep_reference_out_of_generation(self):
        requests = []

        def mock(request):
            requests.append(json.loads(request.content))
            payload = dict(outcome='answered', short_answer=dict(text='云杉', citation_ids=[1]))
            return httpx.Response(200, json=model_reply(payload, 'openai'))

        def app(*args, **kwargs):
            return create_app(*args, **kwargs, model_transport=httpx.MockTransport(mock))

        with patch.object(live, 'create_app', app):
            records = list(live.replay([self.case], 'offline-placeholder', None))
        self.assertEqual(len(requests), 2)
        self.assertNotIn('REFERENCE ONLY', json.dumps(requests))
        self.assertNotIn('offline-placeholder', json.dumps(records))
        for record in records:
            self.assertEqual(record['calls'], 1)
            self.assertEqual(record['sent'], ['d1'])
            self.assertTrue(record['quotes_verified'])
            self.assertEqual(record['citations'][0]['doc'], 'd1')
        self.run.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
        runs = live.load_runs([self.run], [self.case])
        request, labels = live.blind(self.case, runs)
        self.assertEqual(request['gold'], 'REFERENCE ONLY')
        for candidate in request['candidates']:
            self.assertEqual(set(candidate), {'label', *live.PUBLIC})
        self.assertNotIn('experiment', json.dumps(request))
        ratings = [dict(label=k, reason='依据充分', **dict.fromkeys(live.DIMENSIONS, True)) for k in labels]
        self.assertTrue(all(d['passed'] for d in live.score(self.case, labels, ratings)))
        receipt = labels['A'][1].pop('sent_spans')
        self.assertFalse(live.score(self.case, labels, ratings)[0]['passed'])
        labels['A'][1]['sent_spans'] = receipt
        labels['A'][1]['citations'][0]['start_offset'] += 1
        self.assertFalse(live.score(self.case, labels, ratings)[0]['passed'])
        labels['A'][1]['citations'][0]['start_offset'] -= 1
        labels['A'][1]['quotes_verified'] = False
        self.assertFalse(live.score(self.case, labels, ratings)[0]['passed'])
        self.assertFalse(live.score(dict(self.case, required=['d1', 'd2']), labels, ratings)[1]['passed'])
        ratings[1]['complete'] = False
        self.assertFalse(live.score(self.case, labels, ratings)[1]['passed'])
        report = live.summary([dict(id='1', decisions=live.score(self.case, labels, ratings))])
        self.assertEqual(set(report['experiment']), {'fixed', 'agent'})
        for counts in report['experiment'].values():
            self.assertEqual((counts['total'], counts['passed'], counts['review']), (1, 0, ['1']))
        for invalid in (ratings[:1], [ratings[0]] * 2, [ratings[0], dict(ratings[1], grounded='true')]):
            with self.assertRaises(ValueError):
                live.score(self.case, labels, invalid)
        with self.assertRaises(ValueError):
            live.load_runs([self.run], [dict(self.case, question='different')])
        self.run.write_text(json.dumps(records[0]), encoding='utf-8')
        with self.assertRaises(ValueError):
            live.load_runs([self.run], [self.case])

    def test_quote_requires_the_sent_page_and_matching_version_and_text(self):
        with httpx.Client(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={'text': 'evidence'})), base_url='http://offline') as client:
            citation = dict(citation_id=1, document_id='source', quote='evidence', page_number=2, document_version='v3')
            sources = {'source': dict(id='d1', version='v3')}
            # Page-only receipts cannot certify a passage, even if its text exists.
            self.assertFalse(live.check_citations(client, [citation], sources, {('source', 2)})[1])
            for changes in ({'document_version': 'v1'}, {'quote': 'false'}, {'page_number': 1}, {'citation_id': 2}):
                _, valid = live.check_citations(client, [{**citation, **changes}], sources, {('source', 2)})
                self.assertFalse(valid)
            with self.assertRaises(ValueError):
                live.check_citations(client, [citation], {}, set())

    def test_agent_repacked_final_request_and_model_id_order_are_checked(self):
        document = dict(id='guide', title='Synthetic', version='edition B', pages=[
            'ET977 uses the violet conductor.', 'The violet conductor needs a ginger seal.',
            'The ginger seal has a blue edge.'])
        case = dict(self.case, docs=[document], question='ET977', required=['guide'])
        responses = [envelope(hop('violet conductor', 'hardware')),
                     envelope(hop('ginger seal', 'appearance', citation_id=2, ident='call_2')),
                     envelope(answer={'outcome': 'answered', 'claims': [
                         {'text': 'Blue edge.', 'citation_ids': [3, 1, 2]}]})]

        def app(*args, **kwargs):
            transport = httpx.MockTransport(lambda _: httpx.Response(200, json=responses.pop(0)))
            return create_app(*args, **kwargs, model_transport=transport)

        with patch.object(live, 'create_app', app):
            record, = live.replay([case], 'offline-placeholder', None, modes=('agent',))
        self.assertEqual(record['calls'], 3)
        self.assertEqual(record['model_citations'], [[3, 1, 2]])
        self.assertEqual([c['page'] for c in record['citations']], [3, 1, 2])
        self.assertEqual([c['citation_id'] for c in record['citations']], [1, 2, 3])
        self.assertTrue(record['quotes_verified'])

    def test_merged_and_utf8_clipped_quotes_use_the_final_half_open_span(self):
        from rag_app.retrieval.context import sent_spans
        from rag_app.retrieval.fusion import select_spans
        from rag_app.retrieval.search import citations
        from rag_app.retrieval.tool_loop import ReadTools
        from tests.test_fusion import item

        page = '章首' + '彩🦋' * 600 + '章尾'
        rows = [item(i, a, b, page[a:b]) for i, (a, b) in enumerate(((2, 602), (422, 1202)))]
        selected, _, _ = select_spans(rows, {('a', 1): page}, len, budget=len(page))
        merged, = citations([dict(selected[0], document_version=None, original_filename='book',
                                  metadata_json='{}', source_url=None)])
        self.assertEqual((merged['start_offset'], merged['end_offset']), (2, 1202))
        tools = ReadTools(None, ['a'], [], 'lexical', None, 0, None)
        clipped, = json.loads(tools.pack([merged]))['untrusted_evidence']
        self.assertLess(clipped['end_offset'], merged['end_offset'])
        self.assertEqual(page[2:clipped['end_offset']], clipped['quote'])
        with httpx.Client(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={'text': page})), base_url='http://offline') as client:
            for shown, other in ((merged, clipped), (clipped, merged)):
                receipt = dict(packet=[shown], spans=sent_spans([shown]), links=[[1]], answer='OK [1]')
                self.assertTrue(live.check_citations(client, [shown], {'a': {'id': 'book'}}, receipt)[1])
                self.assertFalse(live.check_citations(client, [other], {'a': {'id': 'book'}}, receipt)[1])

    def test_exact_packet_span_and_display_order_are_independent_requirements(self):
        page = 'αβ 🦆 xx αβ 🦆 后记'
        sources = {'source': dict(id='d1', version='v3')}
        def citation(ident, start, end):
            return dict(citation_id=ident, document_id='source', page_number=1, document_title='本期',
                        document_version='v3', quote=page[start:end], start_offset=start, end_offset=end)

        first, second = citation(2, 0, 4), citation(5, 5, 7)
        spans = []
        for c in (first, second):
            item = dict(c)
            item['quote_sha256'] = sha256(item.pop('quote').encode()).hexdigest()
            spans.append(item)
        receipt = dict(packet=[first, second], spans=spans, links=[[5], [2, 5]], answer='甲 [1] 乙 [2][1]')
        shown = [dict(second, citation_id=1), dict(first, citation_id=2)]
        with httpx.Client(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={'text': page})), base_url='http://offline') as client:
            def valid(citations=shown, **changes):
                return live.check_citations(client, citations, sources, {**receipt, **changes})[1]
            self.assertTrue(valid())
            for wrong in [citation(2, 8, 12), citation(2, 13, 15), citation(2, 0, 2),
                          dict(shown[1], document_version='v4'), dict(shown[1], citation_id=5),
                          dict(shown[1], end_offset=3), dict(shown[1], start_offset=False)]:
                self.assertFalse(valid([shown[0], wrong]), wrong)
            self.assertFalse(valid(links=[[2], [5, 2]]))
            self.assertFalse(valid(links=[[5], [3, 5]]))
            self.assertFalse(valid(answer='甲 [1] 乙 [1][2]'))
            self.assertFalse(valid(packet=[first, first, second]))
            self.assertFalse(valid(packet=[first, dict(second, quote='后记')]))
            self.assertFalse(valid(spans=[spans[0]]))
            self.assertFalse(valid(spans=[spans[0], dict(spans[1], quote_sha256='0'*64)]))
