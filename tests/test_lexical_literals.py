"""Synthetic lexical eligibility checks; no model or public/private corpus tests."""
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rag_app.config import MAX_QUERY_TERMS
from rag_app.documents.processing import lexical_tokens
from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import _contains_literal, _literal_policy, search
from rag_app.tracing import QueryTrace, validated_references
from tests.fixtures import pdf_bytes
from tests.test_multiformat_ingestion import report_docx
from tests.test_retrieval_api import FakeEncoder


def policy(query, mode='tf'):
    return _literal_policy(query, lexical_tokens(query, mode, query=True)[:MAX_QUERY_TERMS], mode)


class LiteralBoundaryTests(unittest.TestCase):
    def test_exact_punctuation_case_and_identifier_boundaries(self):
        for text in ('except*', '(except*)', 'except*.', 'except*, next', '中文except*语法',
                     'myexcept* then (except*)'):
            with self.subTest(text=text):
                self.assertTrue(_contains_literal(text, 'except*'))
        for text in ('except', 'EXCEPT*', 'myexcept*', '_except*', 'except**', 'except***',
                     '*except*', '#except*', 'except*#', 'except*handler', 'module.except*',
                     'except*.member', '中文except**语法'):
            with self.subTest(text=text):
                self.assertFalse(_contains_literal(text, 'except*'))

    def test_single_repeated_literal_and_inactive_states(self):
        cases = {
            'except* 如何处理？': 'active', 'except* except*': 'active',
            '中文except*语法': 'active', 'except*.': 'active',
            'Task** 中文': 'active', 'Task# 中文': 'active', 'Task++ 中文': 'active',
            'except* other*': 'multiple', 'except* Except*': 'multiple',
            'except* 与 except 比较': 'comparison', 'except* EXCEPT': 'comparison',
            'except***': 'unsupported', 'except#*': 'unsupported',
            'except*handler': 'unsupported', 'module.except*': 'unsupported',
            'except*.member': 'unsupported', '*except*': 'unsupported',
            'except* other***': 'unsupported', 'plain words': 'none',
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(policy(query)['state'], expected)

    def test_literal_length_limit_does_not_extract_a_shorter_tail(self):
        for size, expected in ((64, 'active'), (65, 'unsupported'), (200, 'unsupported')):
            query = 'a' * (size - 1) + '*'
            with self.subTest(size=size):
                value = policy(query)
                self.assertEqual(value['state'], expected)
                if expected == 'active':
                    self.assertEqual(value['literal'], query)

    def test_indexability_respects_existing_tokens_stop_words_and_query_limit(self):
        for literal in ('is*', '_*'):
            with self.subTest(literal=literal):
                self.assertEqual(policy(literal)['state'], 'unindexable')
        for literal in ('C++', 'C#', 'a*', 'X#', 'N++'):
            self.assertEqual(policy(literal)['state'], 'active')
            self.assertEqual(policy(literal, 'tf_technical')['state'], 'active')
        self.assertEqual(policy('is*', 'tf_technical')['state'], 'unindexable')
        query = ' '.join('token%d' % n for n in range(MAX_QUERY_TERMS)) + ' except*'
        self.assertEqual(policy(query)['state'], 'unindexable')


class LiteralSearchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='rag-literal-tests-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def ready(self, pages, mode='tf', name='literal-store'):
        store = Store(self.root / name, lexical=mode)
        store.initialize()
        ident = store.ingest(pdf_bytes(pages), 'synthetic.pdf')['document_id']
        rebuild(store)
        return store, ident

    def traced(self, store, query, **kwargs):
        trace = {}
        answer = search(store, query, trace=trace, **kwargs)
        return answer, trace

    def snapshot(self, store):
        with store.connection() as connection:
            records = {table: [tuple(row) for row in connection.execute('SELECT * FROM ' + table)]
                       for table in ('documents', 'pages', 'document_evidence', 'index_metadata', 'chunks', 'chunks_fts')}
        records['originals'] = {file.name: sha256(file.read_bytes()).hexdigest() for file in store.originals.iterdir()}
        return records

    def test_mixed_language_and_single_literal_select_exact_source_not_collapsed_variants(self):
        exact = 'The (except*) clause handles subgroups in an ExceptionGroup.'
        pages = [exact, 'A plain except clause catches an exception.',
            'myexcept* is different; plain except is also mentioned.',
            'The except** expression is different.', 'The EXCEPT* form has different case.',
            'The module.except* identifier is qualified.', 'The except*.member chain is qualified.',
            'The except*# suffix is unsupported.']
        for mode in ('tf', 'tf_technical', 'legacy_unique'):
            store, ident = self.ready(pages, mode, mode)
            for query in ('except* 如何处理异常组里的不同异常类型？', 'except*'):
                with self.subTest(mode=mode, query=query):
                    answer, trace = self.traced(store, query, ids=[ident])
                    self.assertEqual([c['quote'] for c in answer['citations']], [exact])
                    self.assertEqual(trace['literal_policy']['state'], 'active')
                    self.assertEqual(len(trace['candidates']), len(pages))
                    for candidate in trace['candidates']:
                        self.assertEqual(candidate['overlap_terms'], ['except'])
                        self.assertEqual(candidate['literal_match'], candidate['page_number'] == 1)
                        if candidate['page_number'] != 1:
                            self.assertEqual(candidate['effective_overlap_terms'], [])
                            self.assertEqual(candidate['decision'], 'insufficient_term_overlap')

    def test_rule_is_not_hardcoded_to_except_and_double_star_is_distinct(self):
        store, ident = self.ready(['A Task** allocation detail.', 'A Task* allocation detail.', 'A plain Task allocation detail.'])
        for literal, page in (('Task**', 1), ('Task*', 2)):
            answer, trace = self.traced(store, literal + ' 如何操作？', ids=[ident])
            self.assertEqual([c['page_number'] for c in answer['citations']], [page])
            self.assertEqual(trace['literal_policy']['literal'], literal)

    def test_collapsed_numeric_base_cannot_use_digit_exception(self):
        store, ident = self.ready(['A Code2 value without the symbolic suffix.', 'ZX9137 independent identifier.'])
        answer, trace = self.traced(store, 'Code2*', ids=[ident])
        self.assertEqual(answer['outcome'], 'insufficient_evidence')
        self.assertEqual(trace['candidates'][0]['effective_overlap_terms'], [])
        answer, trace = self.traced(store, 'Code2* ZX9137 unrelated', ids=[ident])
        self.assertEqual([c['page_number'] for c in answer['citations']], [2])
        self.assertFalse(next(c for c in trace['candidates'] if c['page_number'] == 2)['literal_match'])

    def test_independent_two_words_preserve_selection_without_literal(self):
        store, ident = self.ready(['alpha beta independent content.', 'alpha alone.', 'except alpha plain keyword.'])
        answer, trace = self.traced(store, 'except* alpha beta', ids=[ident])
        self.assertEqual([c['page_number'] for c in answer['citations']], [1])
        self.assertFalse(next(c for c in trace['candidates'] if c['page_number'] == 1)['literal_match'])
        ordinary, ordinary_trace = self.traced(store, 'alpha gamma', ids=[ident])
        self.assertEqual(ordinary['outcome'], 'insufficient_evidence')
        self.assertEqual(ordinary_trace['literal_policy']['state'], 'none')
        self.assertTrue(all('literal_match' not in c for c in ordinary_trace['candidates']))

    def test_multiple_comparison_and_unsupported_queries_keep_previous_selection(self):
        store, ident = self.ready(['except* code handler.', 'except ordinary keyword.',
                                   'other* code handler.', 'except** alternate suffix.'])
        for query, state in (('except* other*', 'multiple'), ('except* 与 except 比较', 'comparison'),
                             ('except* EXCEPT', 'comparison'), ('except***', 'unsupported'),
                             ('module.except*', 'unsupported')):
            with self.subTest(query=query):
                answer, trace = self.traced(store, query, ids=[ident])
                self.assertEqual(trace['literal_policy']['state'], state)
                with patch('rag_app.retrieval.search._literal_policy', return_value=None):
                    previous, old_trace = self.traced(store, query, ids=[ident])
                self.assertEqual(answer, previous)
                self.assertEqual(trace['candidates'], old_trace['candidates'])
                self.assertEqual(trace['candidate_snapshot_sha256'], old_trace['candidate_snapshot_sha256'])

    def test_cpp_csharp_have_distinct_fts_hits_and_respect_query_limit(self):
        for mode in ('tf', 'tf_technical'):
            store, ident = self.ready(['C++ source details.', 'C# source details.', 'is* stop-word base.',
                                       'except* exact source.'], mode, mode)
            for literal, page in (('C++', 1), ('C#', 2)):
                for query in (literal, literal + '怎么用？', literal + ' 怎么用？'):
                    answer, trace = self.traced(store, query, ids=[ident])
                    self.assertEqual([c['page_number'] for c in answer['citations']], [page])
                    self.assertEqual(trace['literal_policy']['state'], 'active')
                    self.assertIsInstance(trace['candidates'][0]['bm25_score'], float)
            answer, trace = self.traced(store, 'is*', ids=[ident])
            self.assertEqual(answer['outcome'], 'needs_clarification')
            query = ' '.join('token%d' % n for n in range(MAX_QUERY_TERMS)) + ' except*'
            answer, trace = self.traced(store, query, ids=[ident])
            self.assertEqual(len(trace['query_terms']), MAX_QUERY_TERMS)
            self.assertEqual(trace['literal_policy']['state'], 'unindexable')
            self.assertEqual(trace['candidates'], [])

    def test_unindexed_language_names_keep_scope_exactness_and_candidate_limit(self):
        for mode in ('tf', 'tf_technical'):
            store = Store(self.root / mode, lexical=mode)
            store.initialize()
            ident = store.ingest(pdf_bytes(['common'] * 32 + ['C++ new.', 'C++ old.', 'C# old.']),
                                 'manual.pdf')['document_id']
            store.ingest(pdf_bytes(['C++ old outside.']), 'outside.pdf')

            def mixed_index_tokens(text, mode):
                tokens = lexical_tokens(text, mode)
                return [t for t in tokens if not t.startswith('techx')] if 'old' in text else tokens

            with patch('rag_app.retrieval.index.lexical_tokens', side_effect=mixed_index_tokens):
                rebuild(store)
            before = self.snapshot(store)
            for query in ('C++', 'C++怎么用？', 'C++ common'):
                answer, trace = self.traced(store, query, ids=[ident])
                self.assertEqual([c['quote'] for c in answer['citations']], ['C++ new.', 'C++ old.'])
                self.assertEqual({c['document_id'] for c in trace['candidates']}, {ident})
                self.assertLessEqual(len(trace['candidates']), 30)
                old = next(c for c in trace['candidates'] if c['chunk_text'] == 'C++ old.')
                self.assertIsNone(old['bm25_score'])
                self.assertEqual(old['candidate_source'], 'unindexed_exact_literal')
            self.assertEqual(self.snapshot(store), before)

    def test_chinese_adjacent_language_name_is_indexed_as_a_whole(self):
        for mode in ('tf', 'tf_technical'):
            store = Store(self.root / mode, lexical=mode)
            store.initialize()
            text = '支持C++语言，另见myC#、C##、C#.member。'
            ident = store.ingest(report_docx(opening=text), 'manual.docx')['document_id']
            rebuild(store)
            answer, trace = self.traced(store, 'C++怎么用？', ids=[ident])
            self.assertEqual([c['quote'] for c in answer['citations']], [text])
            self.assertIsInstance(trace['candidates'][0]['bm25_score'], float)
            self.assertEqual(search(store, 'C#', [ident])['citations'], [])

    def test_single_letter_unindexed_symbols_respect_boundaries_and_scope(self):
        store, ident = self.ready(['V++ verified.', 'V# alternate.', 'V* wildcard.',
                                   'myV# V## V#.property X* and v++ are other names.'])
        outside = store.ingest(pdf_bytes(['V# outside the scope.']), 'other.pdf')['document_id']
        rebuild(store)
        for page, literal in enumerate(('V++', 'V#', 'V*'), 1):
            result, trace = self.traced(store, literal, ids=[ident])
            self.assertEqual([c['page_number'] for c in result['citations']], [page])
            self.assertNotIn(outside, {c['document_id'] for c in trace['candidates']})
        self.assertEqual(search(store, 'J#', [ident])['citations'], [])

    def test_compound_identifier_precedes_candidate_cut_and_rejects_partial_numbers(self):
        pages = ['BB-83.'] * 37 + ['AA-83X AA-83-2 x.AA-83', 'Use aa-83 for the long travel route.']
        store, ident = self.ready(pages)
        answer, trace = self.traced(store, 'AA-83 在 v2 中如何使用？', ids=[ident])
        self.assertEqual([c['page_number'] for c in answer['citations']], [39])
        self.assertEqual(len(trace['candidates']), 30)
        self.assertIs(trace['candidates'][0]['identifier_match'], True)
        self.assertEqual(search(store, 'ZX-83', [ident])['citations'], [])
        other = search(store, 'ZX-83 travel route', [ident])
        self.assertEqual([c['page_number'] for c in other['citations']], [39])

    def test_competing_editions_survive_repetition_and_current_question_has_priority(self):
        store = Store(self.root / 'editions')
        store.initialize()
        old = store.ingest(pdf_bytes(['BX100 cold.'] * 36), 'old.pdf', version='rev.1')['document_id']
        new = store.ingest(pdf_bytes(['BX100 requires a warm start on a clear day.']),
                           'new.pdf', version='rev.11')['document_id']
        rebuild(store)
        both = search(store, 'BX100', [old, new])['citations']
        self.assertEqual([c['document_id'] for c in both[:2]], [old, new])
        current = search(store, 'rev.1 BX100 rev.11', [old, new], priority_question='rev.11 版呢？')
        self.assertEqual(current['citations'][0]['document_id'], new)
        scoped = search(store, 'BX100 rev.11', [old])
        self.assertEqual({c['document_id'] for c in scoped['citations']}, {old})

    def test_unmatched_editions_do_not_diversify_unrelated_results(self):
        store, ident = self.ready(['HX644.', 'HX644 auxiliary.'])
        store.ingest(pdf_bytes(['A much longer reference for HX644 on the coast.']), 'later.pdf')
        store.ingest(pdf_bytes(['Different item.']), 'other.pdf', version='b')
        rebuild(store)
        result = search(store, 'HX644')
        self.assertEqual([c['document_id'] for c in result['citations'][:2]], [ident, ident])

    def test_single_term_evidence_is_a_last_resort_in_either_equivalent_scope(self):
        store, ident = self.ready(['calendar starts tomorrow.', 'calendar extends weekly.'])
        multi = 'calendar opening date'
        self.assertFalse(search(store, multi, [ident])['citations'])
        self.assertFalse(search(store, multi)['citations'])
        answer, trace = self.traced(store, multi, ids=[ident], allow_single_term=True)
        self.assertEqual(len(answer['citations']), 1)
        self.assertEqual(search(store, multi, allow_single_term=True), answer)
        self.assertFalse(search(store, multi, [], allow_single_term=True)['citations'])
        self.assertTrue(trace['candidates'][0]['single_term_fallback'])
        for absent in ('calendar L-93', 'calendar L93', 'calendar T#', 'unrelated description'):
            self.assertFalse(search(store, absent, [ident], allow_single_term=True)['citations'])
            self.assertFalse(search(store, absent, allow_single_term=True)['citations'])
        other = store.ingest(pdf_bytes(['calendar opening in spring.']), 'calendar.pdf')['document_id']
        rebuild(store)
        strong = search(store, multi, [ident, other], allow_single_term=True)
        self.assertEqual([c['document_id'] for c in strong['citations']], [other])
        self.assertEqual(search(store, multi, allow_single_term=True), strong)
        self.assertEqual(search(store, multi, [ident], allow_single_term=True), answer)

    def test_followup_does_not_lose_a_current_term_to_a_history_only_identifier(self):
        store, ident = self.ready(['BG472 names a sunset ticket.', 'A sunset ticket admits one guest.'])
        question = 'BG472\nWhich guest restrictions apply?'
        answer, trace = self.traced(store, question, ids=[ident], allow_single_term=True,
                                    priority_question='Which guest restrictions apply?')
        self.assertEqual([c['page_number'] for c in answer['citations']], [1, 2])
        self.assertEqual([c['page_number'] for c in trace['candidates'] if c.get('single_term_fallback')], [2])

    def test_current_condition_survives_both_fts_and_quote_limits(self):
        old = 'Lantern ferries river landing ticket schedule'
        pages = [f'{old} departure number {n}' for n in range(36)]
        pages.append('Holidays use the east pier. ' + 'Extra note. ' * 30)
        store, ident = self.ready(pages)
        current = 'What about holidays instead?'
        answer, trace = self.traced(store, old + '\n' + current, ids=[ident],
                                    priority_question=current, dialogue=True, allow_single_term=True)
        self.assertLessEqual(len(trace['candidates']), 30)
        self.assertLessEqual(len(answer['citations']), 5)
        self.assertIn(37, [c['page_number'] for c in answer['citations']])
        self.assertTrue(any(c['page_number'] < 37 for c in answer['citations']))
        self.assertEqual([c['citation_id'] for c in answer['citations']], list(range(1, len(answer['citations']) + 1)))

    def test_reference_keeps_weak_subject_among_repeated_attribute_only_hits(self):
        question = 'Where can I find hazelwood?'
        current = 'When does it close?'
        for n, copies in enumerate((['close'], ['close'] * 36, ['When does this gate close?'] * 36)):
            store, ident = self.ready([f'{phrase} counter {i}' for i, phrase in enumerate(copies)]
                                      + ['Hazelwood shuts at noon.'], name=f'attribute-{n}')
            result, trace = self.traced(store, question + '\n' + current, ids=[ident],
                                         priority_question=current, dialogue=True, allow_single_term=True)
            with self.subTest(case=n):
                self.assertLessEqual(len(trace['candidates']), 30)
                self.assertLessEqual(len(result['citations']), 5)
                self.assertIn(len(copies)+1, [c['page_number'] for c in result['citations'][:2]])
                self.assertTrue(any(c['page_number'] <= len(copies) for c in result['citations']))

    def test_existing_index_candidate_order_limits_fingerprint_and_quotes_do_not_change(self):
        pages = ['The except* handler has synthetic detail number %d.' % n for n in range(35)]
        store, ident = self.ready(pages)
        # Query the existing persisted index after reopening, without rebuilding it.
        before = self.snapshot(store)
        reopened = Store(store.root)
        query = 'except* 如何处理？'
        answer, trace = self.traced(reopened, query, ids=[ident])
        with patch('rag_app.retrieval.search._literal_policy', return_value=None):
            previous, old_trace = self.traced(reopened, query, ids=[ident])
        self.assertEqual(previous['outcome'], 'insufficient_evidence')
        self.assertEqual(len(answer['citations']), 5)
        self.assertEqual(len(trace['candidates']), 30)
        self.assertEqual(trace['index_id'], old_trace['index_id'])
        self.assertEqual(trace['query_terms'], old_trace['query_terms'])
        self.assertEqual(trace['candidate_snapshot_sha256'], old_trace['candidate_snapshot_sha256'])
        self.assertEqual([(c['chunk_id'], c['candidate_rank'], c['bm25_score']) for c in trace['candidates']],
                         [(c['chunk_id'], c['candidate_rank'], c['bm25_score']) for c in old_trace['candidates']])
        self.assertTrue(all(c['quote'] in pages for c in answer['citations']))
        self.assertEqual(before, self.snapshot(store))
        self.assertEqual(trace['config']['retrieval_contract_version'], 9)
        self.assertEqual(trace['config']['literal_policy']['version'], 'symbolic-identifier/3')
        self.assertTrue(all(c['decision'] == 'not_evaluated_after_limit' for c in trace['candidates'][5:]))

    def test_source_validation_still_precedes_literal_rescue(self):
        store, ident = self.ready(['except* source verification.'])
        with store.connection() as connection:
            connection.execute('UPDATE chunks SET start_offset=-1')
        with self.assertRaises(ServiceError) as failed:
            search(store, 'except* 如何处理？', [ident])
        self.assertEqual(failed.exception.code, 'SOURCE_IDENTITY_INVALID')

    def test_dense_hybrid_do_not_run_literal_policy_and_keep_scope(self):
        store, ident = self.ready(['except* code source.'])
        store.ingest(pdf_bytes(['except ordinary outside document.']), 'outside.pdf')
        encoder = FakeEncoder()
        rebuild(store, encoder=encoder)
        with patch('rag_app.retrieval.search._literal_policy', side_effect=AssertionError('Lexical-only policy')):
            for mode in ('dense', 'hybrid'):
                answer, trace = self.traced(store, 'except*', ids=[ident], mode=mode, encoder=encoder)
                self.assertEqual({c['document_id'] for c in answer['citations']}, {ident})
                self.assertIsNone(trace['literal_policy'])
                self.assertIsNone(trace['config']['literal_policy'])
                self.assertTrue(all('literal_match' not in c for c in trace['candidates']))

    def test_literal_trace_stays_inside_existing_retrieval_stage_schema(self):
        store, ident = self.ready(['except* code source.'])
        trace = QueryTrace('/search')
        trace.bind('except* 如何处理？', [ident])
        result = search(store, 'except* 如何处理？', [ident], trace=trace.record['retrieval'])
        trace.record['business_response'] = result
        self.assertNotIn('literal_policy', trace.record)
        self.assertEqual(validated_references(trace.record), {ident})
        self.assertEqual(trace.record['retrieval']['literal_policy']['state'], 'active')


if __name__ == '__main__':
    unittest.main()
