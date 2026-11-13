"""Controlled product-validation diagnostics; synthetic model responses only."""
import copy
import json
import tempfile
import unittest

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.retrieval.generation import InvalidGroundedResponse, grounded_response
from rag_app.retrieval.index import rebuild
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply


PUBLIC_ERROR = {
    "document_id": None,
    "status": "failed",
    "error": {
        "code": "GENERATION_INVALID_OUTPUT",
        "message": "生成结果未满足证据引用约定，请稍后重试或查看原文证据。",
    },
}
PRIVATE_MARKER = "UNTRUSTED_MODEL_CONTENT_MUST_NOT_ENTER_DIAGNOSTICS"


def answered():
    return {
        "outcome": "answered",
        "possible_causes": [{"text": "Check proxy configuration.", "citation_ids": [1]}],
        "steps": [{"text": "Inspect the proxy setting.", "citation_ids": [1]}],
        "verification": [{"text": "Repeat the request.", "citation_ids": [1]}],
    }


def bad_outputs():
    unknown = answered()
    unknown["steps"][0] = {"text": PRIVATE_MARKER, "citation_ids": [999]}
    duplicate = answered()
    duplicate["steps"][0] = {"text": PRIVATE_MARKER, "citation_ids": [1, 1]}
    return (
        (unknown, "steps.citation_ids_invalid"),
        (duplicate, "steps.citation_ids_duplicate"),
        ({"outcome": PRIVATE_MARKER}, "outcome_invalid"),
    )


class GroundedDiagnosticTests(unittest.TestCase):
    def test_fixed_reasons_preserve_public_error_and_inputs(self):
        evidence = [{
            "citation_id": 1, "document_id": "synthetic", "document_title": "Public fixture",
            "page_number": 1, "section": None, "document_version": None,
            "source_url": None, "quote": "Public proxy configuration guidance.",
        }]
        original_evidence = copy.deepcopy(evidence)
        for model_output, expected_reason in bad_outputs():
            with self.subTest(reason=expected_reason):
                original_output = copy.deepcopy(model_output)
                with self.assertRaises(InvalidGroundedResponse) as caught:
                    grounded_response(model_output, evidence)
                error = caught.exception
                self.assertEqual(error.http_status, 502)
                self.assertEqual(error.body(), PUBLIC_ERROR)
                self.assertEqual(error.reason, expected_reason)
                self.assertNotIn(PRIVATE_MARKER, error.reason)
                self.assertNotIn(PRIVATE_MARKER, str(error))
                self.assertEqual(model_output, original_output)
                self.assertEqual(evidence, original_evidence)


class GroundedDiagnosticHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.model_status = 200
        self.model_body = model_reply(answered())
        self.request_count = 0

        async def respond(request):
            self.request_count += 1
            return httpx.Response(self.model_status, json=self.model_body)

        app = create_app(
            self.temp.name, generation_enabled=True,
            model_transport=httpx.MockTransport(respond),
        )
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        document = app.state.store.ingest(pdf_bytes(), "public-synthetic.pdf")
        rebuild(app.state.store, [document["document_id"]])
        configure_model(self.client)

    def ask_with_trace(self):
        response = self.client.post("/ask", json={"question": "ZX768 proxy timeout"})
        self.assertEqual(response.headers["X-Trace-Status"], "stored")
        trace_response = self.client.get("/query-traces/" + response.headers["X-Trace-ID"])
        self.assertEqual(trace_response.status_code, 200)
        return response, trace_response.json()

    def test_structural_failures_record_only_controlled_reasons(self):
        for model_output, expected_reason in bad_outputs():
            with self.subTest(reason=expected_reason):
                self.model_body = model_reply(model_output)
                response, trace = self.ask_with_trace()
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json(), PUBLIC_ERROR)
                generation = trace["generation"]
                self.assertEqual(generation["validation_reason"], expected_reason)
                self.assertEqual(generation["status"], "failed")
                self.assertTrue(generation["attempted"])
                self.assertEqual(generation["execution_kind"], "mock_or_custom_transport")
                self.assertIsNone(generation["response"])
                self.assertIsNone(trace["business_response"])
                self.assertFalse(trace["evaluation"]["eligible_for_live_answer_evaluation"])
                self.assertNotIn(PRIVATE_MARKER, json.dumps(trace))
        self.assertEqual(self.request_count, 3)

    def test_success_and_other_failures_do_not_claim_structural_reason(self):
        response, trace = self.ask_with_trace()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["outcome"], "answered")
        self.assertNotIn("validation_reason", response.json()["generation"])
        self.assertNotIn("validation_reason", trace["generation"])

        bad_json = model_reply(answered())
        bad_json["message"]["content"] = "{" + PRIVATE_MARKER
        cases = (
            (200, bad_json, 502, "GENERATION_INVALID_OUTPUT"),
            (200, {}, 502, "GENERATION_INVALID_OUTPUT"),
            (401, {"message": PRIVATE_MARKER}, 503, "UPSTREAM_AUTH_FAILED"),
        )
        for status, body, expected_status, expected_code in cases:
            with self.subTest(status=status, code=expected_code):
                self.model_status, self.model_body = status, body
                response, trace = self.ask_with_trace()
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(response.json()["error"]["code"], expected_code)
                self.assertNotIn("validation_reason", trace["generation"])
                self.assertNotIn(PRIVATE_MARKER, json.dumps(trace))
        self.assertEqual(self.request_count, 4)
