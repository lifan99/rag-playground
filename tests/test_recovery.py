"""Fault injection in temporary databases; no user data or live services."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.documents.records import Store
from tests.fixtures import pdf_bytes


class RecoveryDiagnosticsTests(unittest.TestCase):

    def test_ingest_logs_safe_exception_context_and_failed_state_write(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.initialize()
            with store.connection() as conn:
                conn.executescript("""
                    CREATE TRIGGER reject_failed BEFORE UPDATE OF status ON documents
                    WHEN NEW.status='failed'
                    BEGIN SELECT RAISE(FAIL, 'private state failure'); END;
                """)
            from rag_app.documents.records import ServiceError
            with patch("rag_app.documents.processing.PdfReader", side_effect=ValueError("private PDF contents")):
                with self.assertLogs("rag_app.documents.records", level="ERROR") as logs:
                    with self.assertRaises(ServiceError) as caught:
                        store.ingest(pdf_bytes(), "fixture.pdf")
            error = caught.exception
            self.assertEqual(error.code, "PARSE_FAILED")
            self.assertIn("失败状态暂时无法保存", error.message)
            self.assertIn("ingest_parse", "\n".join(logs.output))
            self.assertIn("ingest_persist_failure", "\n".join(logs.output))
            self.assertNotIn("private", error.message + "\n".join(logs.output))
            self.assertEqual(list(store.originals.iterdir()), [])
