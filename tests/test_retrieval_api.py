"""Public retrieval behavior using synthetic PDFs, temporary SQLite, and fake vectors."""
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.errors import ServiceError
from tests.fixtures import pdf_bytes


class FakeEncoder:
    contract = {"synthetic": True, "dimension": 512}
    fingerprint = sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()

    def token_count(self, text):
        return len(text.split()) + 2

    def prepare(self, texts, role):
        counts = [self.token_count(text) for text in texts]
        if any(count > 512 for count in counts):
            raise ServiceError(422, "EMBEDDING_INPUT_TOO_LONG", "Synthetic input is too long")
        return texts, counts

    def encode(self, texts, role):
        import numpy as np
        _, counts = self.prepare(texts, role)
        result = np.zeros((len(texts), 512), dtype=np.float32)
        for row, text in enumerate(texts):
            result[row, 0] = 1
            for column, term in enumerate(("alpha", "beta", "ZX768"), start=1):
                result[row, column] = 2 if term in text else 0
        result /= np.linalg.norm(result, axis=1, keepdims=True)
        return result, counts


def assert_vector_page(test, client, encoder, document, generation):
    state = client.get('/retrieval/status').json()
    test.assertEqual((state['index_id'], state['vector']['state']), (generation, 'ready'))
    for mode in ('dense', 'hybrid'):
        with patch.object(encoder, 'encode', wraps=encoder.encode) as encode:
            r = client.post('/search', json={'question': 'ZX768', 'document_ids': [document], 'retrieval_mode': mode})
        test.assertEqual(r.status_code, 200, r.text)
        encode.assert_called_once_with(['ZX768'], 'query')
        citation = r.json()['citations'][0]
        test.assertEqual((citation['document_id'], citation['page_number']), (document, 1))
        page = client.get(f'/documents/{document}/pages/1').json()
        test.assertIn(citation['quote'], page['text'])
        trace = client.get('/query-traces/' + r.headers['X-Trace-ID']).json()['retrieval']
        test.assertTrue(trace['branch_candidates']['dense'])
        if mode == 'hybrid':
            test.assertTrue(trace['branch_candidates']['lexical'])


