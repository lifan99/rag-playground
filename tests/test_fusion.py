from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
import unittest
from rag_app.retrieval.fusion import rrf, select_spans
from rag_app.errors import ServiceError

def item(i, start=0, end=3, text='abc', doc='a', generation='g'):
    return {'index_id': generation, 'chunk_id': i, 'document_id': doc, 'revision_id': 'r', 'page_number': 1, 'start_offset': start, 'end_offset': end, 'text': text, 'raw_score': float(i), 'score_direction': 'higher'}

class FusionTests(unittest.TestCase):

    def test_rrf_hand_calculation_duplicates_missing_and_ties(self):
        rows = rrf({'lexical': [item(2), item(2), item(1)], 'dense': [item(1), item(3)]})
        self.assertEqual([r['chunk_id'] for r in rows], [1, 2, 3])
        self.assertAlmostEqual(rows[0]['fused_score'], 1 / 62 + 1 / 61)
        self.assertIsNone(rows[1]['branches']['dense'])
        self.assertEqual(rows[0]['branches']['lexical']['rank'], 2)
        tied = rrf({'a': [item(2), item(1)], 'b': [item(1), item(2)]})
        self.assertEqual([r['chunk_id'] for r in tied], [1, 2])

    def test_reject_mixed_generation_and_same_identity_different_text(self):
        for branches in [{'a': [item(1)], 'b': [item(1, generation='other')]}, {'a': [item(1)], 'b': [item(1, text='bad')]}]:
            with self.assertRaises(ServiceError):
                rrf(branches)

    def test_overlap_merge_complementary_and_cross_document_preserved(self):
        rows = [item(1, 0, 4, 'abcd'), item(2, 2, 6, 'cdef'), item(3, 1, 3, 'bc'), item(4, 7, 10, 'hij'), item(5, 0, 4, 'abcd', doc='b')]
        selected, decisions, used = select_spans(rows, {('a', 1): 'abcdefghij', ('b', 1): 'abcd'}, len, budget=20)
        self.assertEqual([s['text'] for s in selected], ['abcdef', 'hij', 'abcd'])
        self.assertEqual(selected[0]['members'], [1, 2])
        self.assertEqual(used, 13)
        self.assertEqual([d['decision'] for d in decisions], ['selected', 'merged', 'duplicate_span', 'selected', 'selected'])

    def test_complete_span_budget_and_bad_offset(self):
        selected, decisions, _ = select_spans([item(1), item(2, 3, 6, 'def')], {('a', 1): 'abcdef'}, len, budget=4)
        self.assertEqual([s['text'] for s in selected], ['abc'])
        self.assertEqual(decisions[-1]['decision'], 'budget_exceeded')
        with self.assertRaises(ServiceError):
            select_spans([item(1, text='bad')], {('a', 1): 'abc'}, len)
if __name__ == '__main__':
    unittest.main()
