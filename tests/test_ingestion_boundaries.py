"""The upload service uses one parser boundary without building an index."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_app.api import create_app
from tests.fixtures import pdf_bytes


class IngestionBoundaryTests(unittest.TestCase):
    def test_upload_uses_unified_parser_but_indexes_separately(self):
        from rag_app.documents import parsing

        with tempfile.TemporaryDirectory() as directory:
            with TestClient(create_app(Path(directory))) as client:
                with patch.object(parsing, "parse_document", wraps=parsing.parse_document) as parse:
                    for name, content, media, source_unit in (
                        ("proof.pdf", pdf_bytes(["valvetorque is 37 Nm"]), "application/pdf", 1),
                        ("proof.csv", b"name,value\nvalvetorque,37\n", "text/csv", 2),
                    ):
                        with self.subTest(name=name):
                            posted = client.post("/documents", files={"file": (name, content, media)})
                            self.assertEqual(posted.status_code, 201, posted.text)
                            document_id = posted.json()["document_id"]
                            self.assertEqual(posted.json()["status"], "parsed")
                            self.assertFalse(posted.json()["queryable"])
                            built = client.post(f"/documents/{document_id}/index", json={})
                            self.assertEqual(built.status_code, 200, built.text)
                            self.assertTrue(built.json()["queryable"])
                            found = client.post("/search", json={"question": "valvetorque", "document_ids": [document_id]})
                            self.assertEqual(found.status_code, 200, found.text)
                            evidence = found.json()["citations"]
                            self.assertTrue(evidence, found.text)
                            self.assertEqual(evidence[0]["document_id"], document_id)
                            self.assertEqual(evidence[0]["page_number"], source_unit)
                            page = client.get(f"/documents/{document_id}/pages/{source_unit}")
                            self.assertEqual(page.status_code, 200, page.text)
                            self.assertIn("valvetorque", page.text)
                            self.assertEqual(client.get(f"/documents/{document_id}/file").content, content)
                    self.assertEqual([call.args[1] for call in parse.call_args_list], [".pdf", ".csv"])