@unittest.skipUnless(importlib.util.find_spec("numpy"), "Vector tests require the existing NumPy environment")
class RetrievalAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rag-retrieval-api-")
        self.root = Path(self.tmp.name)
        self.encoder = FakeEncoder()
        self.app = create_app(self.root, generation_enabled=False, embedding_encoder=self.encoder)
        self.client = TestClient(self.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def ready_document(self, text="alpha ZX768 proxy timeout. Check the upstream proxy configuration."):
        response = self.client.post("/documents", files={"file": ("public.pdf", pdf_bytes([text]), "application/pdf")})
        self.assertEqual(response.status_code, 201, response.text)
        ident = response.json()["document_id"]
        indexed = self.client.post(f"/documents/{ident}/index", json={})
        self.assertEqual(indexed.status_code, 200, indexed.text)
        self.assertTrue(indexed.json()["queryable"])
        self.assertNotIn("text", indexed.json())
        return ident

    def assert_trace_headers(self, response):
        self.assertTrue(response.headers["X-Trace-ID"])
        self.assertIn(response.headers["X-Trace-Status"], ("stored", "unconfirmed"))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")

    def test_default_and_three_modes_keep_citations_and_scope(self):
        ident = self.ready_document()
        self.ready_document("beta ZX768 unrelated device. Check the secondary configuration.")
        query = {"question": "ZX768", "document_ids": [ident]}
        before = self.client.post("/search", json=query)
        self.assertEqual(before.status_code, 200, before.text)
        missing = self.client.post("/search", json={**query, "retrieval_mode": "dense"})
        self.assertEqual(missing.status_code, 409, missing.text)
        self.assertEqual(self.client.get("/retrieval/status").json()["vector"]["state"], "index_missing")
        built = self.client.post("/retrieval/index", json={})
        self.assertEqual(built.status_code, 200, built.text)
        status = self.client.get("/retrieval/status").json()
        self.assertEqual(status["index_id"], built.json()["index_id"])
        self.assertEqual(status["vector"]["state"], "ready")
        self.assertEqual(status["default_mode"], "lexical")
        self.assertEqual(status["lexical"], "tf")
        self.assertEqual((status["chunking"]["size"], status["chunking"]["overlap"]), (900, 120))
        for mode in ("lexical", "dense", "hybrid"):
            with self.subTest(mode=mode):
                response = self.client.post("/search", json={**query, "retrieval_mode": mode})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["outcome"], "evidence_found")
                self.assertTrue(response.json()["citations"])
                for citation in response.json()["citations"]:
                    self.assertEqual(citation["document_id"], ident)
                    page = self.client.get(f"/documents/{ident}/pages/{citation['page_number']}").json()
                    self.assertIn(citation["quote"], page["text"])
                self.assert_trace_headers(response)
                trace = self.client.get("/query-traces/" + response.headers["X-Trace-ID"]).json()
                self.assertEqual(trace["retrieval"]["requested_mode"], mode)
        self.assertEqual(before.json(), self.client.post("/search", json=query).json())

    def test_failed_rebuild_preserves_index_and_allows_retry(self):
        self.ready_document()
        self.assertEqual(self.client.post("/retrieval/index", json={}).status_code, 200)
        before = self.client.get("/retrieval/status").json()
        with patch.object(self.encoder, "encode", side_effect=ServiceError(422, "EMBEDDING_INPUT_TOO_LONG", "Synthetic failure")):
            failure = self.client.post("/retrieval/index", json={})
        self.assertEqual((failure.status_code, failure.json()["error"]["code"]), (422, "EMBEDDING_INPUT_TOO_LONG"))
        after = self.client.get("/retrieval/status").json()
        self.assertEqual((after["index_id"], after["vector"]["state"]), (before["index_id"], "ready"))
        self.assertEqual(self.client.post("/search", json={"question": "ZX768", "retrieval_mode": "hybrid"}).status_code, 200)
        self.assertEqual(self.client.post("/retrieval/index", json={}).status_code, 200)

    def test_infrastructure_failure_is_safe_and_retryable(self):
        self.ready_document()
        with patch.object(self.encoder, "encode", side_effect=RuntimeError("Synthetic runtime failure")):
            failure = self.client.post("/retrieval/index", json={})
        self.assertEqual((failure.status_code, failure.json()["error"]["code"]), (503, "RETRIEVAL_BUILD_FAILED"))
        self.assertEqual(self.client.post("/search", json={"question": "ZX768"}).status_code, 200)
        self.assertEqual(self.client.post("/retrieval/index", json={}).status_code, 200)

    def test_ordinary_index_preserves_active_vectors_and_parsed_upload(self):
        first = self.ready_document()
        generation = self.client.post('/retrieval/index', json={}).json()['index_id']
        raw = pdf_bytes(['beta repair instructions for another document.'])
        second = self.client.post('/documents', files={'file': ('beta.pdf', raw)}).json()['document_id']
        for _ in range(2):
            result = self.client.post(f'/documents/{second}/index', json={})
            self.assertEqual((result.status_code, (result.json().get('error') or {}).get('code')),
                             (409, 'VECTOR_INDEX_PRESERVED'), result.text)
            doc = self.client.get(f'/documents/{second}').json()
            self.assertEqual((doc['status'], doc['index_status'], doc['queryable']), ('parsed', 'not_indexed', False))
            self.assertEqual(self.client.get(f'/documents/{second}/file').content, raw)
            assert_vector_page(self, self.client, self.encoder, first, generation)
        self.assertEqual(self.client.post('/retrieval/index', json={}).status_code, 200)
        self.assertTrue(self.client.get(f'/documents/{second}').json()['queryable'])

    def test_request_boundaries_and_safe_trace_headers(self):
        ident = self.ready_document()
        invalid = [
            {"question": " "}, {"question": 12}, {"question": "x" * 1001},
            {"question": "ZX768", "retrieval_mode": "unknown"},
            {"question": "ZX768", "document_ids": []},
            {"question": "ZX768", "document_ids": [ident, ident]},
            {"question": "ZX768", "document_ids": ["invalid"]},
            {"question": "ZX768", "unexpected": True},
        ]
        for body in invalid:
            with self.subTest(body=body):
                response = self.client.post("/search", json=body)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "INVALID_REQUEST"))
                self.assert_trace_headers(response)
        self.assertEqual(self.client.post("/retrieval/index", json={}, headers={"Origin": "https://example.com"}).status_code, 403)
        self.assertEqual(self.client.post("/retrieval/index", content="{}").status_code, 415)
        self.assertEqual(self.client.post("/retrieval/index", json={"model_dir": "/arbitrary"}).status_code, 422)
        self.assertEqual(self.client.post("/retrieval/index", json={"chunking": "silently-truncate"}).status_code, 422)

    def test_trace_failure_does_not_change_retrieval(self):
        self.ready_document()
        with patch.object(self.app.state.traces, "save", side_effect=OSError("Synthetic archive failure")):
            response = self.client.post("/search", json={"question": "ZX768"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["outcome"], "evidence_found")
        self.assertEqual(response.headers["X-Trace-Status"], "unconfirmed")
        self.assert_trace_headers(response)

    def test_generation_stays_disabled(self):
        self.ready_document()
        self.assertEqual(self.client.get("/health").json()["generation"], {"configured": False, "enabled": False})
        response = self.client.post("/ask", json={"question": "ZX768"})
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "GENERATION_NOT_CONFIGURED"))
        self.assert_trace_headers(response)

    def test_unconfigured_and_failed_model_keep_tf_available(self):
        for name, extra, state, code in (
            ("unconfigured", {}, "not_configured", "EMBEDDING_NOT_CONFIGURED"),
            ("missing", {"embedding_model_dir": self.root / "missing-model"}, "unavailable", "EMBEDDING_UNAVAILABLE"),
        ):
            with self.subTest(case=name), TestClient(create_app(self.root / name, generation_enabled=False, **extra)) as client:
                self.assertEqual(client.get("/retrieval/status").json()["model"]["state"], state)
                document = client.post("/documents", files={"file": ("public.pdf", pdf_bytes(), "application/pdf")})
                self.assertEqual(document.status_code, 201, document.text)
                self.assertEqual(client.post(f"/documents/{document.json()['document_id']}/index", json={}).status_code, 200)
                lexical = client.post("/search", json={"question": "ZX768"})
                self.assertEqual(lexical.status_code, 200, lexical.text)
                self.assertEqual(lexical.json()["outcome"], "evidence_found")
                for mode in ("dense", "hybrid"):
                    response = client.post("/search", json={"question": "ZX768", "retrieval_mode": mode})
                    self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, code))
                    self.assert_trace_headers(response)
                self.assertEqual(client.post("/retrieval/index", json={}).status_code, 503)


