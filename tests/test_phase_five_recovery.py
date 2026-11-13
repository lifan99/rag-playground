"""Offline recovery rehearsal, not a production backup/restore API.

All data is synthetic. A snapshot is taken while its source Store is idle;
SQLite backup includes WAL commits, and originals are copied separately.
"""
import hashlib
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes


class PhaseFiveRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rag-recovery-rehearsal-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "source")
        self.store.initialize()
        self.deleted = self.store.ingest(
            pdf_bytes(["ZX451 retired synthetic procedure"]), "retired.pdf"
        )["document_id"]
        self.kept = self.store.ingest(
            pdf_bytes(["ZX782 active synthetic repair procedure"]), "kept.pdf"
        )["document_id"]
        rebuild(self.store)

    def backup_to_fresh_directory(self, name):
        # Fixture-only: no concurrent writers, no real data or trace archive.
        destination = self.root / name
        destination.mkdir()
        with self.store.connection() as source:
            with sqlite3.connect(destination / "knowledge.sqlite3") as target:
                source.backup(target)
                self.assertEqual(target.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(target.execute("PRAGMA foreign_key_check").fetchall(), [])
        shutil.copytree(self.store.originals, destination / "originals")
        return destination

    def assert_deleted_boundary(self, store, expected_state):
        self.assertEqual(store.deletion_status(self.deleted)["state"], expected_state)
        self.assertTrue(store.has_deleted_documents({self.deleted}))
        self.assertEqual(search(store, "ZX451")["citations"], [])
        for read in (
            lambda: store.get(self.deleted),
            lambda: store.page(self.deleted, 1),
            lambda: rebuild(store, [self.deleted]),
        ):
            with self.assertRaises(ServiceError) as caught:
                read()
            self.assertEqual(caught.exception.code, "DOCUMENT_DELETED")
        with store.connection() as connection:
            for table in ("pages", "chunks", "document_evidence"):
                self.assertEqual(connection.execute(
                    "SELECT count(*) FROM " + table + " WHERE document_id=?",
                    (self.deleted,),
                ).fetchone()[0], 0)

    def assert_kept_boundary(self, store):
        citations = search(store, "ZX782", [self.kept])["citations"]
        self.assertTrue(citations)
        for citation in citations:
            self.assertEqual(citation["document_id"], self.kept)
            self.assertIn(citation["quote"], store.page(self.kept, citation["page_number"])["text"])
        source = self.store.originals / (self.kept + ".pdf")
        recovered = store.originals / (self.kept + ".pdf")
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),
                         hashlib.sha256(recovered.read_bytes()).hexdigest())

    def test_complete_tombstone_survives_backup_reopen_and_rebuild(self):
        self.store.delete(self.deleted, lambda _: None)
        root = self.backup_to_fresh_directory("complete-snapshot")
        restored = Store(root)
        restored.initialize()
        self.assert_deleted_boundary(restored, "complete")
        self.assert_kept_boundary(restored)
        self.assertFalse((restored.originals / (self.deleted + ".pdf")).exists())
        rebuild(restored)
        self.assert_deleted_boundary(restored, "complete")
        self.assertTrue(restored.delete(self.deleted, lambda _: None)["already_deleted"])

    def test_pending_snapshot_stays_hidden_then_retry_finishes(self):
        def unavailable_archive(_):
            raise OSError("synthetic archive failure")
        with self.assertLogs("rag_app.documents.records", level="ERROR"):
            with self.assertRaises(ServiceError) as caught:
                self.store.delete(self.deleted, unavailable_archive)
        self.assertEqual(caught.exception.code, "DELETE_PENDING")
        root = self.backup_to_fresh_directory("pending-snapshot")
        restored = Store(root)
        restored.initialize()
        self.assert_deleted_boundary(restored, "pending")
        self.assertTrue((restored.originals / (self.deleted + ".pdf")).exists())
        purged = []
        restored.delete(self.deleted, purged.append)
        self.assertEqual(purged, [self.deleted])
        self.assert_deleted_boundary(restored, "complete")
        self.assertFalse((restored.originals / (self.deleted + ".pdf")).exists())
        self.assert_kept_boundary(restored)
        # The rehearsal must not complete deletion in the original source.
        self.assertEqual(self.store.deletion_status(self.deleted)["state"], "pending")
        self.assertTrue((self.store.originals / (self.deleted + ".pdf")).exists())

    def test_restored_index_failure_rolls_back_then_retries_without_resurrection(self):
        self.store.delete(self.deleted, lambda _: None)
        restored = Store(self.backup_to_fresh_directory("failure-snapshot"))
        restored.initialize()
        expected = search(restored, "ZX782")
        with restored.connection() as connection:
            before = tuple(connection.execute("SELECT * FROM index_metadata").fetchone())
            connection.execute("""CREATE TRIGGER reject_recovery_index
                BEFORE INSERT ON chunks BEGIN SELECT RAISE(FAIL, 'synthetic'); END""")
        with self.assertRaises(ServiceError) as caught:
            rebuild(restored)
        self.assertEqual(caught.exception.code, "INDEX_BUILD_FAILED")
        with restored.connection() as connection:
            self.assertEqual(tuple(connection.execute("SELECT * FROM index_metadata").fetchone()), before)
            connection.execute("DROP TRIGGER reject_recovery_index")
        self.assertEqual(search(restored, "ZX782"), expected)
        self.assert_deleted_boundary(restored, "complete")
        rebuild(restored)
        self.assert_deleted_boundary(restored, "complete")
        self.assert_kept_boundary(restored)

    def test_predeletion_backup_is_not_safe_to_promote(self):
        old_root = self.backup_to_fresh_directory("old-snapshot")
        self.store.delete(self.deleted, lambda _: None)
        old = Store(old_root)
        old.initialize()
        # A deliberately stale isolated copy demonstrates the recovery boundary:
        # initialization cannot infer deletion facts absent from that backup.
        self.assertTrue(search(old, "ZX451")["citations"])
        self.assertFalse(old.has_deleted_documents({self.deleted}))
        self.assertTrue(self.store.has_deleted_documents({self.deleted}))
        self.assert_deleted_boundary(self.store, "complete")
