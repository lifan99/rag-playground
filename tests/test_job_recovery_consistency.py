"""Two-database recovery rehearsal using only disposable synthetic fixtures.

The SQLite backup API copies each database separately while fixture writers are
idle. Deliberately mismatched snapshots expose boundaries; this is neither a
production restore command nor a cross-resource consistency validator.
"""
from contextlib import closing
import hashlib
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.job_worker import ServiceJobWorker
from rag_app.jobs import JobQueue, work
from rag_app.retrieval.index import rebuild, status
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes


class JobRecoveryConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rag-job-recovery-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store, self.queue = self.new_pair("source")
        self.document = self.ingest(self.store, "ZX782", "kept.pdf")

    def new_pair(self, name):
        store = Store(self.root / name)
        store.initialize()
        queue = JobQueue(store.root)
        queue.initialize()
        return store, queue

    def ingest(self, store, marker, filename):
        return store.ingest(pdf_bytes([marker + " synthetic recovery procedure"]),
                            filename)["document_id"]

    def enqueue(self, queue, document, origin="offline"):
        options = {"request_id": str(uuid4())} if origin == "http" else {}
        return queue.enqueue([document], **options)

    def backup_database(self, source, destination):
        # Both paths must belong to THIS synthetic fixture, even when the test
        # deliberately combines database generations. No raw WAL file copying.
        for path in (source, destination):
            self.assertTrue(path.resolve().is_relative_to(self.root.resolve()))
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
                self.assertEqual(dst.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(dst.execute("PRAGMA foreign_key_check").fetchall(), [])

    def snapshot(self, name, *, knowledge=None, jobs=None, originals=None):
        # There are no live fixture writers during these sequential copies.
        # SQLite provides per-database consistency, not a shared snapshot epoch.
        knowledge = knowledge or self.store
        jobs = jobs or self.queue
        originals = originals or knowledge.originals
        self.assertTrue(originals.resolve().is_relative_to(self.root.resolve()))
        destination = self.root / name
        destination.mkdir()
        self.backup_database(knowledge.db, destination / "knowledge.sqlite3")
        self.backup_database(jobs.db, destination / "jobs.sqlite3")
        shutil.copytree(originals, destination / "originals")
        return destination

    def reopen(self, root):
        store = Store(root)
        store.initialize()
        queue = JobQueue(root)
        queue.initialize()
        return store, queue

    def leave_running(self, store, queue, origin="offline"):
        # Construct an abandoned claim under the same lock as the real worker,
        # without launching a thread or pretending to have killed a process.
        with ServiceJobWorker(store):
            claim = queue._claim(origin=origin)
        self.assertIsNotNone(claim)
        return claim

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            threading.Event().wait(0.01)
        self.fail("Bounded synthetic worker did not reach the expected state")

    def assert_citations(self, store, document, marker):
        self.assertTrue(store.get(document)["queryable"])
        citations = search(store, marker, [document])["citations"]
        self.assertTrue(citations)
        for citation in citations:
            self.assertEqual(citation["document_id"], document)
            self.assertIn(citation["quote"], store.page(document, citation["page_number"])["text"])

    def assert_deleted(self, store, document, state):
        self.assertEqual(store.deletion_status(document)["state"], state)
        self.assertTrue(store.has_deleted_documents({document}))
        self.assertEqual(search(store, "ZX451")["citations"], [])
        for operation in (lambda: store.get(document), lambda: store.page(document, 1),
                          lambda: rebuild(store, [document])):
            with self.assertRaises(ServiceError) as caught:
                operation()
            self.assertEqual(caught.exception.code, "DOCUMENT_DELETED")
        with store.connection() as connection:
            for table in ("pages", "chunks", "document_evidence"):
                self.assertEqual(connection.execute(
                    "SELECT count(*) FROM " + table + " WHERE document_id=?",
                    (document,),
                ).fetchone()[0], 0)

    def originals_digest(self, store):
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in store.originals.iterdir()}

    def test_coherent_snapshot_preserves_all_six_task_states_and_index(self):
        success = self.enqueue(self.queue, self.document, "http")
        self.assertEqual(work(self.queue)["jobs"][0]["state"], "succeeded")
        failed = self.enqueue(self.queue, str(uuid4()))
        self.assertEqual(work(self.queue)["jobs"][0]["error_code"], "DOCUMENT_NOT_FOUND")
        cancelled = self.enqueue(self.queue, self.document)
        self.queue.cancel(cancelled["job_id"])
        interrupted = self.enqueue(self.queue, self.document, "http")
        self.leave_running(self.store, self.queue, "http")
        self.assertEqual(work(self.queue), {"recovered_interrupted": 1, "jobs": []})
        running = self.enqueue(self.queue, self.document)
        claim = self.leave_running(self.store, self.queue)
        self.assertEqual(claim[0], running["job_id"])
        queued = self.enqueue(self.queue, self.document, "http")
        expected_states = {success["job_id"]: "succeeded", failed["job_id"]: "failed",
                           cancelled["job_id"]: "cancelled", interrupted["job_id"]: "interrupted",
                           running["job_id"]: "running", queued["job_id"]: "queued"}
        before = {item["job_id"]: item for item in self.queue.list()}
        self.assertEqual({ident: item["state"] for ident, item in before.items()}, expected_states)
        before_index = status(self.store)
        before_originals = self.originals_digest(self.store)

        restored, queue = self.reopen(self.snapshot("coherent"))
        self.assertEqual({item["job_id"]: item for item in queue.list()}, before)
        self.assertEqual(status(restored), before_index)
        self.assertEqual(self.originals_digest(restored), before_originals)
        self.assert_citations(restored, self.document, "ZX782")
        self.assertEqual(queue.get(success["job_id"])["result"]["index_id"], before_index["index_id"])
        # Initialization alone is not recovery; starting a lock-owning worker is.
        self.assertEqual(queue.get(running["job_id"])["state"], "running")
        self.assertEqual({item["job_id"]: item for item in self.queue.list()}, before)

    def test_restored_running_http_task_requires_manual_retry(self):
        job = self.enqueue(self.queue, self.document, "http")
        claim = self.leave_running(self.store, self.queue, "http")
        restored, queue = self.reopen(self.snapshot("http-running"))
        before = status(restored)
        self.assertEqual(queue.get(job["job_id"])["state"], "running")

        with ServiceJobWorker(restored) as worker:
            worker.start()
            self.wait_for(lambda: worker.status()["state"] == "idle")
            recovered = queue.get(job["job_id"])
            self.assertEqual((recovered["state"], recovered["attempts"], recovered["error_code"]),
                             ("interrupted", 1, "WORKER_INTERRUPTED"))
            self.assertIsNone(recovered["result"])
            with restored.connection() as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM chunks").fetchone()[0], 0)
            with closing(sqlite3.connect(queue.db)) as connection:
                self.assertIsNone(connection.execute("SELECT claim_token FROM jobs WHERE job_id=?",
                                                     (job["job_id"],)).fetchone()[0])
            self.assertEqual(status(restored), before)
            self.assertFalse(restored.get(self.document)["queryable"])
            queue.retry(job["job_id"])
            worker.notify()
            done = self.wait_for(lambda: queue.get(job["job_id"])["state"] == "succeeded")
            self.assertTrue(done)
        final = queue.get(job["job_id"])
        self.assertEqual(final["attempts"], 2)
        self.assertEqual(final["result"]["index_id"], status(restored)["index_id"])
        self.assert_citations(restored, self.document, "ZX782")
        self.assertEqual(self.queue.get(claim[0])["state"], "running")
        self.assertFalse(self.store.get(self.document)["queryable"])

    def test_restored_running_offline_task_stays_manual_in_service(self):
        job = self.enqueue(self.queue, self.document)
        self.leave_running(self.store, self.queue)
        restored, queue = self.reopen(self.snapshot("offline-running"))
        self.assertEqual(queue.get(job["job_id"])["state"], "running")
        with ServiceJobWorker(restored) as worker:
            worker.start()
            recovered = queue.get(job["job_id"])
            self.assertEqual((recovered["state"], recovered["attempts"]), ("interrupted", 1))
            self.assertFalse(restored.get(self.document)["queryable"])
            queue.retry(job["job_id"])
            witness = self.enqueue(queue, self.document, "http")
            worker.notify()
            self.wait_for(lambda: queue.get(witness["job_id"])["state"] == "succeeded")
            # A completed HTTP task proves the real thread has consumed work;
            # the manually retried offline task must still be queued.
            self.assertEqual((queue.get(job["job_id"])["state"], queue.get(job["job_id"])["attempts"]),
                             ("queued", 1))
        result = work(queue)
        self.assertEqual([item["job_id"] for item in result["jobs"]], [job["job_id"]])
        self.assertEqual((result["jobs"][0]["state"], result["jobs"][0]["attempts"]), ("succeeded", 2))
        self.assert_citations(restored, self.document, "ZX782")
        self.assertEqual(self.queue.get(job["job_id"])["state"], "running")

    def test_index_commit_without_job_receipt_restores_as_interrupted(self):
        job = self.enqueue(self.queue, self.document)
        # Real rebuild commits knowledge, then the separately persisted receipt
        # fails. This is a deterministic completion-write failure, not a power cut.
        with patch.object(self.queue, "_finish", side_effect=sqlite3.OperationalError("synthetic receipt failure")):
            with self.assertRaises(sqlite3.OperationalError):
                work(self.queue)
        committed = status(self.store)["index_id"]
        self.assertIsNotNone(committed)
        self.assertEqual(self.queue.get(job["job_id"])["state"], "running")
        self.assert_citations(self.store, self.document, "ZX782")
        restored, queue = self.reopen(self.snapshot("commit-without-receipt"))
        self.assertEqual(work(queue), {"recovered_interrupted": 1, "jobs": []})
        recovered = queue.get(job["job_id"])
        self.assertEqual((recovered["state"], recovered["attempts"], recovered["result"]),
                         ("interrupted", 1, None))
        self.assertEqual(status(restored)["index_id"], committed)
        self.assert_citations(restored, self.document, "ZX782")
        queue.retry(job["job_id"])
        completed = work(queue)["jobs"][0]
        self.assertEqual((completed["state"], completed["attempts"]), ("succeeded", 2))
        self.assertNotEqual(completed["result"]["index_id"], committed)
        self.assertEqual(completed["result"]["index_id"], status(restored)["index_id"])
        self.assertEqual(status(self.store)["index_id"], committed)
        self.assertEqual(self.queue.get(job["job_id"])["state"], "running")

    def test_failed_rebuild_receipt_preserves_committed_index_until_manual_retry(self):
        rebuild(self.store)
        before = status(self.store)
        before_search = search(self.store, "ZX782")
        job = self.enqueue(self.queue, self.document)
        with self.store.connection() as connection:
            connection.execute("""CREATE TRIGGER reject_recovery_chunks BEFORE INSERT ON chunks
                BEGIN SELECT RAISE(FAIL, 'synthetic write failure'); END""")
        failed = work(self.queue)["jobs"][0]
        self.assertEqual((failed["state"], failed["error_code"]), ("failed", "INDEX_BUILD_FAILED"))
        restored, queue = self.reopen(self.snapshot("failed-rebuild"))
        self.assertEqual(work(queue), {"recovered_interrupted": 0, "jobs": []})
        self.assertEqual(queue.get(job["job_id"]), failed)
        self.assertEqual(status(restored), before)
        self.assertEqual(search(restored, "ZX782"), before_search)
        self.assert_citations(restored, self.document, "ZX782")
        with restored.connection() as connection:
            connection.execute("DROP TRIGGER reject_recovery_chunks")
        queue.retry(job["job_id"])
        done = work(queue)["jobs"][0]
        self.assertEqual((done["state"], done["attempts"]), ("succeeded", 2))
        self.assertEqual(done["result"]["index_id"], status(restored)["index_id"])
        self.assertNotEqual(status(restored)["index_id"], before["index_id"])
        self.assertEqual(self.queue.get(job["job_id"]), failed)
        self.assertEqual(status(self.store), before)

    def test_success_receipt_with_older_unindexed_knowledge_is_not_index_proof(self):
        older = self.snapshot("before-index")
        job = self.enqueue(self.queue, self.document, "http")
        succeeded = work(self.queue)["jobs"][0]
        mixed = self.snapshot("success-with-old-knowledge", knowledge=Store(older))
        restored, queue = self.reopen(mixed)
        self.assertEqual(queue.get(job["job_id"]), succeeded)
        self.assertIsNotNone(succeeded["result"]["index_id"])
        self.assertIsNone(status(restored)["index_id"])
        self.assertFalse(restored.get(self.document)["queryable"])
        self.assertEqual(search(restored, "ZX782")["citations"], [])
        with self.assertRaises(ServiceError) as caught:
            search(restored, "ZX782", [self.document])
        self.assertEqual(caught.exception.code, "DOCUMENT_NOT_QUERYABLE")
        self.assertEqual(work(queue), {"recovered_interrupted": 0, "jobs": []})
        self.assertFalse(restored.get(self.document)["queryable"])
        self.assert_citations(self.store, self.document, "ZX782")

    def test_old_success_receipt_with_newer_index_is_only_historical(self):
        job = self.enqueue(self.queue, self.document)
        succeeded = work(self.queue)["jobs"][0]
        older = self.snapshot("first-generation")
        added = self.ingest(self.store, "ZX983", "later.pdf")
        current = rebuild(self.store)
        self.assertNotEqual(current["index_id"], succeeded["result"]["index_id"])
        restored, queue = self.reopen(self.snapshot("new-index-old-receipt", jobs=JobQueue(older)))
        self.assertEqual(queue.get(job["job_id"]), succeeded)
        self.assertEqual(status(restored)["index_id"], current["index_id"])
        self.assertNotEqual(queue.get(job["job_id"])["result"]["index_id"], status(restored)["index_id"])
        self.assert_citations(restored, self.document, "ZX782")
        self.assert_citations(restored, added, "ZX983")

    def test_old_success_receipt_cannot_override_newer_deletion(self):
        deleted = self.ingest(self.store, "ZX451", "retired.pdf")
        job = self.enqueue(self.queue, deleted, "http")
        succeeded = work(self.queue)["jobs"][0]
        older = self.snapshot("success-before-delete")
        self.store.delete(deleted, lambda _: None)
        current = status(self.store)
        restored, queue = self.reopen(self.snapshot("tombstone-old-success", jobs=JobQueue(older)))
        self.assertEqual(queue.get(job["job_id"]), succeeded)
        self.assertNotEqual(succeeded["result"]["index_id"], current["index_id"])
        self.assertEqual(status(restored), current)
        self.assert_deleted(restored, deleted, "complete")
        self.assertFalse((restored.originals / (deleted + ".pdf")).exists())

    def test_surviving_queued_jobs_cannot_revive_pending_or_complete_deletions(self):
        for deletion_state in ("pending", "complete"):
            for origin in ("http", "offline"):
                with self.subTest(deletion_state=deletion_state, origin=origin):
                    label = deletion_state + "-" + origin
                    store, queue = self.new_pair(label + "-source")
                    kept = self.ingest(store, "ZX782", "kept.pdf")
                    deleted = self.ingest(store, "ZX451", "retired.pdf")
                    rebuild(store)
                    job = self.enqueue(queue, deleted, origin)
                    if deletion_state == "pending":
                        def archive_unavailable(_):
                            raise OSError("synthetic archive callback failure")
                        with self.assertLogs("rag_app.documents.records", level="ERROR"):
                            with self.assertRaises(ServiceError) as caught:
                                store.delete(deleted, archive_unavailable)
                        self.assertEqual(caught.exception.code, "DELETE_PENDING")
                    else:
                        store.delete(deleted, lambda _: None)
                    restored, restored_queue = self.reopen(self.snapshot(
                        label + "-restored", knowledge=store, jobs=queue))
                    original_exists = (restored.originals / (deleted + ".pdf")).exists()
                    self.assertEqual(original_exists, deletion_state == "pending")
                    if origin == "http":
                        with ServiceJobWorker(restored) as worker:
                            worker.start()
                            self.wait_for(lambda: restored_queue.get(job["job_id"])["state"] == "failed")
                    else:
                        work(restored_queue)
                    failed = restored_queue.get(job["job_id"])
                    self.assertEqual((failed["state"], failed["error_code"], failed["attempts"]),
                                     ("failed", "DOCUMENT_DELETED", 1))
                    restored_queue.retry(job["job_id"])
                    retried = work(restored_queue)["jobs"][0]
                    self.assertEqual((retried["state"], retried["error_code"], retried["attempts"]),
                                     ("failed", "DOCUMENT_DELETED", 2))
                    # Full-scope rebuilds must exclude revoked sources as well.
                    restored_queue.enqueue()
                    self.assertEqual(work(restored_queue)["jobs"][0]["state"], "succeeded")
                    self.assert_deleted(restored, deleted, deletion_state)
                    self.assert_citations(restored, kept, "ZX782")
                    self.assertEqual((restored.originals / (deleted + ".pdf")).exists(), original_exists)
                    if deletion_state == "pending":
                        purged = []
                        restored.delete(deleted, purged.append)
                        self.assertEqual(purged, [deleted])
                        self.assert_deleted(restored, deleted, "complete")
                        self.assertFalse((restored.originals / (deleted + ".pdf")).exists())
                    self.assertEqual(queue.get(job["job_id"])["state"], "queued")
                    self.assertEqual(store.deletion_status(deleted)["state"], deletion_state)

    def test_cancel_restored_queue_preserves_original_and_authoritative_rows(self):
        rebuild(self.store)
        job = self.enqueue(self.queue, self.document, "http")
        restored, queue = self.reopen(self.snapshot("cancellation"))
        before_document = restored.get(self.document)
        before_index = status(restored)
        before_originals = self.originals_digest(restored)
        with restored.connection() as connection:
            before_pages = [tuple(row) for row in connection.execute("SELECT * FROM pages")]
            before_evidence = [tuple(row) for row in connection.execute("SELECT * FROM document_evidence")]
        cancelled = queue.cancel(job["job_id"])
        self.assertEqual((cancelled["state"], cancelled["attempts"]), ("cancelled", 0))
        self.assertEqual(work(queue), {"recovered_interrupted": 0, "jobs": []})
        self.assertEqual(restored.get(self.document), before_document)
        self.assertEqual(status(restored), before_index)
        self.assertEqual(self.originals_digest(restored), before_originals)
        self.assertFalse(restored.has_deleted_documents({self.document}))
        with restored.connection() as connection:
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM pages")], before_pages)
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM document_evidence")], before_evidence)
        self.assert_citations(restored, self.document, "ZX782")
        self.assertEqual(self.queue.get(job["job_id"])["state"], "queued")

    def test_newer_queue_referencing_source_missing_from_older_knowledge_fails(self):
        rebuild(self.store)
        older = self.snapshot("before-new-upload")
        added = self.ingest(self.store, "ZX983", "later.pdf")
        job = self.enqueue(self.queue, added, "http")
        restored, queue = self.reopen(self.snapshot("missing-source", knowledge=Store(older)))
        before = status(restored)
        failed = work(queue)["jobs"][0]
        self.assertEqual((failed["job_id"], failed["state"], failed["error_code"]),
                         (job["job_id"], "failed", "DOCUMENT_NOT_FOUND"))
        self.assertEqual(status(restored), before)
        self.assertFalse((restored.originals / (added + ".pdf")).exists())
        self.assert_citations(restored, self.document, "ZX782")
        self.assertEqual(search(restored, "ZX983")["citations"], [])
        self.assertEqual(self.queue.get(job["job_id"])["state"], "queued")

    def test_newer_deleted_job_failure_cannot_repair_old_knowledge_tombstones(self):
        deleted = self.ingest(self.store, "ZX451", "retired.pdf")
        rebuild(self.store)
        job = self.enqueue(self.queue, deleted)
        older = self.snapshot("pre-deletion")
        self.store.delete(deleted, lambda _: None)
        failed = work(self.queue)["jobs"][0]
        self.assertEqual(failed["error_code"], "DOCUMENT_DELETED")
        restored, queue = self.reopen(self.snapshot("old-knowledge-new-failure", knowledge=Store(older)))
        self.assertEqual(queue.get(job["job_id"]), failed)
        # Unsafe mismatch is demonstrated, not silently reconciled: jobs are
        # not a tombstone ledger and initialization cannot recover missing facts.
        self.assertFalse(restored.has_deleted_documents({deleted}))
        self.assert_citations(restored, deleted, "ZX451")
        self.assertTrue((restored.originals / (deleted + ".pdf")).exists())
        self.assert_deleted(self.store, deleted, "complete")

    def test_complete_tombstone_with_old_originals_hides_but_does_not_erase_copy(self):
        deleted = self.ingest(self.store, "ZX451", "retired.pdf")
        rebuild(self.store)
        job = self.enqueue(self.queue, deleted)
        older = self.snapshot("pre-deletion-originals")
        old_file = older / "originals" / (deleted + ".pdf")
        expected_digest = hashlib.sha256(old_file.read_bytes()).hexdigest()
        self.store.delete(deleted, lambda _: None)
        restored, queue = self.reopen(self.snapshot(
            "complete-with-old-originals", originals=older / "originals"))
        self.assert_deleted(restored, deleted, "complete")
        failed = work(queue)["jobs"][0]
        self.assertEqual((failed["job_id"], failed["error_code"]), (job["job_id"], "DOCUMENT_DELETED"))
        purged = []
        self.assertTrue(restored.delete(deleted, purged.append)["already_deleted"])
        self.assertEqual(purged, [])
        # Complete deletion is idempotent and does not scan a mismatched backup.
        # Retrieval safety here is NOT evidence of physical erasure of this PDF.
        copied_file = restored.originals / (deleted + ".pdf")
        self.assertEqual(hashlib.sha256(copied_file.read_bytes()).hexdigest(), expected_digest)
        self.assert_deleted(restored, deleted, "complete")
        self.assert_citations(restored, self.document, "ZX782")
        self.assertFalse((self.store.originals / (deleted + ".pdf")).exists())


if __name__ == "__main__":
    unittest.main()
