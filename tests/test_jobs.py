"""Offline queue contract: isolated synthetic Stores, no service or model calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import fcntl
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.jobs import JobConflict, JobQueue, main, work
from rag_app.retrieval.index import rebuild, status
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rag-jobs-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.queue = JobQueue(self.root)
        self.queue.initialize()

    def ready(self, text="ZX768 synthetic proxy repair"):
        store = Store(self.root)
        store.initialize()
        ident = store.ingest(pdf_bytes([text]), "synthetic.pdf")["document_id"]
        rebuild(store)
        return store, ident

    def test_queue_is_durable_and_separate_from_knowledge(self):
        ident = str(uuid4())
        job = self.queue.enqueue([ident, ident.upper()], lexical="tf_technical")
        self.assertEqual(job["payload"]["document_ids"], [ident])
        self.assertEqual(job["payload"]["lexical"], "tf_technical")
        self.assertNotIn("claim_token", job)
        self.assertEqual(job["attempts"], 0)
        self.assertIsNone(job["result"])
        reopened = JobQueue(self.root)
        reopened.initialize()
        self.assertEqual(reopened.list(), [job])
        self.assertFalse((self.root / "knowledge.sqlite3").exists())
        self.assertFalse((self.root / "originals").exists())

    def test_validation_rejects_bad_limits_modes_and_ids(self):
        for count in (0, 6, True, 1.5, "2"):
            with self.subTest(max_attempts=count), self.assertRaises(ValueError):
                self.queue.enqueue(max_attempts=count)
        for scope in ([], ["invalid"]):
            with self.subTest(scope=scope), self.assertRaises((ValueError, ServiceError)):
                self.queue.enqueue(scope)
        with self.assertRaises(ValueError):
            self.queue.enqueue(lexical="unknown")
        for count in (0, 101, True, 1.5):
            with self.subTest(max_jobs=count), self.assertRaises(ValueError):
                work(self.queue, max_jobs=count)
        self.assertEqual(self.queue.list(), [])

    def test_unknown_job_and_queued_only_cancellation(self):
        with self.assertRaises(JobConflict):
            self.queue.get("missing")
        job = self.queue.enqueue()
        cancelled = self.queue.cancel(job["job_id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["attempts"], 0)
        for operation in (self.queue.cancel, self.queue.retry):
            with self.assertRaises(JobConflict):
                operation(job["job_id"])
        self.assertEqual(work(self.queue)["jobs"], [])
        self.assertFalse((self.root / "knowledge.sqlite3").exists())

    def test_claim_is_atomic_and_owns_completion(self):
        first, second = self.queue.enqueue(), self.queue.enqueue()
        barrier = Barrier(4)
        def claim():
            barrier.wait(timeout=10)
            return JobQueue(self.root)._claim()
        with ThreadPoolExecutor(max_workers=4) as executor:
            claims = list(executor.map(lambda _: claim(), range(4)))
        claimed = [claim for claim in claims if claim is not None]
        self.assertEqual(len(claimed), 1)
        ident, token, _ = claimed[0]
        self.assertEqual(ident, first["job_id"])
        self.assertEqual(self.queue.get(ident)["attempts"], 1)
        with self.assertRaises(JobConflict):
            self.queue._finish(ident, "wrong-owner", result={})
        self.assertEqual(self.queue.get(ident)["state"], "running")
        self.queue._finish(ident, token, result={"synthetic": True})
        with self.assertRaises(JobConflict):
            self.queue._finish(ident, token, result={})
        self.assertEqual(self.queue._claim()[0], second["job_id"])

    def test_cancel_and_claim_race_has_one_terminal_outcome(self):
        for _ in range(8):
            job = self.queue.enqueue()
            barrier = Barrier(2)
            def claim():
                barrier.wait(timeout=10)
                return self.queue._claim()
            def cancel():
                barrier.wait(timeout=10)
                try:
                    return self.queue.cancel(job["job_id"])
                except JobConflict:
                    return None
            with ThreadPoolExecutor(max_workers=2) as executor:
                claimed, cancelled = executor.submit(claim), executor.submit(cancel)
                claimed, cancelled = claimed.result(), cancelled.result()
            if cancelled is not None:
                self.assertIsNone(claimed)
                self.assertEqual(self.queue.get(job["job_id"])["attempts"], 0)
            else:
                self.assertEqual(claimed[0], job["job_id"])
                self.queue._finish(claimed[0], claimed[1], result={})
                self.assertEqual(self.queue.get(job["job_id"])["attempts"], 1)

    def test_bounded_manual_retry_and_terminal_transitions(self):
        job = self.queue.enqueue(max_attempts=2)
        for attempt in (1, 2):
            ident, token, _ = self.queue._claim()
            with self.assertRaises(JobConflict):
                self.queue.retry(ident)
            self.queue._finish(ident, token, error_code="SYNTHETIC_FAILURE")
            failed = self.queue.get(ident)
            self.assertEqual(failed["state"], "failed")
            self.assertEqual(failed["attempts"], attempt)
            self.assertIsNone(self.queue._claim())
            if attempt == 1:
                queued = self.queue.retry(ident)
                self.assertEqual(queued["state"], "queued")
                self.assertIsNone(queued["error_code"])
                self.assertIsNone(queued["elapsed_s"])
        with self.assertRaises(JobConflict):
            self.queue.retry(job["job_id"])
        with self.assertRaises(JobConflict):
            self.queue.cancel(job["job_id"])

    def test_concurrent_retry_does_not_duplicate_attempt(self):
        job = self.queue.enqueue()
        ident, token, _ = self.queue._claim()
        self.queue._finish(ident, token, error_code="SYNTHETIC_FAILURE")
        barrier = Barrier(2)
        def retry():
            barrier.wait(timeout=10)
            try:
                return self.queue.retry(ident)
            except JobConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: retry(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.queue.get(job["job_id"])["attempts"], 1)

    def test_running_lock_blocks_worker_and_prevents_false_recovery(self):
        job = self.queue.enqueue()
        self.queue._claim()
        with (self.root / ".local-service.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(ServiceError) as caught:
                work(self.queue)
            self.assertEqual(caught.exception.code, "LOCAL_SERVICE_RUNNING")
            self.assertEqual(self.queue.get(job["job_id"])["state"], "running")
        result = work(self.queue)
        self.assertEqual(result, {"recovered_interrupted": 1, "jobs": []})
        interrupted = self.queue.get(job["job_id"])
        self.assertEqual(interrupted["state"], "interrupted")
        self.assertEqual(interrupted["error_code"], "WORKER_INTERRUPTED")
        self.assertEqual(interrupted["attempts"], 1)

    def test_worker_holds_lock_while_queue_controls_remain_available(self):
        store, document = self.ready()
        first, second = self.queue.enqueue([document]), self.queue.enqueue([document])
        import rag_app.jobs as jobs
        real_execute = jobs._execute
        def execute(store, payload):
            with self.assertRaises(ServiceError) as caught:
                work(JobQueue(self.root))
            self.assertEqual(caught.exception.code, "LOCAL_SERVICE_RUNNING")
            with self.assertRaises(JobConflict):
                JobQueue(self.root).cancel(first["job_id"])
            self.assertEqual(JobQueue(self.root).cancel(second["job_id"])["state"], "cancelled")
            return real_execute(store, payload)
        with patch("rag_app.jobs._execute", side_effect=execute):
            result = work(self.queue, max_jobs=2)
        self.assertEqual([job["state"] for job in result["jobs"]], ["succeeded"])
        self.assertTrue(search(store, "ZX768")["citations"])

    def test_worker_is_bounded_and_records_current_index_result(self):
        store, document = self.ready()
        before = status(store)["index_id"]
        first, second = self.queue.enqueue([document]), self.queue.enqueue([document])
        result = work(self.queue)
        self.assertEqual(len(result["jobs"]), 1)
        job = result["jobs"][0]
        self.assertEqual(job["job_id"], first["job_id"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(job["attempts"], 1)
        self.assertEqual(job["result"]["index_id"], status(store)["index_id"])
        self.assertNotEqual(job["result"]["index_id"], before)
        self.assertEqual(job["result"]["vector_state"], "index_missing")
        self.assertGreaterEqual(job["elapsed_s"], 0)
        self.assertGreater(job["peak_rss_kib"], 0)
        self.assertEqual(self.queue.get(second["job_id"])["state"], "queued")
        with self.assertRaises(JobConflict):
            self.queue.retry(first["job_id"])

    def test_failed_index_transaction_retains_snapshot_then_manual_retry_succeeds(self):
        store, document = self.ready()
        before = search(store, "ZX768")
        index_id = status(store)["index_id"]
        with store.connection() as connection:
            connection.execute("CREATE TRIGGER reject_job BEFORE INSERT ON chunks BEGIN SELECT RAISE(FAIL, 'synthetic'); END")
        job = self.queue.enqueue([document])
        failed = work(self.queue)["jobs"][0]
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error_code"], "INDEX_BUILD_FAILED")
        self.assertEqual(status(store)["index_id"], index_id)
        self.assertEqual(search(store, "ZX768"), before)
        self.assertEqual(work(self.queue)["jobs"], [])
        with store.connection() as connection:
            connection.execute("DROP TRIGGER reject_job")
        self.queue.retry(job["job_id"])
        succeeded = work(self.queue)["jobs"][0]
        self.assertEqual((succeeded["state"], succeeded["attempts"]), ("succeeded", 2))

    def test_deleted_document_is_rechecked_when_worker_runs(self):
        store, deleted = self.ready("ZX451 synthetic retired procedure")
        kept = store.ingest(pdf_bytes(["ZX782 synthetic retained procedure"]), "kept.pdf")["document_id"]
        rebuild(store)
        explicit = self.queue.enqueue([deleted])
        all_documents = self.queue.enqueue()
        store.delete(deleted, lambda _: None)
        result = work(self.queue, max_jobs=2)
        self.assertEqual(result["jobs"][0]["job_id"], explicit["job_id"])
        self.assertEqual(result["jobs"][0]["error_code"], "DOCUMENT_DELETED")
        self.assertEqual(result["jobs"][1]["job_id"], all_documents["job_id"])
        self.assertEqual(result["jobs"][1]["state"], "succeeded")
        self.assertEqual(search(store, "ZX451")["citations"], [])
        self.assertTrue(search(store, "ZX782", [kept])["citations"])
        self.assertFalse((store.originals / (deleted + ".pdf")).exists())

    def test_new_scope_cannot_change_global_mode_but_an_explicit_full_rebuild_can(self):
        store, first = self.ready()
        second = store.ingest(pdf_bytes(["ZX883 separate retained procedure"]), "second.pdf")["document_id"]
        rebuild(store)
        self.queue.enqueue([first], lexical="tf_technical")
        before = status(store)
        self.assertEqual(work(self.queue)['jobs'][0]['error_code'], 'LEXICAL_MODE_REQUIRES_FULL_REBUILD')
        self.assertEqual(status(store), before)
        self.queue.enqueue(lexical="tf_technical")
        self.assertEqual(work(self.queue)['jobs'][0]['state'], 'succeeded')
        self.assertEqual(status(store)["lexical"], "tf_technical")
        self.assertTrue(search(store, "ZX883", [second])["citations"])

    def test_unspecified_offline_scope_uses_execution_time_mode(self):
        store, first = self.ready('The command accepts --x.')
        self.queue.enqueue([first])
        rebuild(store, lexical='tf_technical')
        self.assertEqual(work(self.queue)['jobs'][0]['state'], 'succeeded')
        self.assertEqual(status(store)['lexical'], 'tf_technical')
        self.assertTrue(search(store, '--x', [first])['citations'])

    def test_existing_explicit_offline_v1_scope_keeps_its_promised_mode(self):
        store, document = self.ready()
        job = self.queue.enqueue([document])
        old = {'version': 1, 'operation': 'rebuild', 'document_ids': [document], 'lexical': 'tf_technical'}
        with sqlite3.connect(self.queue.db) as conn:
            conn.execute('UPDATE jobs SET payload_json=? WHERE job_id=?', (json.dumps(old), job['job_id']))
        self.assertEqual(work(self.queue)['jobs'][0]['state'], 'succeeded')
        self.assertEqual(status(store)['lexical'], 'tf_technical')

    def test_failure_records_only_safe_code_and_worker_continues(self):
        self.ready()
        self.queue.enqueue()
        self.queue.enqueue()
        marker = "Authorization: Bearer synthetic-secret /private/synthetic-path"
        import rag_app.jobs as jobs
        real_execute = jobs._execute
        count = 0
        def execute(store, payload):
            nonlocal count
            count += 1
            if count == 1:
                raise OSError(marker)
            return real_execute(store, payload)
        with patch("rag_app.jobs._execute", side_effect=execute):
            result = work(self.queue, max_jobs=2)
        self.assertEqual([job["state"] for job in result["jobs"]], ["failed", "succeeded"])
        self.assertEqual(result["jobs"][0]["error_code"], "OSError")
        self.assertNotIn(marker, json.dumps(result))
        self.assertNotIn(marker.encode(), self.queue.db.read_bytes())

    def test_empty_scope_fails_without_automatic_retry(self):
        job = self.queue.enqueue()
        failed = work(self.queue)["jobs"][0]
        self.assertEqual(failed["error_code"], "NO_PARSED_DOCUMENTS")
        self.assertEqual(work(self.queue)["jobs"], [])
        self.assertEqual(self.queue.get(job["job_id"])["attempts"], 1)

    def test_corrupt_persisted_payload_fails_once_without_blocking_later_jobs(self):
        store, _ = self.ready()
        damaged = self.queue.enqueue(max_attempts=2)
        valid = self.queue.enqueue()
        marker = 'Authorization: Bearer synthetic-corrupted-payload'
        with sqlite3.connect(self.queue.db) as connection:
            connection.execute('UPDATE jobs SET payload_json=? WHERE job_id=?',
                               (marker, damaged['job_id']))
        listing = self.queue.list()
        self.assertIsNone(listing[0]['payload'])
        self.assertEqual(listing[0]['payload_error'], 'JOB_PAYLOAD_INVALID')
        result = work(self.queue, max_jobs=2)
        self.assertEqual([j['job_id'] for j in result['jobs']],
                         [damaged['job_id'], valid['job_id']])
        self.assertEqual([j['state'] for j in result['jobs']], ['failed', 'succeeded'])
        self.assertEqual(result['jobs'][0]['error_code'], 'JOB_PAYLOAD_INVALID')
        self.assertEqual(result['jobs'][0]['attempts'], 1)
        self.assertNotIn(marker, json.dumps(result))
        self.assertTrue(search(store, 'ZX768')['citations'])
        self.assertEqual(work(self.queue)['jobs'], [])
        self.queue.retry(damaged['job_id'])
        failed_again = work(self.queue)['jobs'][0]
        self.assertEqual((failed_again['state'], failed_again['attempts']), ('failed', 2))
        with self.assertRaises(JobConflict):
            self.queue.retry(damaged['job_id'])

    def test_invalid_json_shape_and_boolean_version_are_not_executed(self):
        store, _ = self.ready()
        before = status(store)['index_id']
        payloads = ['null', '[]', 'true', '{', '[' * 2000,
                    json.dumps({'version': True, 'operation': 'rebuild',
                                'document_ids': None, 'lexical': 'tf'})]
        payloads.extend(json.dumps({'version': 1, 'operation': 'rebuild',
                                   'document_ids': scope, 'lexical': 'tf'})
                        for scope in ([], ['invalid'], {'unexpected': 'scope'}))
        for payload in payloads:
            with self.subTest(payload=payload[:40]):
                job = self.queue.enqueue()
                with sqlite3.connect(self.queue.db) as connection:
                    connection.execute('UPDATE jobs SET payload_json=? WHERE job_id=?',
                                       (payload, job['job_id']))
                result = work(self.queue)['jobs'][0]
                self.assertEqual(result['state'], 'failed')
                self.assertEqual(result['error_code'], 'JOB_PAYLOAD_INVALID')
                self.assertEqual(status(store)['index_id'], before)

    def test_corrupt_queued_payload_can_still_be_cancelled(self):
        job = self.queue.enqueue()
        with sqlite3.connect(self.queue.db) as connection:
            connection.execute('UPDATE jobs SET payload_json=? WHERE job_id=?',
                               ('{', job['job_id']))
        self.assertEqual(self.queue.cancel(job['job_id'])['state'], 'cancelled')
        self.assertEqual(work(self.queue)['jobs'], [])

    def test_corrupt_result_is_reported_without_breaking_listing_or_later_work(self):
        self.ready()
        first = self.queue.enqueue()
        work(self.queue)
        for raw in ('synthetic-private-result', '[]', 'null', '[' * 2000):
            with self.subTest(raw=raw[:30]):
                with sqlite3.connect(self.queue.db) as connection:
                    connection.execute('UPDATE jobs SET result_json=? WHERE job_id=?', (raw, first['job_id']))
                result = self.queue.get(first['job_id'])
                self.assertEqual(result['state'], 'succeeded')
                self.assertIsNone(result['result'])
                self.assertEqual(result['result_error'], 'JOB_RESULT_INVALID')
                self.assertEqual(len(self.queue.list()), 1)
        second = self.queue.enqueue()
        self.assertEqual(work(self.queue)['jobs'][0]['job_id'], second['job_id'])

    def test_rejects_symlinked_root_database_and_lock(self):
        outside = self.root / "outside"
        outside.mkdir()
        linked_root = self.root / "linked"
        linked_root.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            JobQueue(linked_root).initialize()
        target = outside / "target.sqlite3"
        target.write_bytes(b"synthetic sentinel")
        other = self.root / "other"
        other.mkdir()
        (other / "jobs.sqlite3").symlink_to(target)
        with self.assertRaises(sqlite3.DatabaseError):
            JobQueue(other).initialize()
        (self.root / ".local-service.lock").symlink_to(target)
        with self.assertRaises(OSError):
            work(self.queue)
        self.assertEqual(target.read_bytes(), b"synthetic sentinel")

    def test_cli_emits_json_and_exit_status_for_success_failure_and_conflict(self):
        def invoke(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["--root", str(self.root), *args])
            return code, json.loads(output.getvalue())
        code, job = invoke("enqueue", "--max-attempts", "1")
        self.assertEqual(code, 0)
        self.assertEqual(invoke("list")[1], [job])
        code, result = invoke("work")
        self.assertEqual(code, 1)
        self.assertEqual(result["jobs"][0]["error_code"], "NO_PARSED_DOCUMENTS")
        code, failure = invoke("retry", job["job_id"])
        self.assertEqual(code, 1)
        self.assertEqual(failure["error_code"], "JobConflict")
        self.assertEqual(invoke("work")[0], 0)

    def test_process_crash_before_commit_rolls_back_and_after_commit_is_uncertain(self):
        for mode in ("before_commit", "after_commit"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="rag-job-crash-") as directory:
                root = Path(directory)
                store = Store(root)
                store.initialize()
                document = store.ingest(pdf_bytes(["ZX768 synthetic crash recovery"]), "synthetic.pdf")["document_id"]
                rebuild(store)
                before = status(store)["index_id"]
                queue = JobQueue(root)
                queue.initialize()
                job = queue.enqueue([document])
                probe = Path(__file__).with_name("jobs_crash_probe.py")
                child = subprocess.run([sys.executable, str(probe), mode, str(root)],
                                       capture_output=True, text=True, timeout=20)
                self.assertEqual(child.returncode, 71 if mode == "before_commit" else 72, child.stdout + child.stderr)
                self.assertEqual(queue.get(job["job_id"])["state"], "running")
                after = status(store)["index_id"]
                if mode == "before_commit":
                    self.assertEqual(after, before)
                    with store.connection() as connection:
                        connection.execute("DROP TRIGGER crash_job_before_commit")
                else:
                    self.assertNotEqual(after, before)
                self.assertTrue(search(store, "ZX768")["citations"])
                recovered = work(queue)
                self.assertEqual(recovered, {"recovered_interrupted": 1, "jobs": []})
                interrupted = queue.get(job["job_id"])
                self.assertEqual(interrupted["state"], "interrupted")
                self.assertIsNone(interrupted["result"])
                self.assertEqual(status(store)["index_id"], after)
                queue.retry(job["job_id"])
                done = work(queue)["jobs"][0]
                self.assertEqual((done["state"], done["attempts"]), ("succeeded", 2))
                self.assertEqual(done["result"]["index_id"], status(store)["index_id"])
                with store.connection() as connection:
                    self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
