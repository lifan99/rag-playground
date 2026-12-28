"""Synthetic shape diagnostics and unchanged evidence boundaries."""
import json
import unittest

from rag_app.retrieval.generation import InvalidGroundedResponse, grounded_response, response_shape


class AnswerContractTests(unittest.TestCase):
    def test_short_answer_uses_only_supplied_quotes_and_a_single_format(self):
        evidence = [{"citation_id": 1}, {"citation_id": 3}]
        item = {"text": "Closed on Wednesdays.", "citation_ids": [3]}
        answer = {"outcome": "answered", "short_answer": item}
        result = grounded_response(answer, evidence, allow_short=True)
        self.assertEqual(result["answer"], "Closed on Wednesdays. [1]")
        self.assertEqual(result["citations"], [{"citation_id": 1}])
        for payload in ({**answer, "claims": [item]}, {**answer, "steps": []},
                        {"outcome": "answered", "claims": [item]},
                        {**answer, "short_answer": {**item, "citation_ids": [2]}},
                        {**answer, "outcome": "insufficient_evidence", "message": "Unknown"}):
            with self.subTest(payload=payload), self.assertRaises(InvalidGroundedResponse):
                grounded_response(payload, evidence, allow_short=True)

    def test_missing_wrong_empty_and_oversized_sections_remain_invalid(self):
        evidence = [{"citation_id": 1}]
        for value in (None, "private-marker", {}, [], [{}] * 13):
            payload = {"outcome": "answered", "possible_causes": value}
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(InvalidGroundedResponse) as failure:
                    grounded_response(payload, evidence)
                self.assertEqual(failure.exception.reason, "possible_causes.entries_invalid")
        with self.assertRaises(InvalidGroundedResponse):
            grounded_response({"outcome": "answered"}, evidence)

    def test_shape_is_bounded_and_does_not_copy_keys_or_values(self):
        payload = {"outcome": "private-marker", "possible_causes": ["private-marker"] * 1000,
                   "steps": {"private-marker": "private-marker"}, "private-marker": "private-marker"}
        shape = response_shape(payload)
        self.assertNotIn("private-marker", json.dumps(shape))
        self.assertEqual(shape["possible_causes"], {"type": "array", "length_capped_100": 100})
        self.assertEqual(shape["verification"], {"type": "missing"})
        self.assertEqual(response_shape(None), {"root": {"type": "null"}})

    def test_citations_are_never_inferred_or_repaired(self):
        entry = {"text": "A source-supported fact.", "citation_ids": [999]}
        payload = {"outcome": "answered", **{f: [entry] for f in ("possible_causes", "steps", "verification")}}
        with self.assertRaises(InvalidGroundedResponse) as failure:
            grounded_response(payload, [{"citation_id": 1}])
        self.assertEqual(failure.exception.reason, "possible_causes.citation_ids_invalid")
