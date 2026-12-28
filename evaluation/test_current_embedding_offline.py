"""Real local BGE against the current single-index architecture, synthetic data only.

Explicit opt-in entry point; not discovered by the default mock/offline suite.
"""
import argparse
import json
import os
from pathlib import Path
import resource
import socket
import tempfile
import time
import unittest
from unittest.mock import patch


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    production = Path(__file__).resolve().parents[1] / "data"
    if args.out.resolve().is_relative_to(production):
        parser.error("--out must not be inside production data")
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false",
                      PYTHONDONTWRITEBYTECODE="1")
    from evaluation.guard import install_offline_guard
    network = install_offline_guard()
    report = {"schema": "current-embedding-offline-v1", "synthetic_only": True,
              "live_generation": False}
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="rag-real-bge-") as folder:
        os.environ["TMPDIR"] = folder
        tempfile.tempdir = folder
        from tests.sqlite_isolation import install_sqlite_guard
        install_sqlite_guard(Path(folder))
        from rag_app.retrieval.embedding import BGEEmbedder, validate_vectors
        from rag_app.documents.records import Store
        from rag_app.retrieval.index import rebuild, status
        from rag_app.retrieval.search import search
        from rag_app.errors import ServiceError
        from tests.fixtures import pdf_bytes
        import numpy as np
        import torch

        with patch("socket.has_ipv6", False):
            encoder = BGEEmbedder(args.model_dir)
        report.update(load_seconds=time.perf_counter() - start,
                      fingerprint=encoder.fingerprint, contract=encoder.contract)

        class CurrentEmbeddingTests(unittest.TestCase):
            def make_store(self):
                root = Path(tempfile.mkdtemp(prefix="case-", dir=folder))
                store = Store(root)
                store.initialize()
                return store

            def test_reference_cls_l2_and_role_prefix(self):
                texts = ["数据库事务失败如何恢复？", "Python ExceptionGroup except*",
                         "中文接口 C++ --cache 3.12.11"]
                for role in ("document", "query"):
                    actual, counts = encoder.encode(texts, role)
                    inputs, _ = encoder.prepare(texts, role)
                    tokens = encoder.model.tokenizer(inputs, padding=True,
                                                     truncation=False, return_tensors="pt")
                    with torch.inference_mode():
                        hidden = encoder.model[0].auto_model(**tokens).last_hidden_state[:, 0]
                        expected = torch.nn.functional.normalize(hidden, p=2, dim=1).numpy()
                    error = float(np.max(np.abs(expected - actual)))
                    report[role + "_max_abs_reference_error"] = error
                    self.assertTrue(np.allclose(actual, expected, atol=2e-6, rtol=2e-5))
                    self.assertEqual(counts, tokens["attention_mask"].sum(1).tolist())

            def test_batched_alignment_and_full_input_budget(self):
                texts = ["测试编号 " + str(i) for i in range(9)]
                before = encoder.calls
                values, counts = encoder.encode(texts, "document")
                self.assertEqual(encoder.calls - before, 2)
                self.assertEqual(values.shape, (9, 512))
                self.assertEqual(len(counts), 9)
                validate_vectors(values, 9)
                for index in (0, 8):
                    single, _ = encoder.encode([texts[index]], "document")
                    self.assertTrue(np.allclose(values[index], single[0], atol=2e-6))
                boundary = "中" * 510
                self.assertEqual(encoder.prepare([boundary], "document")[1], [512])
                values, _ = encoder.encode([boundary], "document")
                validate_vectors(values, 1)
                for role, value in (("document", boundary + "中"), ("query", boundary)):
                    before = encoder.calls
                    with self.assertRaises(ServiceError) as error:
                        encoder.encode([value], role)
                    self.assertEqual(error.exception.code, "EMBEDDING_INPUT_TOO_LONG")
                    self.assertEqual(before, encoder.calls)
                report["boundary_document_tokens"] = 512

            def test_index_reopen_modes_source_quotes_and_deletion(self):
                store = self.make_store()
                one = store.ingest(pdf_bytes(["ZX768 database transaction recovery rollback"]),
                                   "recovery.pdf")["document_id"]
                two = store.ingest(pdf_bytes(["ZX999 network timeout connection diagnosis"]),
                                   "network.pdf")["document_id"]
                result = rebuild(store, encoder=encoder)
                self.assertEqual(result["vector_state"], "ready")
                reopened = Store(store.root)
                reopened.initialize()
                self.assertEqual(status(reopened, encoder)["vector"]["state"], "ready")
                for mode in ("lexical", "dense", "hybrid"):
                    answer = search(reopened, "ZX768 database rollback", [one],
                                    mode=mode, encoder=encoder)
                    self.assertEqual(answer["outcome"], "evidence_found")
                    self.assertTrue(answer["citations"])
                    for quote in answer["citations"]:
                        self.assertEqual(quote["document_id"], one)
                        self.assertIn(quote["quote"], reopened.page(one, quote["page_number"])["text"])
                reopened.delete(one, lambda _: None)
                reopened = Store(store.root)
                reopened.initialize()
                for mode in ("dense", "hybrid"):
                    answer = search(reopened, "ZX999 network timeout", [two],
                                    mode=mode, encoder=encoder)
                    self.assertTrue(answer["citations"])
                    self.assertTrue(all(q["document_id"] == two for q in answer["citations"]))
                report["indexed_synthetic_chunks"] = result["chunk_count"]
                report["retrieval_modes_verified"] = ["lexical", "dense", "hybrid"]

            def test_failed_encoding_keeps_committed_index_then_token_split_retry(self):
                from rag_app.retrieval.splitting import local_token_splitter
                store = self.make_store()
                # Exercise the real reader, including a token boundary with repeated spaces.
                text = "中文技术资料数据库恢复。" * 80
                spaced = "甲" * 128 + "   " + "乙" * 129
                one = store.ingest(text.encode(), "oversize.txt")["document_id"]
                two = store.ingest(spaced.encode(), "spaces.txt")["document_id"]
                rebuild(store)
                before = status(store)
                with self.assertRaises(ServiceError) as error:
                    rebuild(store, encoder=encoder)
                self.assertEqual(error.exception.code, "EMBEDDING_INPUT_TOO_LONG")
                self.assertEqual(status(store), before)
                self.assertEqual(store.page(one, 1)["text"], text)
                splitter = local_token_splitter(args.model_dir)
                result = rebuild(store, encoder=encoder, splitter=splitter)
                self.assertEqual(result["vector_state"], "ready")
                answer = search(store, "数据库恢复", [one], mode="hybrid", encoder=encoder)
                self.assertTrue(answer["citations"])
                for mode in ("lexical", "dense", "hybrid"):
                    found = search(store, "乙乙", [two], mode=mode, encoder=encoder)
                    self.assertTrue(found["citations"])
                    for citation in found["citations"]:
                        self.assertEqual(citation["document_id"], two)
                        self.assertIn(citation["quote"], spaced)
                report["explicit_token_split_chunks"] = result["chunk_count"]
                report["oversize_rebuild_error"] = error.exception.code

        result = unittest.TextTestRunner(verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(CurrentEmbeddingTests))
    report.update(tests=result.testsRun, skipped=len(result.skipped),
                  failures=len(result.failures), errors=len(result.errors),
                  network_attempts=len(network),
                  elapsed_seconds=time.perf_counter() - start,
                  peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "contract"}, ensure_ascii=False))
    return 0 if result.wasSuccessful() and not result.skipped and not network else 1


if __name__ == "__main__":
    raise SystemExit(main())
