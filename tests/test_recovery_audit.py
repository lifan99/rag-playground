"""Synthetic offline acceptance tests for the snapshot auditor.

Fixture creation deliberately uses application writers before making standalone
SQLite backup images. Only those disposable images are passed to the auditor.
The actual command also runs in child processes with their own offline guards.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from evaluation import recovery_audit
from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.job_worker import ServiceJobWorker
from rag_app.jobs import JobQueue, work
from rag_app.retrieval.index import rebuild
from rag_app.tracing import QueryTrace, TraceArchive
from tests.fixtures import pdf_bytes


PRIVATE = "PRIVATE_AUDIT_SENTINEL_DoNotExpose_947381"


class RecoveryAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rag-audit-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "fixture-live")
        self.store.initialize()
        self.queue = JobQueue(self.store.root)
        self.queue.initialize()
        self.archive = TraceArchive(self.root / "fixture-external-traces",
                                    blocked_documents=self.store.has_deleted_documents)
        self.document = self.ingest("ZX782")
        self.job = self.queue.enqueue([self.document])
        self.succeeded = work(self.queue)["jobs"][0]
        self.trace = self.save_trace(self.document)
        self.sequence = 0

    def ingest(self, marker):
        return self.store.ingest(pdf_bytes([marker + " " + PRIVATE]),
                                 PRIVATE + ".pdf")["document_id"]

    def save_trace(self, document):
        trace = QueryTrace("/search")
        trace.bind(PRIVATE, [document])
        self.archive.save(trace.finish(200))
        return trace

    def backup(self, source, destination):
        self.assertTrue(source.resolve().is_relative_to(self.root.resolve()))
        self.assertTrue(destination.resolve().is_relative_to(self.root.resolve()))
        with closing(sqlite3.connect(source)) as src:
            with closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse(destination.with_name(destination.name + suffix).exists())

    def snapshot(self):
        self.sequence += 1
        documents = self.root / ("snapshot-" + str(self.sequence))
        traces = self.root / ("trace-snapshot-" + str(self.sequence))
        documents.mkdir()
        traces.mkdir()
        self.backup(self.store.db, documents / "knowledge.sqlite3")
        self.backup(self.queue.db, documents / "jobs.sqlite3")
        self.backup(self.archive.path, traces / "query-traces.sqlite3")
        shutil.copytree(self.store.originals, documents / "originals")
        return documents, traces

    def mutate(self, database, sql, values=()):
        # Fixture-only changes, completed before the audit's source guard starts.
        with closing(sqlite3.connect(database)) as connection:
            with connection:
                connection.execute(sql, values)

    def inspect(self, roots, **options):
        return recovery_audit.audit(roots[0], trace_root=roots[1], **options)

    def codes(self, report):
        return {item["code"] for item in report["findings"]}

    def assert_private(self, report):
        encoded = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(PRIVATE, encoded)
        self.assertNotIn(str(self.root), encoded)
        self.assertNotIn("claim_token", encoded)

    def manifest(self, *roots):
        result = {}
        for index, root in enumerate(roots):
            for directory, subdirs, files in os.walk(root, followlinks=False):
                for name in sorted(subdirs + files):
                    path = Path(directory) / name
                    info = path.lstat()
                    value = [stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode)]
                    if stat.S_ISREG(info.st_mode):
                        value.append(hashlib.sha256(path.read_bytes()).hexdigest())
                    elif stat.S_ISLNK(info.st_mode):
                        value.append(os.readlink(path))
                    result[(index, str(path.relative_to(root)))] = value
        return result

    @staticmethod
    def fd_path(descriptor):
        try:
            return Path(os.readlink("/proc/self/fd/" + str(descriptor)))
        except OSError:
            return None

    @contextmanager
    def source_guard(self, *roots):
        """Deny attempted source writes, not merely compare final DB contents.

        The hook is disabled on exit because Python audit hooks cannot be
        removed. Descriptor-relative opens also need a wrapper: the Python
        'open' audit event does not include os.open's dir_fd argument.
        """
        roots = tuple(Path(os.path.abspath(root)) for root in roots)
        protected_roots = tuple(set(roots + tuple(root.resolve() for root in roots)))
        active = [True]
        evidence = {"violations": [], "source_opens": [], "sqlite_targets": []}
        real_open, real_connect = os.open, sqlite3.connect
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

        def target(value, dir_fd=None):
            if value is None:
                return None
            if isinstance(value, int):
                return self.fd_path(value)
            value = os.fsdecode(value)
            if value.startswith("file:"):
                value = unquote(urlsplit(value).path)
            path = Path(value)
            if not path.is_absolute() and dir_fd is not None and dir_fd != -1:
                parent = self.fd_path(dir_fd)
                if parent is not None:
                    path = parent / path
            return Path(os.path.abspath(path))

        def protected(value, dir_fd=None):
            path = target(value, dir_fd)
            if path is None:
                return None
            # Check lexical and resolved names: /proc/self/fd/N/basename may
            # refer to a source even though its lexical prefix is elsewhere.
            candidates = [path]
            try:
                candidates.append(path.resolve(strict=False))
            except (OSError, RuntimeError):
                pass
            return next((candidate for candidate in candidates
                         if any(candidate.is_relative_to(root) for root in protected_roots)), None)

        def violation(event):
            evidence["violations"].append(event)
            raise AssertionError("Auditor attempted to mutate or SQLite-open source")

        def hook(event, args):
            if not active[0]:
                return
            if event == "open":
                path = protected(args[0])
                if path is not None:
                    # fdopen wraps an already checked descriptor and does not
                    # reopen its path; O_NOFOLLOW applies to the actual open.
                    if not isinstance(args[0], int):
                        evidence["source_opens"].append((path, args[2]))
                    if args[2] & write_flags:
                        violation(event)
            elif event == "sqlite3.connect" and protected(args[0]) is not None:
                violation(event)
            elif event in ("os.remove", "os.rmdir"):
                if protected(args[0], args[1]) is not None:
                    violation(event)
            elif event in ("os.mkdir", "os.chmod"):
                if protected(args[0], args[2]) is not None:
                    violation(event)
            elif event in ("os.chown", "os.utime"):
                if protected(args[0], args[3]) is not None:
                    violation(event)
            elif event == "os.truncate":
                if protected(args[0]) is not None:
                    violation(event)
            elif event in ("os.rename", "os.link"):
                if protected(args[0], args[2]) is not None or protected(args[1], args[3]) is not None:
                    violation(event)
            elif event == "os.symlink" and protected(args[1], args[2]) is not None:
                violation(event)

        def opened(path, flags, mode=0o777, *, dir_fd=None):
            source = protected(path, dir_fd)
            if source is not None:
                evidence["source_opens"].append((source, flags))
                if flags & write_flags:
                    violation("os.open")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def connected(database, *args, **kwargs):
            path = target(database)
            evidence["sqlite_targets"].append(path)
            if protected(database) is not None:
                violation("sqlite3.connect")
            return real_connect(database, *args, **kwargs)

        sys.addaudithook(hook)
        try:
            with patch("os.open", side_effect=opened), patch("sqlite3.connect", side_effect=connected):
                yield evidence
        finally:
            active[0] = False

    def cli(self, roots, *, trace_not_supplied=False, extra=(), timeout=15):
        """Run the actual -m CLI, with independent guards in the new process."""
        self.sequence += 1
        harness = self.root / ("cli-guard-" + str(self.sequence))
        harness.mkdir()
        scratch = harness / "scratch"
        scratch.mkdir()
        receipt = harness / "guard-receipt.json"
        (harness / "sitecustomize.py").write_text(
            """import atexit, json, os, socket, sys, tempfile
