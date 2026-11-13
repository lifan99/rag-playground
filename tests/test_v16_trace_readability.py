"""Reference and purge contracts using synthetic records and temporary archives."""
import json
from pathlib import Path
import tempfile
import unittest

from rag_app.tracing import QueryTrace, TraceArchive, referenced_documents, validated_references


class TraceReferenceContractTests(unittest.TestCase):
    def test_nested_references_and_null_scope_remain_supported(self):
        record = QueryTrace("/search").finish(200)
        record["evaluation"]["nested"] = [
            {"document_id": "nested-document"},
            {"document_ids": ["scope-document", "nested-document"]},
            {"document_ids": None},
        ]
        self.assertEqual(
            validated_references(record), {"nested-document", "scope-document"},
        )

    def test_permissive_collection_does_not_replace_strict_validation(self):
        cases = [
            ({"document_id": {"document_id": "nested"}}, {"nested"}),
            ({"document_ids": {"document_id": "nested"}}, {"nested"}),
            ({"document_ids": ["visible", {"document_id": "not-traversed"}]}, {"visible"}),
            ({"document_id": None}, set()),
        ]
        for fields, collected in cases:
            with self.subTest(fields=fields):
                self.assertEqual(referenced_documents(fields), collected)
                record = QueryTrace("/search").finish(200)
                record["evaluation"]["nested"] = fields
                with self.assertRaises(ValueError):
                    validated_references(record)

    def test_bad_later_record_prevents_partial_purge_and_releases_writer(self):
        for invalid_json in (True, False):
            with self.subTest(invalid_json=invalid_json):
                with tempfile.TemporaryDirectory(prefix="rag-trace-contract-") as directory:
                    archive = TraceArchive(Path(directory))
                    matching = QueryTrace("/search").finish(200)
                    matching["document_ids"] = ["target"]
                    archive.save(matching)
                    malformed = QueryTrace("/search").finish(200)
                    archive.save(malformed)
                    malformed["evaluation"]["nested"] = {"document_ids": [42]}
                    encoded = "{" if invalid_json else json.dumps(malformed)
                    with archive._connection() as conn:
                        conn.execute(
                            "UPDATE query_traces SET record=? WHERE trace_id=?",
                            (encoded, malformed["trace_id"]),
                        )
                    with self.assertRaises(ValueError):
                        archive.purge_document("target")
                    self.assertIsNotNone(archive.read(matching["trace_id"]))
                    archive.delete(malformed["trace_id"])
                    self.assertEqual(archive.purge_document("target"), 1)
                    self.assertIsNone(archive.read(matching["trace_id"]))