class OfflineCLITests(unittest.TestCase):
    def test_scoped_cli_inherits_mode_and_rejects_requested_global_change(self):
        from rag_app.cli import main
        from rag_app.documents.records import Store
        from rag_app.retrieval.index import status
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder))
            store.initialize()
            document = store.ingest(pdf_bytes(), 'source.pdf')['document_id']
            public = ['--root', folder, 'rebuild']
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(public + ['--lexical', 'tf_technical']), 0)
                self.assertEqual(main(public + ['--document', document]), 0)
            before = status(store)
            self.assertEqual(before['lexical'], 'tf_technical')
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(public + ['--document', document, '--lexical', 'tf']), 1)
            self.assertEqual(json.loads(output.getvalue())['error_code'], 'LEXICAL_MODE_REQUIRES_FULL_REBUILD')
            self.assertEqual(status(store), before)

    def test_default_rebuild_is_lexical_and_status_reports_it(self):
        from rag_app.cli import main
        from rag_app.documents.records import Store
        with tempfile.TemporaryDirectory(prefix="rag-cli-") as folder:
            store = Store(Path(folder))
            store.initialize()
            store.ingest(pdf_bytes(), "public.pdf")
            output = io.StringIO()
            with redirect_stdout(output), patch("rag_app.retrieval.embedding.BGEEmbedder", side_effect=AssertionError("No implicit model loading")):
                self.assertEqual(main(["--root", folder, "rebuild"]), 0)
            rebuilt = json.loads(output.getvalue())
            self.assertEqual(rebuilt["vector_state"], "index_missing")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--root", folder, "status"]), 0)
            self.assertEqual(json.loads(output.getvalue())["index_id"], rebuilt["index_id"])

    def test_service_lock_rejects_cli_rebuild_before_creating_database(self):
        import fcntl
        from rag_app.cli import main
        with tempfile.TemporaryDirectory(prefix="rag-cli-lock-") as folder:
            root = Path(folder)
            with (root / ".local-service.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["--root", folder, "rebuild"]), 1)
                self.assertEqual(json.loads(output.getvalue())["error_code"], "LOCAL_SERVICE_RUNNING")
                self.assertEqual([item.name for item in root.iterdir()], [".local-service.lock"])

    def test_vector_model_must_be_explicit(self):
        from rag_app.cli import main
        with tempfile.TemporaryDirectory(prefix="rag-cli-options-") as folder:
            for options in (["--vectors"], ["--model-dir", folder]):
                with self.subTest(options=options), self.assertRaises(SystemExit) as error, patch("sys.stderr", new=io.StringIO()):
                    main(["--root", folder, "rebuild", *options])
                self.assertEqual(error.exception.code, 2)
            self.assertFalse(list(Path(folder).iterdir()))


class ModelManifestStartupTests(unittest.TestCase):
    """Reject bad manifests before importing or running a model."""
    required = ["config.json", "modules.json", "1_Pooling/config.json", "model.safetensors",
                "tokenizer.json", "tokenizer_config.json", "vocab.txt", "special_tokens_map.json",
                "sentence_bert_config.json", "config_sentence_transformers.json"]

    def test_malformed_manifest_keeps_tf_service_and_rejects_vector_modes(self):
        from rag_app.retrieval.embedding import BGE_REVISION
        files = {name: "0" * 64 for name in self.required}
        cases = {
            "missing_revision": {"files": files},
            "files_list": {"revision": BGE_REVISION, "files": self.required},
            "null_revision": {"revision": None, "files": files},
        }
        for name, manifest in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory(prefix="rag-manifest-startup-") as folder:
                root = Path(folder)
                model_dir = root / "model"
                model_dir.mkdir()
                (model_dir / "local-model-manifest.json").write_text(json.dumps(manifest))
                with TestClient(create_app(root / "synthetic-store", generation_enabled=False, embedding_model_dir=model_dir)) as client:
                    self.assertEqual(client.get("/health").status_code, 200)
                    self.assertEqual(client.get("/retrieval/status").json()["model"], {"state": "unavailable", "error_code": "MODEL_MANIFEST_INVALID"})
                    doc = client.post("/documents", files={"file": ("public.pdf", pdf_bytes(), "application/pdf")})
                    self.assertEqual(doc.status_code, 201, doc.text)
                    ident = doc.json()["document_id"]
                    self.assertEqual(client.post(f"/documents/{ident}/index", json={}).status_code, 200)
                    lexical = client.post("/search", json={"question": "ZX768", "retrieval_mode": "lexical"})
                    self.assertEqual(lexical.status_code, 200, lexical.text)
                    self.assertEqual(lexical.json()["outcome"], "evidence_found")
                    self.assertIn("ZX768", lexical.json()["citations"][0]["quote"])
                    self.assertEqual(client.post("/search", json={"question": "ZX768"}).json(), lexical.json())
                    for mode in ("dense", "hybrid"):
                        response = client.post("/search", json={"question": "ZX768", "retrieval_mode": mode})
                        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "EMBEDDING_UNAVAILABLE"))

    def test_wrong_revision_keeps_specific_mismatch_code(self):
        from rag_app.retrieval.embedding import BGEEmbedder
        with tempfile.TemporaryDirectory(prefix="rag-manifest-revision-") as folder:
            model_dir = Path(folder)
            (model_dir / "local-model-manifest.json").write_text(json.dumps({
                "revision": "different-revision", "files": {name: "0" * 64 for name in self.required}}))
            with self.assertRaises(ServiceError) as error:
                BGEEmbedder(model_dir)
            self.assertEqual(error.exception.code, "MODEL_REVISION_MISMATCH")


if __name__ == "__main__":
    unittest.main()