from pathlib import Path
from tests.sqlite_isolation import install_sqlite_guard
tempfile.tempdir = os.environ['RAG_AUDIT_CHILD_TMP']
os.environ['TMPDIR'] = tempfile.tempdir
install_sqlite_guard(Path(os.environ['RAG_AUDIT_CHILD_ROOT']))
attempts = []
def guard(event, args):
    if event == 'socket.getaddrinfo' or (event in ('socket.connect', 'socket.bind', 'socket.sendto') and args[0].family in (socket.AF_INET, socket.AF_INET6)):
        attempts.append(event)
        raise RuntimeError('Network disabled in child audit test')
sys.addaudithook(guard)
def finish():
    Path(os.environ['RAG_AUDIT_CHILD_RECEIPT']).write_text(json.dumps({'guards_installed': True, 'network_attempts': len(attempts)}))
atexit.register(finish)
""", encoding="utf-8")
        project = Path(__file__).resolve().parents[1]
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
                           PYTHONPATH=os.pathsep.join((str(harness), str(project))),
                           RAG_AUDIT_CHILD_ROOT=str(self.root), RAG_AUDIT_CHILD_TMP=str(scratch),
                           RAG_AUDIT_CHILD_RECEIPT=str(receipt), TMPDIR=str(scratch))
        arguments = [sys.executable, "-m", "evaluation.recovery_audit", "--snapshot-root", str(roots[0])]
        arguments += ["--trace-not-supplied"] if trace_not_supplied else ["--trace-snapshot-root", str(roots[1])]
        result = subprocess.run(arguments + list(extra), cwd=project, env=environment,
                                capture_output=True, text=True, timeout=timeout)
        self.assertTrue(receipt.exists(), "Child offline guards did not finish: " + result.stderr)
        self.assertEqual(json.loads(receipt.read_text()), {"guards_installed": True, "network_attempts": 0})
        return result

    def test_coherent_audit_uses_private_sqlite_and_never_mutates_sources(self):
        roots = self.snapshot()
        before = self.manifest(*roots)
        with self.source_guard(*roots) as evidence:
            report = self.inspect(roots)
        self.assertEqual(report["schema_version"], "rag-recovery-audit/1")
        self.assertEqual(report["inspection_status"], "complete")
        self.assertEqual(recovery_audit.exit_code(report), 0)
        self.assertEqual(evidence["violations"], [])
        self.assertGreaterEqual(len(evidence["sqlite_targets"]), 3)
        self.assertTrue(evidence["source_opens"])
        for _, flags in evidence["source_opens"]:
            self.assertEqual(flags & os.O_ACCMODE, os.O_RDONLY)
            self.assertTrue(flags & os.O_NOFOLLOW)
        self.assertEqual(self.manifest(*roots), before)
        self.assertIn("JOB_INDEX_ID_MATCH", self.codes(report))
        self.assertEqual(report["limitations"]["latest_deletion_facts"], "unverified")
        self.assertEqual(report["limitations"]["restore_safety"], "not_assessed")
        self.assert_private(report)

    def test_real_cli_exit_codes_and_independent_offline_guards(self):
        for mode, expected in (("clean", 0), ("warning", 1), ("partial", 2)):
            with self.subTest(mode=mode):
                roots = self.snapshot()
                if mode == "warning":
                    (roots[0] / "originals" / (str(uuid4()) + ".pdf")).write_bytes(PRIVATE.encode())
                before = self.manifest(*roots)
                completed = self.cli(roots, trace_not_supplied=mode == "partial")
                self.assertEqual(completed.returncode, expected, completed.stderr + completed.stdout)
                report = json.loads(completed.stdout)
                self.assertEqual(recovery_audit.exit_code(report), expected)
                self.assertEqual(self.manifest(*roots), before)
                self.assert_private(report)

    def test_missing_size_and_hash_mismatched_originals_are_distinguished(self):
        for failure, code in (("missing", "ORIGINAL_MISSING"), ("size", "ORIGINAL_SIZE_MISMATCH"),
                              ("hash", "ORIGINAL_HASH_MISMATCH")):
            with self.subTest(failure=failure):
                roots = self.snapshot()
                original = roots[0] / "originals" / (self.document + ".pdf")
                if failure == "missing":
                    original.unlink()
                else:
                    body = original.read_bytes()
                    original.write_bytes(body + b"x" if failure == "size" else bytes([body[0] ^ 1]) + body[1:])
                report = self.inspect(roots)
                self.assertIn(code, self.codes(report))
                self.assertEqual(recovery_audit.exit_code(report), 1)
                self.assert_private(report)

    def test_missing_components_and_unspecified_trace_input_never_fallback(self):
        for component in ("knowledge.sqlite3", "jobs.sqlite3", "query-traces.sqlite3"):
            with self.subTest(component=component):
                roots = self.snapshot()
                directory = roots[1] if component == "query-traces.sqlite3" else roots[0]
                (directory / component).unlink()
                before = self.manifest(*roots)
                report = self.inspect(roots)
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assertIn("COMPONENT_ABSENT", self.codes(report))
                self.assertEqual(self.manifest(*roots), before)
        roots = self.snapshot()
        report = recovery_audit.audit(roots[0])
        self.assertEqual(recovery_audit.exit_code(report), 2)
        report = recovery_audit.audit(roots[0], trace_root=roots[1], trace_not_supplied=True)
        self.assertEqual(recovery_audit.exit_code(report), 2)

    def test_complete_tombstone_reports_original_and_raw_hidden_trace_residuals(self):
        deleted = self.ingest("ZX451")
        rebuild(self.store)
        content = (self.store.originals / (deleted + ".pdf")).read_bytes()
        hidden = self.save_trace(deleted)
        expired = self.save_trace(deleted)
        record = dict(expired.record, created_at="2000-01-01T00:00:00+00:00")
        self.mutate(self.archive.path, "UPDATE query_traces SET created_at=?,record=? WHERE trace_id=?",
                    (record["created_at"], json.dumps(record), expired.ident))
        self.store.delete(deleted, lambda _: None)  # Synthetic incomplete archive pairing.
        self.assertIsNone(self.archive.read(hidden.ident))
        self.assertIsNone(self.archive.read(expired.ident))
        roots = self.snapshot()
        (roots[0] / "originals" / (deleted + ".pdf")).write_bytes(content)
        before = self.manifest(*roots)
        with self.source_guard(*roots) as evidence:
            report = self.inspect(roots)
        self.assertIn("COMPLETE_DELETION_ORIGINAL_RESIDUAL", self.codes(report))
        residuals = [item for item in report["findings"] if item["code"] == "COMPLETE_DELETION_TRACE_RESIDUAL"]
        self.assertGreaterEqual(sum(item.get("count", 1) for item in residuals), 2)
        self.assertEqual(recovery_audit.exit_code(report), 1)
        self.assertEqual(evidence["violations"], [])
        self.assertEqual(self.manifest(*roots), before)
        self.assert_private(report)

    def test_pending_deletion_is_unfinished_cleanup_without_automatic_retry(self):
        deleted = self.ingest("ZX451")
        self.save_trace(deleted)
        def unavailable(_):
            raise OSError("Synthetic archive failure " + PRIVATE)
        with self.assertLogs("rag_app.documents.records", level="ERROR"):
            with self.assertRaises(ServiceError):
                self.store.delete(deleted, unavailable)
        roots = self.snapshot()
        before = self.manifest(*roots)
        report = self.inspect(roots)
        self.assertIn("DELETION_PENDING", self.codes(report))
        self.assertIn("PENDING_DELETION_TRACE_RESIDUAL", self.codes(report))
        self.assertNotIn("COMPLETE_DELETION_ORIGINAL_RESIDUAL", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 1)
        self.assertEqual(self.manifest(*roots), before)
        self.assertEqual(self.store.deletion_status(deleted)["state"], "pending")

    def test_later_index_makes_old_success_informational_not_corruption(self):
        rebuild(self.store)
        report = self.inspect(self.snapshot())
        historical = [item for item in report["findings"] if item["code"] == "JOB_INDEX_HISTORICAL"]
        self.assertTrue(historical)
        self.assertTrue(all(item["severity"] == "info" for item in historical))
        self.assertNotIn("JOB_INDEX_ID_MATCH", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 0)

    def test_running_and_cancelled_jobs_are_observed_without_transitions(self):
        cancelled = self.queue.enqueue([self.document])
        self.queue.cancel(cancelled["job_id"])
        running = self.queue.enqueue([self.document])
        with ServiceJobWorker(self.store):
            self.assertEqual(self.queue._claim()[0], running["job_id"])
        roots = self.snapshot()
        before = self.manifest(*roots)
        report = self.inspect(roots)
        self.assertIn("JOB_RUNNING_SNAPSHOT", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 1)
        self.assertEqual(self.manifest(*roots), before)
        self.assertEqual(self.queue.get(running["job_id"])["state"], "running")
        self.assertEqual(self.queue.get(cancelled["job_id"])["state"], "cancelled")

    def test_queued_deleted_and_missing_targets_remain_queued(self):
        deleted = self.ingest("ZX451")
        first = self.queue.enqueue([deleted])
        second = self.queue.enqueue([str(uuid4())])
        self.store.delete(deleted, lambda _: None)
        roots = self.snapshot()
        before = self.manifest(*roots)
        report = self.inspect(roots)
        self.assertTrue({"JOB_TARGET_DELETED", "JOB_TARGET_MISSING"} <= self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 1)
        self.assertEqual(self.manifest(*roots), before)
        self.assertEqual([self.queue.get(item["job_id"])["state"] for item in (first, second)],
                         ["queued", "queued"])

    def test_empty_wal_shm_journal_and_superjournal_sidecars_are_incomplete(self):
        for component in ("knowledge.sqlite3", "jobs.sqlite3", "query-traces.sqlite3"):
            for suffix in ("-wal", "-shm", "-journal", "-mj123456789"):
                with self.subTest(component=component, suffix=suffix):
                    roots = self.snapshot()
                    parent = roots[1] if component == "query-traces.sqlite3" else roots[0]
                    (parent / (component + suffix)).write_bytes(b"")
                    before = self.manifest(*roots)
                    report = self.inspect(roots)
                    self.assertEqual(recovery_audit.exit_code(report), 2)
                    self.assertIn(report["inspection_status"], ("partial", "refused"))
                    self.assertEqual(self.manifest(*roots), before)

    def test_wal_only_commit_is_not_silently_audited_as_main_file_state(self):
        roots = self.snapshot()
        with closing(sqlite3.connect(roots[0] / "knowledge.sqlite3")) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE documents SET byte_size=byte_size+987 WHERE document_id=?", (self.document,))
            writer.commit()
            self.assertTrue((roots[0] / "knowledge.sqlite3-wal").exists())
            before = self.manifest(*roots)
            report = self.inspect(roots)
            self.assertEqual(recovery_audit.exit_code(report), 2)
            self.assertNotIn("ORIGINAL_SIZE_MISMATCH", self.codes(report))
            self.assertNotIn("JOB_INDEX_ID_MATCH", self.codes(report))
            self.assertEqual(self.manifest(*roots), before)

    def test_symlinked_roots_databases_and_originals_are_not_followed(self):
        for kind in ("root", "database", "original"):
            with self.subTest(kind=kind):
                roots = self.snapshot()
                if kind == "root":
                    linked = self.root / ("linked-root-" + str(self.sequence))
                    linked.symlink_to(roots[0], target_is_directory=True)
                    selected = (linked, roots[1])
                else:
                    selected = roots
                    if kind == "database":
                        item = roots[0] / "knowledge.sqlite3"
                        outside = self.store.db
                    else:
                        item = roots[0] / "originals" / (self.document + ".pdf")
                        outside = self.store.originals / (self.document + ".pdf")
                    item.unlink()
                    item.symlink_to(outside)
                before = self.manifest(*roots)
                report = self.inspect(selected)
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assertEqual(self.manifest(*roots), before)

    def test_hardlinked_database_and_fifo_original_are_rejected_without_hanging(self):
        roots = self.snapshot()
        database = roots[0] / "knowledge.sqlite3"
        alias = self.root / "aliased-snapshot.sqlite3"
        os.link(database, alias)
        self.assertEqual(recovery_audit.exit_code(self.inspect(roots)), 2)
        roots = self.snapshot()
        original = roots[0] / "originals" / (self.document + ".pdf")
        original.unlink()
        os.mkfifo(original, 0o600)
        before = self.manifest(*roots)
        completed = self.cli(roots, timeout=10)
        self.assertEqual(completed.returncode, 2, completed.stderr + completed.stdout)
        self.assertEqual(self.manifest(*roots), before)

    def test_corruption_and_unsupported_schema_never_become_empty_success(self):
        for kind in ("corrupt", "view", "duplicate_documents", "duplicate_deletions"):
            with self.subTest(kind=kind):
                roots = self.snapshot()
                database = roots[0] / "knowledge.sqlite3"
                if kind == "corrupt":
                    database.write_bytes((PRIVATE + " not a SQLite image").encode())
                elif kind == "view":
                    self.mutate(database, "ALTER TABLE documents RENAME TO hidden_documents")
                    self.mutate(database, "CREATE VIEW documents AS SELECT * FROM hidden_documents")
                elif kind == "duplicate_documents":
                    # CTAS deliberately removes the primary-key constraint;
                    # two rows now claim the same authoritative document ID.
                    self.mutate(database, "CREATE TABLE duplicate_documents AS SELECT * FROM documents")
                    self.mutate(database, "INSERT INTO duplicate_documents SELECT * FROM documents")
                    self.mutate(database, "DROP TABLE documents")
                    self.mutate(database, "ALTER TABLE duplicate_documents RENAME TO documents")
                else:
                    self.mutate(database, "CREATE TABLE duplicate_deletions AS SELECT * FROM document_deletions")
                    for state in ("pending", "complete"):
                        self.mutate(database, "INSERT INTO duplicate_deletions VALUES(?,?,?,?)",
                                    (self.document, state, "2026-01-01", "2026-01-01"))
                    self.mutate(database, "DROP TABLE document_deletions")
                    self.mutate(database, "ALTER TABLE duplicate_deletions RENAME TO document_deletions")
                report = self.inspect(roots)
                self.assertEqual(recovery_audit.exit_code(report), 2)
                if kind == "view":
                    self.assertIn("SCHEMA_UNSUPPORTED", self.codes(report))
                self.assertNotIn("JOB_INDEX_ID_MATCH", self.codes(report))
                self.assertNotIn("JOB_RECORD_INVALID", self.codes(report))
                self.assert_private(report)

    def test_foreign_key_violations_are_reported_without_schema_repair(self):
        roots = self.snapshot()
        self.mutate(roots[0] / "knowledge.sqlite3", "DELETE FROM documents WHERE document_id=?", (self.document,))
        before = self.manifest(*roots)
        report = self.inspect(roots)
        self.assertIn("SQLITE_FOREIGN_KEY_FAILED", self.codes(report))
        self.assertNotEqual(recovery_audit.exit_code(report), 0)
        self.assertEqual(self.manifest(*roots), before)
        self.assert_private(report)

    def test_missing_foreign_key_declaration_is_not_a_clean_foreign_key_check(self):
        roots = self.snapshot()
        database = roots[0] / "knowledge.sqlite3"
        with closing(sqlite3.connect(database)) as connection:
            original_pages = connection.execute("SELECT * FROM pages ORDER BY document_id,page_number").fetchall()
            with connection:
                connection.execute("""CREATE TABLE pages_without_fk (
                    document_id TEXT NOT NULL, page_number INTEGER NOT NULL,
                    text TEXT NOT NULL, PRIMARY KEY(document_id,page_number))""")
                connection.execute("INSERT INTO pages_without_fk SELECT * FROM pages")
                connection.execute("DROP TABLE pages")
                connection.execute("ALTER TABLE pages_without_fk RENAME TO pages")
            self.assertEqual(connection.execute("SELECT * FROM pages ORDER BY document_id,page_number").fetchall(),
                             original_pages)
            self.assertEqual(connection.execute("PRAGMA foreign_key_list(pages)").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        before = self.manifest(*roots)
        report = self.inspect(roots)
        self.assertIn("SCHEMA_UNSUPPORTED", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 2)
        self.assertNotIn("JOB_INDEX_ID_MATCH", self.codes(report))
        self.assertEqual(self.manifest(*roots), before)

    def test_tombstones_with_authoritative_content_report_direct_residuals(self):
        for state in ("pending", "complete"):
            with self.subTest(state=state):
                roots = self.snapshot()
                self.mutate(roots[0] / "knowledge.sqlite3", "INSERT INTO document_deletions VALUES(?,?,?,?)",
                            (self.document, state, "2026-01-01", "2026-01-01"))
                before = self.manifest(*roots)
                report = self.inspect(roots)
                content = [item for item in report["findings"] if item["code"] == "TOMBSTONE_CONTENT_RESIDUAL"]
                self.assertTrue(content)
                self.assertTrue(all(item["severity"] == "error" for item in content))
                self.assertGreaterEqual(sum(item.get("count", 1) for item in content), 3)
                self.assertEqual("COMPLETE_DELETION_DOCUMENT_RESIDUAL" in self.codes(report), state == "complete")
                self.assertEqual(recovery_audit.exit_code(report), 1)
                self.assertEqual(self.manifest(*roots), before)

    def test_invalid_duplicate_job_json_and_result_are_not_interpreted(self):
        valid = json.dumps(self.succeeded["payload"])
        mutations = (("payload_json", "{" + PRIVATE),
                     ("payload_json", valid[:-1] + ',"document_ids":null}'),
                     ("result_json", '["' + PRIVATE + '"]'))
        for column, encoded in mutations:
            with self.subTest(column=column, encoded=encoded[:20]):
                roots = self.snapshot()
                self.mutate(roots[0] / "jobs.sqlite3", "UPDATE jobs SET " + column + "=? WHERE job_id=?",
                            (encoded, self.job["job_id"]))
                report = self.inspect(roots)
                self.assertIn("JOB_RECORD_INVALID", self.codes(report))
                self.assertNotEqual(recovery_audit.exit_code(report), 0)
                self.assert_private(report)

    def test_duplicate_trace_reference_keys_make_reference_coverage_incomplete(self):
        deleted = self.ingest("ZX451")
        trace = self.save_trace(deleted)
        self.store.delete(deleted, lambda _: None)
        roots = self.snapshot()
        encoded = json.dumps(trace.record)[:-1] + ',"document_ids":[]}'
        self.mutate(roots[1] / "query-traces.sqlite3", "UPDATE query_traces SET record=? WHERE trace_id=?",
                    (encoded, trace.ident))
        report = self.inspect(roots)
        self.assertIn("TRACE_RECORD_INVALID", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 2)
        self.assert_private(report)

    def test_malformed_authoritative_document_rows_fail_independently_of_jobs(self):
        # Keep a valid queued reference so dropping an invalid knowledge row
        # cannot masquerade as a legitimate observation of a missing target.
        self.queue.enqueue([self.document])
        roots = self.snapshot()
        malicious = "../../" + PRIVATE
        database = roots[0] / "knowledge.sqlite3"
        for table in ("documents", "pages", "chunks", "document_evidence"):
            self.mutate(database, "UPDATE " + table + " SET document_id=? WHERE document_id=?",
                        (malicious, self.document))
        real_open = os.open
        unsafe_opens = []
        def checked_open(path, *args, **kwargs):
            if not isinstance(path, int) and ".." in Path(os.fsdecode(path)).parts:
                unsafe_opens.append(os.fsdecode(path))
                raise AssertionError("Unvalidated identifier became a filesystem path")
            return real_open(path, *args, **kwargs)
        with patch("os.open", side_effect=checked_open):
            report = self.inspect(roots)
        self.assertEqual(unsafe_opens, [])
        self.assertIn("DOCUMENT_ID_INVALID", self.codes(report))
        self.assertNotIn("JOB_RECORD_INVALID", self.codes(report))
        self.assertNotIn("ORIGINAL_UNREFERENCED", self.codes(report))
        self.assertNotIn("JOB_TARGET_MISSING", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 2)
        self.assert_private(report)
        for column, value in (("status", PRIVATE), ("index_status", PRIVATE), ("byte_size", -1)):
            with self.subTest(column=column):
                roots = self.snapshot()
                self.mutate(roots[0] / "knowledge.sqlite3", "UPDATE documents SET " + column + "=? WHERE document_id=?",
                            (value, self.document))
                report = self.inspect(roots)
                self.assertIn("DOCUMENT_RECORD_INVALID", self.codes(report))
                self.assertNotIn("JOB_RECORD_INVALID", self.codes(report))
                self.assertNotIn("ORIGINAL_UNREFERENCED", self.codes(report))
                self.assertNotIn("JOB_TARGET_MISSING", self.codes(report))
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assert_private(report)

    def test_source_changes_suppress_semantic_observations(self):
        for change in ("sidecar", "mtime"):
            with self.subTest(change=change):
                roots = self.snapshot()
                database = roots[0] / "knowledge.sqlite3"
                real_read = os.read
                changed = []
                def changing_read(descriptor, amount):
                    data = real_read(descriptor, amount)
                    if data and not changed and self.fd_path(descriptor) == database:
                        changed.append(True)
                        if change == "sidecar":
                            (roots[0] / "knowledge.sqlite3-wal").write_bytes(b"")
                        else:
                            info = database.stat()
                            os.utime(database, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
                    return data
                with patch("os.read", side_effect=changing_read):
                    report = self.inspect(roots)
                self.assertTrue(changed, "Source-copy seam did not exercise the concurrent-change fixture")
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assertEqual(self.codes(report), {"SOURCE_CHANGED_DURING_AUDIT"})

    def test_scratch_parent_inside_source_is_refused_before_any_creation(self):
        roots = self.snapshot()
        before = self.manifest(*roots)
        with self.source_guard(*roots) as evidence:
            with patch("tempfile.tempdir", str(roots[0])), patch.dict(os.environ, {"TMPDIR": str(roots[0])}):
                report = self.inspect(roots)
        self.assertEqual(recovery_audit.exit_code(report), 2)
        self.assertEqual(evidence["violations"], [])
        self.assertEqual(self.manifest(*roots), before)

    def test_scratch_parent_replacement_cannot_redirect_creation_or_cleanup(self):
        roots = self.snapshot()
        before = self.manifest(*roots)
        parent = self.root / "scratch-parent"
        parked = self.root / "pinned-original-scratch-parent"
        parent.mkdir()
        real_mkdtemp = tempfile.mkdtemp
        replaced = []
        def replace_parent(*args, **kwargs):
            if not replaced:
                parent.rename(parked)
                parent.symlink_to(roots[0], target_is_directory=True)
                replaced.append(True)
            return real_mkdtemp(*args, **kwargs)
        with self.source_guard(*roots) as evidence:
            with patch("tempfile.tempdir", str(parent)), patch.dict(os.environ, {"TMPDIR": str(parent)}):
                with patch("tempfile.mkdtemp", side_effect=replace_parent):
                    report = self.inspect(roots)
        self.assertTrue(replaced)
        self.assertEqual(recovery_audit.exit_code(report), 0)
        self.assertEqual(evidence["violations"], [])
        self.assertEqual(self.manifest(*roots), before)
        self.assertEqual(list(parked.iterdir()), [])
        parent.unlink()  # Remove only this synthetic alias, never its target.

    def test_each_resource_budget_produces_incomplete_coverage(self):
        self.ingest("ZX983")
        self.queue.enqueue([self.document])
        for bound in ("db_bytes", "rows", "entries", "original_bytes", "json_bytes",
                      "json_depth", "json_nodes", "sql_steps"):
            with self.subTest(bound=bound):
                roots = self.snapshot()
                before = self.manifest(*roots)
                report = self.inspect(roots, limits={bound: 1})
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assertIn(report["inspection_status"], ("partial", "refused"))
                self.assertEqual(self.manifest(*roots), before)
                self.assert_private(report)

    def test_observations_are_deterministic_and_private_despite_entry_order(self):
        self.ingest("ZX983")
        first = self.snapshot()
        second = self.snapshot()
        undecodable = os.fsdecode(PRIVATE.encode() + b"\xff.unexpected")
        malformed_part = self.document + "part"
        for roots in (first, second):
            (roots[0] / "originals" / (PRIVATE + ".unexpected")).write_bytes(PRIVATE.encode())
            (roots[0] / "originals" / undecodable).write_bytes(PRIVATE.encode())
            (roots[0] / "originals" / malformed_part).write_bytes(PRIVATE.encode())
            self.mutate(roots[0] / "jobs.sqlite3", "UPDATE jobs SET job_id=?,payload_json=? WHERE job_id=?",
                        (PRIVATE, "{" + PRIVATE, self.job["job_id"]))
        originals = second[0] / "originals"
        bodies = [(path.name, path.read_bytes()) for path in originals.iterdir()]
        for name, _ in bodies:
            (originals / name).unlink()
        for name, body in sorted(bodies, reverse=True):
            (originals / name).write_bytes(body)
        a, b = self.inspect(first), self.inspect(second)
        self.assertEqual(a["findings"], b["findings"])
        self.assertEqual(a["inspection_status"], b["inspection_status"])
        self.assertEqual(a["limitations"], b["limitations"])
        unsupported = {item.get("reference") for item in a["findings"] if item["code"] == "ORIGINAL_ENTRY_UNSUPPORTED"}
        for name in (undecodable, malformed_part):
            self.assertIn("sha256:" + hashlib.sha256(os.fsencode(name)).hexdigest(), unsupported)
        self.assertNotIn("ORIGINAL_PART_RESIDUAL", self.codes(a))
        self.assert_private(a)
        self.assert_private(b)
        completed = self.cli(first)
        self.assertEqual(completed.returncode, 2, completed.stderr + completed.stdout)
        self.assert_private(json.loads(completed.stdout))


if __name__ == "__main__":
    unittest.main()
