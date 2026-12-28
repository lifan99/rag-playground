"""Selection and identity boundaries, using synthetic in-memory records only."""
import json
import unittest

from rag_app.documents.evidence import decode_profile
from rag_app.retrieval.fusion import select_spans
from rag_app.retrieval.search import citations, select_lexical
from tests.test_fusion import item


class SelectionIdentityTests(unittest.TestCase):
    def test_bridge_replaces_multiple_spans_at_first_position_and_keeps_adjacent_span(self):
        rows = [item(1, 0, 2, 'ab'), item(2, 0, 2, 'xy', doc='b'),
                item(3, 6, 8, 'gh'), item(4, 1, 7, 'bcdefg'), item(5, 8, 10, 'ij')]
        charged_texts = []

        def count(text):
            charged_texts.append(text)
            return len(text) + 10

        selected, decisions, used = select_spans(
            rows, {('a', 1): 'abcdefghij', ('b', 1): 'xy'}, count, budget=42, limit=3)
        self.assertEqual([row['chunk_id'] for row in selected], [1, 2, 5])
        self.assertEqual([row['text'] for row in selected], ['abcdefgh', 'xy', 'ij'])
        self.assertEqual(selected[0]['members'], [1, 3, 4])
        self.assertEqual(used, 42)
        self.assertEqual(charged_texts, ['ab', 'xy', 'gh', 'abcdefgh', 'ij'])
        self.assertEqual([row['decision'] for row in decisions],
                         ['selected', 'selected', 'selected', 'merged', 'selected'])

    def test_rejected_bridge_keeps_budget_and_duplicate_skips_counting(self):
        rows = [item(1, 0, 2, 'ab'), item(2, 6, 8, 'gh'),
                item(3, 1, 7, 'bcdefg'), item(4, 0, 1, 'a'), item(5, 8, 9, 'i')]
        charged_texts = []

        def count(text):
            charged_texts.append(text)
            return len(text)

        selected, decisions, used = select_spans(rows, {('a', 1): 'abcdefghi'}, count, budget=5)
        self.assertEqual([row['text'] for row in selected], ['ab', 'gh', 'i'])
        self.assertEqual(used, 5)
        self.assertEqual(charged_texts, ['ab', 'gh', 'abcdefgh', 'i'])
        self.assertEqual([row['decision'] for row in decisions],
                         ['selected', 'selected', 'merged_span_exceeds_budget', 'duplicate_span', 'selected'])

    def test_limit_still_counts_complete_candidate_before_rejecting_it(self):
        charged_texts = []

        def count(text):
            charged_texts.append(text)
            return len(text)

        selected, decisions, used = select_spans(
            [item(1, 0, 2, 'ab'), item(2, 2, 4, 'cd')],
            {('a', 1): 'abcd'}, count, budget=2, limit=1)
        self.assertEqual(charged_texts, ['ab', 'cd'])
        self.assertEqual(decisions[-1]['decision'], 'evidence_limit')
        self.assertEqual((len(selected), used), (1, 2))

    def test_malformed_manifest_shapes_and_page_types_keep_field_reason(self):
        row = {'evidence_document_id': 'a', 'document_id': 'a', 'identity_version': 1,
               'parser_spec_json': '{}', 'source_sha256': 'a' * 64,
               'chunking_spec_json': None, 'revision_id': 'wrong'}
        malformed = [None, {}, [], [None], [[]], [[1]], [[1, 'a' * 64, 'extra']],
                     [[True, 'a' * 64]], [[1.0, 'a' * 64]], [['1', 'a' * 64]],
                     [[2, 'a' * 64]], [[1, None]], [[1, 'A' * 64]],
                     [[1, 'a' * 64], [3, 'b' * 64]]]
        for manifest in malformed:
            with self.subTest(manifest=manifest):
                profile = decode_profile({**row, 'page_manifest_json': json.dumps(manifest)})
                self.assertEqual((profile.status, profile.reason), ('invalid', 'invalid_profile_fields'))
        profile = decode_profile({**row, 'page_manifest_json': json.dumps([[1, 'a' * 64]])})
        self.assertEqual(profile.reason, 'revision_mismatch')

    def test_lexical_numeric_exception_mutates_existing_observation(self):
        observation = {'decision': 'not_evaluated_after_limit', 'citation_id': None, 'overlap_terms': None}
        candidate = {'text': 'ZX768', 'document_id': 'a', 'page_number': 1, 'observed': observation}
        selected, observed = select_lexical([candidate], ['zx768', 'proxy'], 'tf', 'complementary')
        self.assertEqual(selected, [candidate])
        self.assertIs(observed[0], observation)
        self.assertEqual(observation['decision'], 'selected')
        self.assertEqual(observation['citation_id'], 1)

    def test_citations_keep_full_quote_and_title_fallback(self):
        row = {'document_id': 'a', 'metadata_json': '{"title": ""}', 'original_filename': 'source.pdf',
               'page_number': 2, 'document_version': None, 'source_url': None,
               'text': '  中文原文\n' * 1000}
        result = citations([row, {**row, 'metadata_json': '{"title": "Named"}'}])
        self.assertEqual([citation['citation_id'] for citation in result], [1, 2])
        self.assertEqual([citation['document_title'] for citation in result], ['source.pdf', 'Named'])
        self.assertEqual(result[0]['quote'], row['text'])
        self.assertIsNone(result[0].get('start_offset'))
        self.assertIsNone(result[0].get('end_offset'))
