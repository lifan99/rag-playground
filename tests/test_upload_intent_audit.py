"""Frozen-contract upload-intent audit fixtures; no dispatcher/core dependency.

All application writers below prepare disposable synthetic fixtures BEFORE the
auditor receives standalone SQLite backup images. No real data is accessed.
"""
import json
import sqlite3
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid4, uuid5

from evaluation import recovery_audit
from tests import test_recovery_audit as baseline


SCHEMA = """CREATE TABLE upload_intents (
 request_id TEXT PRIMARY KEY,
 document_id TEXT NOT NULL UNIQUE,
 job_id TEXT NOT NULL UNIQUE,
 policy_version INTEGER NOT NULL CHECK(policy_version=1),
 request_fingerprint TEXT,
 source_revision_id TEXT,
 state TEXT NOT NULL CHECK(state IN ('receiving','parse_failed','upload_interrupted',
   'pending','publishing','published','dispatch_uncertain','deleted')),
 error_code TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 CHECK((state='deleted' AND request_fingerprint IS NULL AND source_revision_id IS NULL)
   OR (state<>'deleted' AND request_fingerprint IS NOT NULL))
);
CREATE INDEX upload_intents_pending ON upload_intents(state,created_at,request_id);
"""
STAMP = "2026-11-11T12:00:00Z"
FINGERPRINT = "b" * 64
PARSED_STATES = {"pending", "publishing", "published", "dispatch_uncertain"}


class UploadIntentAuditTests(unittest.TestCase):
    def setUp(self):
        self.fresh()

    def fresh(self):
        self.fixture = baseline.RecoveryAuditTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        return self.fixture

    def schema(self, sql=SCHEMA):
        with self.fixture.store.connection() as connection:
            connection.executescript(sql)

    def receipt(self, *, state="published", document=None, job=True, **changes):
        fixture = self.fixture
        with fixture.store.connection() as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='upload_intents'").fetchone():
                connection.executescript(SCHEMA)
        if document is None:
            if state in ("receiving", "parse_failed", "upload_interrupted"):
                document = str(uuid4())
                with fixture.store.connection() as connection:
                    connection.execute("""INSERT INTO documents(document_id,original_filename,byte_size,
                        status,index_status,created_at,updated_at) VALUES(?,?,0,?,'not_indexed',?,?)""",
                                       (document, baseline.PRIVATE, "received" if state == "receiving" else "failed", STAMP, STAMP))
            else:
                document = fixture.document
        with fixture.store.connection() as connection:
            evidence = connection.execute("SELECT revision_id FROM document_evidence WHERE document_id=?", (document,)).fetchone()
        request = uuid4().hex
        ident = uuid5(NAMESPACE_URL, "rag-playground/upload-index/v1/" + request).hex
        row = {"request_id": request, "document_id": document, "job_id": ident, "policy_version": 1,
               "request_fingerprint": None if state == "deleted" else FINGERPRINT,
               "source_revision_id": evidence[0] if state in PARSED_STATES and evidence else None,
               "state": state, "error_code": "DOCUMENT_DELETED" if state == "deleted" else None,
               "created_at": STAMP, "updated_at": STAMP}
        row.update(changes)
        if job:
            fixture.queue.enqueue([document], request_id=ident)
        with fixture.store.connection() as connection:
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("INSERT INTO upload_intents VALUES(?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))
        return row

    def inspect(self, roots=None, **options):
        roots = roots or self.fixture.snapshot()
        return self.fixture.inspect(roots, **options)

    def codes(self, report):
        return self.fixture.codes(report)

    def optional(self, report):
        return report["components"]["upload_intents"]

    def change(self, roots, sql, values=(), *, ignore_checks=False):
        with sqlite3.connect(roots[0] / "knowledge.sqlite3") as connection:
            if ignore_checks:
                connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute(sql, values)
        connection.close()

    def test_snapshot_accepts_both_http_job_policy_versions(self):
        receipt = self.receipt()
        for version, lexical in ((1, 'tf'), (2, 'active')):
            with self.subTest(version=version):
                roots = self.fixture.snapshot()
                payload = {'version': version, 'operation': 'rebuild', 'document_ids': [receipt['document_id']],
                           'lexical': lexical}
                self.fixture.mutate(roots[0] / 'jobs.sqlite3', 'UPDATE jobs SET payload_json=? WHERE job_id=?',
                                    (json.dumps(payload), receipt['job_id']))
                report = self.inspect(roots)
                self.assertIn('UPLOAD_INTENT_JOB_PRESENT', self.codes(report))
                self.assertNotIn('JOB_RECORD_INVALID', self.codes(report))

    def test_absent_optional_table_is_valid_legacy_and_never_initialized(self):
        roots = self.fixture.snapshot()
        before = self.fixture.manifest(*roots)
        with self.fixture.source_guard(*roots) as observed:
            report = self.inspect(roots)
        self.assertEqual(recovery_audit.exit_code(report), 0)
        self.assertEqual(self.optional(report), {"presence": "absent", "inspection": "complete",
                                                "legacy": True, "records": 0, "states": {}})
        self.assertEqual(observed["violations"], [])
        self.assertEqual(self.fixture.manifest(*roots), before)

    def test_empty_optional_table_is_present_and_valid(self):
        self.schema()
        report = self.inspect()
        self.assertEqual(recovery_audit.exit_code(report), 0, report)
        self.assertEqual(self.optional(report)["records"], 0)
        self.assertEqual(self.optional(report)["presence"], "present")

    def test_published_receipt_and_all_matching_job_states_are_readonly_observations(self):
        receipt = self.receipt()
        for state in ("queued", "running", "succeeded", "failed", "interrupted", "cancelled"):
            with self.subTest(state=state):
                roots = self.fixture.snapshot()
                result = json.dumps(self.fixture.succeeded["result"]) if state == "succeeded" else None
                self.fixture.mutate(roots[0] / "jobs.sqlite3",
                                    "UPDATE jobs SET state=?,attempts=?,result_json=? WHERE job_id=?",
                                    (state, 0 if state in ("queued", "cancelled") else 1, result, receipt["job_id"]))
                before = self.fixture.manifest(*roots)
                with self.fixture.source_guard(*roots) as observed:
                    report = self.inspect(roots)
                self.assertIn("UPLOAD_INTENT_JOB_PRESENT", self.codes(report), report)
                self.assertFalse({"UPLOAD_INTENT_JOB_CONFLICT", "UPLOAD_INTENT_PUBLISHED_JOB_MISSING"} & self.codes(report))
                self.assertEqual(self.optional(report)["states"], {"published": 1})
                self.assertEqual(self.fixture.manifest(*roots), before)
                self.assertEqual(observed["violations"], [])

    def test_unpublished_delivery_states_without_jobs_are_explicit(self):
        expected = {"pending": "UPLOAD_INTENT_DELIVERY_PENDING", "publishing": "UPLOAD_INTENT_DELIVERY_PUBLISHING",
                    "dispatch_uncertain": "UPLOAD_INTENT_DELIVERY_UNCERTAIN"}
        for state in expected:
            document = self.fixture.ingest("ZX" + str(len(state)))
            self.receipt(state=state, document=document, job=False)
        report = self.inspect()
        self.assertTrue(set(expected.values()) <= self.codes(report), report)
        self.assertEqual(self.optional(report)["states"], {name: 1 for name in expected})
        self.assertNotIn("UPLOAD_INTENT_PUBLISHED_JOB_MISSING", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 1)

    def test_matching_unacknowledged_receipts_are_not_missing_jobs_or_retries(self):
        for state in ("pending", "publishing", "dispatch_uncertain"):
            self.receipt(state=state, document=self.fixture.ingest("ZX" + str(len(state))))
        report = self.inspect()
        self.assertIn("UPLOAD_INTENT_DELIVERY_UNACKNOWLEDGED", self.codes(report), report)
        self.assertIn("UPLOAD_INTENT_JOB_PRESENT", self.codes(report))
        self.assertFalse({"UPLOAD_INTENT_PUBLISHED_JOB_MISSING", "UPLOAD_INTENT_DELIVERY_UNCERTAIN"} & self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 0)

    def test_receiving_failed_and_interrupted_receipts_are_inventory_only(self):
        for state in ("receiving", "parse_failed", "upload_interrupted"):
            self.receipt(state=state, job=False)
        report = self.inspect()
        self.assertEqual(self.optional(report)["states"], {"receiving": 1, "parse_failed": 1, "upload_interrupted": 1})
        self.assertTrue({"UPLOAD_INTENT_RECEIVING", "UPLOAD_INTENT_PARSE_FAILED", "UPLOAD_INTENT_UPLOAD_INTERRUPTED"} <= self.codes(report))
        self.assertNotIn("UPLOAD_INTENT_SOURCE_STATE_MISMATCH", self.codes(report))

    def test_published_missing_and_conflicting_job_scope_are_different_findings(self):
        for kind in ("missing", "wrong_document", "wrong_origin"):
            with self.subTest(kind=kind):
                self.fresh()
                receipt = self.receipt(job=kind != "missing")
                roots = self.fixture.snapshot()
                if kind == "wrong_document":
                    payload = {"version": 1, "operation": "rebuild", "document_ids": [str(uuid4())], "lexical": "tf"}
                    self.fixture.mutate(roots[0] / "jobs.sqlite3", "UPDATE jobs SET payload_json=? WHERE job_id=?",
                                        (json.dumps(payload), receipt["job_id"]))
                elif kind == "wrong_origin":
                    self.fixture.mutate(roots[0] / "jobs.sqlite3", "UPDATE jobs SET origin='offline' WHERE job_id=?", (receipt["job_id"],))
                report = self.inspect(roots)
                self.assertIn("UPLOAD_INTENT_PUBLISHED_JOB_MISSING" if kind == "missing" else "UPLOAD_INTENT_JOB_CONFLICT", self.codes(report), report)
                self.assertEqual(recovery_audit.exit_code(report), 1)

    def test_fixed_uuid5_mismatch_does_not_infer_missing_job_history(self):
        self.receipt(job=False, job_id=uuid4().hex)
        report = self.inspect()
        self.assertIn("UPLOAD_INTENT_JOB_ID_MISMATCH", self.codes(report), report)
        self.assertNotIn("UPLOAD_INTENT_PUBLISHED_JOB_MISSING", self.codes(report))

    def test_source_document_tombstone_and_deleted_receipt_relations(self):
        for kind, expected in (("missing", "UPLOAD_INTENT_DOCUMENT_MISSING"),
                               ("wrong_state", "UPLOAD_INTENT_SOURCE_STATE_MISMATCH"),
                               ("tombstone", "UPLOAD_INTENT_TOMBSTONE_MISMATCH"),
                               ("deleted_without_tombstone", "UPLOAD_INTENT_DELETED_WITHOUT_TOMBSTONE")):
            with self.subTest(kind=kind):
                self.fresh()
                if kind == "missing":
                    self.receipt(state="pending", document=str(uuid4()), job=False, source_revision_id="rev1:" + "a" * 64)
                elif kind == "tombstone":
                    self.fixture.store.delete(self.fixture.document, self.fixture.archive.purge_document)
                    self.receipt(state="pending", job=False, source_revision_id="rev1:" + "a" * 64)
                elif kind == "deleted_without_tombstone":
                    self.receipt(state="deleted", job=False)
                else:
                    self.receipt(state="pending", job=False)
                roots = self.fixture.snapshot()
                if kind == "wrong_state":
                    self.change(roots, "UPDATE documents SET status='failed' WHERE document_id=?", (self.fixture.document,))
                report = self.inspect(roots)
                self.assertIn(expected, self.codes(report), report)

    def test_revision_mismatch_and_unavailable_source_revision_are_distinct(self):
        for kind, expected in (("different", "UPLOAD_INTENT_REVISION_MISMATCH"),
                               ("unavailable", "UPLOAD_INTENT_REVISION_UNAVAILABLE")):
            with self.subTest(kind=kind):
                self.fresh()
                self.receipt(source_revision_id="rev1:" + "e" * 64) if kind == "different" else self.receipt()
                roots = self.fixture.snapshot()
                if kind == "unavailable":
                    self.change(roots, "UPDATE document_evidence SET revision_id='invalid' WHERE document_id=?", (self.fixture.document,))
                report = self.inspect(roots)
                self.assertIn(expected, self.codes(report), report)
                self.assertEqual(report["components"]["originals"]["inspection"], "complete")

    def test_deleted_scrub_violation_keeps_valid_core_physical_inventory(self):
        self.fixture.store.delete(self.fixture.document, self.fixture.archive.purge_document)
        kept = self.fixture.ingest("ZX789")
        receipt = self.receipt(state="deleted", job=False)
        for field, value in (("request_fingerprint", FINGERPRINT), ("source_revision_id", "rev1:" + "d" * 64)):
            with self.subTest(field=field):
                roots = self.fixture.snapshot()
                self.change(roots, "UPDATE upload_intents SET " + field + "=? WHERE request_id=?", (value, receipt["request_id"]), ignore_checks=True)
                (roots[0] / "originals" / (kept + ".pdf")).unlink()
                report = self.inspect(roots)
                self.assertTrue({"UPLOAD_INTENT_CONSTRAINT_FAILED", "UPLOAD_INTENT_DELETED_UNSCRUBBED", "ORIGINAL_MISSING"} <= self.codes(report), report)
                self.assertEqual(report["components"]["knowledge"]["integrity"], "core_checked_optional_constraints_failed")
                self.assertEqual(report["components"]["originals"]["inspection"], "complete")
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assertNotIn(value, json.dumps(report))

    def test_scrubbed_deleted_receipt_needs_tombstone_but_not_surviving_job_history(self):
        self.fixture.store.delete(self.fixture.document, self.fixture.archive.purge_document)
        self.receipt(state="deleted", job=False)
        report = self.inspect()
        self.assertEqual(self.optional(report)["states"], {"deleted": 1})
        self.assertFalse({"UPLOAD_INTENT_DELETED_WITHOUT_TOMBSTONE", "UPLOAD_INTENT_DELETED_UNSCRUBBED",
                          "UPLOAD_INTENT_PUBLISHED_JOB_MISSING"} & self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 0, report)

    def test_job_before_parse_ready_is_observed_without_execution(self):
        self.receipt(state="upload_interrupted", job=True)
        report = self.inspect()
        self.assertIn("UPLOAD_INTENT_JOB_BEFORE_READY", self.codes(report), report)
        self.assertIn("UPLOAD_INTENT_JOB_PRESENT", self.codes(report))
        self.assertEqual(self.optional(report)["states"], {"upload_interrupted": 1})

    def test_present_optional_schema_projection_and_unique_constraints_are_required(self):
        variants = {
            "no_doc_unique": SCHEMA.replace("document_id TEXT NOT NULL UNIQUE", "document_id TEXT NOT NULL"),
            "no_job_unique": SCHEMA.replace("job_id TEXT NOT NULL UNIQUE", "job_id TEXT NOT NULL"),
            "no_primary": SCHEMA.replace("request_id TEXT PRIMARY KEY", "request_id TEXT"),
            "wrong_type": SCHEMA.replace("policy_version INTEGER", "policy_version TEXT"),
            "wrong_nullability": SCHEMA.replace("document_id TEXT NOT NULL UNIQUE", "document_id TEXT UNIQUE"),
        }
        for kind, schema in variants.items():
            with self.subTest(kind=kind):
                self.fresh()
                self.schema(schema)
                roots = self.fixture.snapshot()
                (roots[0] / "originals" / (self.fixture.document + ".pdf")).unlink()
                report = self.inspect(roots)
                self.assertTrue({"UPLOAD_INTENT_SCHEMA_UNSUPPORTED", "ORIGINAL_MISSING"} <= self.codes(report), report)
                self.assertEqual(report["components"]["originals"]["inspection"], "complete")
                self.assertEqual(recovery_audit.exit_code(report), 2)

    def test_valid_unique_indexes_are_inspected_with_bound_names_and_partial_is_insufficient(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                self.fresh()
                self.schema(SCHEMA.replace("TEXT NOT NULL UNIQUE", "TEXT NOT NULL"))
                with self.fixture.store.connection() as connection:
                    for column in ("document_id", "job_id"):
                        private_name = baseline.PRIVATE + "');DROP TABLE documents;--" + column
                        connection.execute('CREATE UNIQUE INDEX "' + private_name.replace('"', '""') +
                                           '" ON upload_intents(' + column + ')' + (" WHERE state='published'" if partial else ""))
                report = self.inspect()
                self.assertEqual(recovery_audit.exit_code(report), 2 if partial else 0, report)
                self.fixture.assert_private(report)

    def test_invalid_optional_versions_states_ids_and_fingerprints_do_not_hide_originals(self):
        for field, value in (("policy_version", 2), ("state", "unknown"),
                             ("request_id", uuid4().hex.upper()), ("document_id", uuid4().hex),
                             ("request_fingerprint", None), ("source_revision_id", None)):
            with self.subTest(field=field):
                self.fresh()
                self.receipt(job=False)
                roots = self.fixture.snapshot()
                self.change(roots, "UPDATE upload_intents SET " + field + "=?", (value,), ignore_checks=True)
                report = self.inspect(roots)
                self.assertIn("UPLOAD_INTENT_RECORD_INVALID", self.codes(report), report)
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assertEqual(report["components"]["originals"]["inspection"], "complete")
                self.assertNotIn("UPLOAD_INTENT_PUBLISHED_JOB_MISSING", self.codes(report))

    def test_invalid_knowledge_or_jobs_never_create_absence_findings_from_filtered_rows(self):
        for component in ("knowledge", "jobs"):
            with self.subTest(component=component):
                self.fresh()
                receipt = self.receipt()
                roots = self.fixture.snapshot()
                if component == "knowledge":
                    self.change(roots, "UPDATE documents SET status='invalid' WHERE document_id=?", (self.fixture.document,))
                else:
                    self.fixture.mutate(roots[0] / "jobs.sqlite3", "UPDATE jobs SET payload_json=? WHERE job_id=?",
                                        (baseline.PRIVATE + "{", receipt["job_id"]))
                report = self.inspect(roots)
                self.assertIn("UPLOAD_INTENT_SOURCE_COMPARISON_UNAVAILABLE" if component == "knowledge" else
                              "UPLOAD_INTENT_JOB_COMPARISON_UNAVAILABLE", self.codes(report), report)
                self.assertFalse({"UPLOAD_INTENT_DOCUMENT_MISSING", "UPLOAD_INTENT_PUBLISHED_JOB_MISSING"} & self.codes(report))
                self.fixture.assert_private(report)

    def test_historical_index_mismatch_remains_informational_with_valid_receipt(self):
        from rag_app.retrieval.index import rebuild
        rebuild(self.fixture.store)
        self.receipt()
        report = self.inspect()
        historical = [item for item in report["findings"] if item["code"] == "JOB_INDEX_HISTORICAL"]
        self.assertTrue(historical, report)
        self.assertTrue(all(item["severity"] == "info" for item in historical))
        self.assertIn("UPLOAD_INTENT_JOB_PRESENT", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 0)
        self.assertEqual(report["limitations"]["latest_deletion_facts"], "unverified")

    def test_sidecars_do_not_allow_direct_source_reads_for_optional_table(self):
        self.receipt()
        roots = self.fixture.snapshot()
        (roots[0] / "knowledge.sqlite3-wal").write_bytes(b"")
        before = self.fixture.manifest(*roots)
        with self.fixture.source_guard(*roots) as observed:
            report = self.inspect(roots)
        self.assertIn("SQLITE_SIDECARS_UNSUPPORTED", self.codes(report))
        self.assertEqual(recovery_audit.exit_code(report), 2)
        self.assertNotEqual(self.optional(report).get("presence"), "absent")
        self.assertEqual(observed["violations"], [])
        self.assertEqual(before, self.fixture.manifest(*roots))

    def test_mixed_core_or_nonexact_check_failures_cannot_use_optional_isolation(self):
        for kind in ("core", "nonexact_optional_name"):
            with self.subTest(kind=kind):
                self.fresh()
                self.receipt(policy_version=2, job=False)
                roots = self.fixture.snapshot()
                if kind == "core":
                    self.change(roots, "UPDATE index_metadata SET singleton=2", ignore_checks=True)
                else:
                    with sqlite3.connect(roots[0] / "knowledge.sqlite3") as connection:
                        connection.execute("PRAGMA ignore_check_constraints=ON")
                        connection.execute("CREATE TABLE upload_intents_private(value INTEGER CHECK(value=1))")
                        connection.execute("INSERT INTO upload_intents_private VALUES(2)")
                    connection.close()
                report = self.inspect(roots)
                self.assertIn("SQLITE_INTEGRITY_FAILED", self.codes(report), report)
                self.assertNotIn("UPLOAD_INTENT_CONSTRAINT_FAILED", self.codes(report))
                self.assertEqual(report["components"]["originals"]["inspection"], "unavailable")
                self.assertNotIn("upload_intents_private", json.dumps(report))

    def test_exception_and_exhausted_budget_restore_private_check_configuration(self):
        self.receipt(policy_version=2, job=False)
        roots = self.fixture.snapshot()
        for failure in ("exception", "progress"):
            with self.subTest(failure=failure):
                changes = []

                class Observed(sqlite3.Connection):
                    def execute(self, sql, *args, **kwargs):
                        result = super().execute(sql, *args, **kwargs)
                        if sql in ("PRAGMA ignore_check_constraints=ON", "PRAGMA ignore_check_constraints=OFF"):
                            changes.append(sql)
                        return result

                original_rows = recovery_audit._Audit.rows
                calls = [0]

                def fault(observer, connection, sql, parameters=()):
                    if sql == "PRAGMA integrity_check":
                        calls[0] += 1
                        if calls[0] == 2:
                            if failure == "exception":
                                raise sqlite3.OperationalError(baseline.PRIVATE)
                            connection.set_progress_handler(lambda: 1, 1)
                    return original_rows(observer, connection, sql, parameters)

                with self.fixture.source_guard(*roots) as observed:
                    guarded_connect = sqlite3.connect

                    def connect(*args, **kwargs):
                        return guarded_connect(*args, **dict(kwargs, factory=Observed))

                    with patch("sqlite3.connect", side_effect=connect), patch.object(recovery_audit._Audit, "rows", fault):
                        report = self.inspect(roots)
                self.assertEqual(changes[:2], ["PRAGMA ignore_check_constraints=ON", "PRAGMA ignore_check_constraints=OFF"])
                self.assertEqual(recovery_audit.exit_code(report), 2)
                self.assertEqual(observed["violations"], [])
                self.fixture.assert_private(report)

    def test_truncated_integrity_output_cannot_certify_optional_only_failure(self):
        for _ in range(101):
            self.receipt(state="pending", document=str(uuid4()), job=False, policy_version=2,
                         source_revision_id="rev1:" + "a" * 64)
        roots = self.fixture.snapshot()
        with sqlite3.connect(roots[0] / "knowledge.sqlite3") as connection:
            observed = connection.execute("PRAGMA integrity_check").fetchall()
        connection.close()
        self.assertEqual(len(observed), 100)
        self.assertTrue(all(row == ("CHECK constraint failed in upload_intents",) for row in observed))
        report = self.inspect(roots)
        self.assertIn("SQLITE_INTEGRITY_FAILED", self.codes(report), report)
        self.assertNotIn("UPLOAD_INTENT_CONSTRAINT_FAILED", self.codes(report))
        self.assertEqual(report["components"]["originals"]["inspection"], "unavailable")
        self.assertEqual(recovery_audit.exit_code(report), 2)

        # Error enumeration order is unspecified. Verify a mixed failure is
        # also refused without claiming its nonexact error was hidden by the cap.
        with sqlite3.connect(roots[0] / "knowledge.sqlite3") as connection:
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("CREATE TABLE upload_intents_private(value INTEGER CHECK(value=1))")
            connection.execute("INSERT INTO upload_intents_private VALUES(2)")
            connection.commit()
            connection.execute("PRAGMA ignore_check_constraints=OFF")
            mixed = connection.execute("PRAGMA integrity_check").fetchall()
        connection.close()
        self.assertEqual(len(mixed), 100)
        report = self.inspect(roots)
        self.assertIn("SQLITE_INTEGRITY_FAILED", self.codes(report), report)
        self.assertNotIn("UPLOAD_INTENT_CONSTRAINT_FAILED", self.codes(report))
        self.assertEqual(report["components"]["originals"]["inspection"], "unavailable")
        self.assertEqual(recovery_audit.exit_code(report), 2)

    def test_private_connection_checks_constraints_but_rejects_real_sql_writes(self):
        self.receipt(policy_version=2, job=False)
        roots = self.fixture.snapshot()
        before = self.fixture.manifest(*roots)
        checked = []

        class Observed(sqlite3.Connection):
            def set_authorizer(self, callback):
                self.saved_authorizer = callback
                return super().set_authorizer(callback)

        original_rows = recovery_audit._Audit.rows

        def verify(observer, connection, sql, parameters=()):
            if not checked:
                checked.append(True)
                saved = connection.saved_authorizer
                connection.set_authorizer(None)
                try:
                    self.assertEqual(connection.execute("PRAGMA query_only").fetchone()[0], 1)
                    count = connection.execute("SELECT count(*) FROM documents").fetchone()[0]
                    # Check the real query-only layer independently of the
                    # authorizer. These statements must not alter the copy.
                    for statement in ("DELETE FROM documents", "UPDATE documents SET status='failed'",
                                      "CREATE TABLE should_not_exist(value INTEGER)"):
                        with self.assertRaises(sqlite3.Error):
                            connection.execute(statement)
                    self.assertEqual(connection.execute("SELECT count(*) FROM documents").fetchone()[0], count)
                finally:
                    connection.set_authorizer(saved)
                for statement in ("DELETE FROM documents", "INSERT INTO documents DEFAULT VALUES",
                                  "CREATE TABLE should_not_exist(value INTEGER)",
                                  "ATTACH DATABASE ':memory:' AS unapproved",
                                  "PRAGMA query_only=OFF", "PRAGMA writable_schema=ON", "PRAGMA journal_mode=DELETE"):
                    with self.assertRaises(sqlite3.Error):
                        connection.execute(statement)
            return original_rows(observer, connection, sql, parameters)

        with self.fixture.source_guard(*roots) as observed:
            guarded_connect = sqlite3.connect

            def connect(*args, **kwargs):
                return guarded_connect(*args, **dict(kwargs, factory=Observed))

            with patch("sqlite3.connect", side_effect=connect), patch.object(recovery_audit._Audit, "rows", verify):
                report = self.inspect(roots)
        self.assertEqual(checked, [True])
        self.assertIn("UPLOAD_INTENT_CONSTRAINT_FAILED", self.codes(report), report)
        self.assertEqual(observed["violations"], [])
        self.assertEqual(before, self.fixture.manifest(*roots))

    def test_optional_row_limit_preserves_physical_core_coverage(self):
        for _ in range(40):
            self.receipt(state="pending", job=False, document=str(uuid4()), source_revision_id="rev1:" + "a" * 64)
        report = self.inspect(limits={"rows": 32})
        self.assertIn("ROW_LIMIT_EXCEEDED", self.codes(report), report)
        self.assertEqual(report["components"]["originals"]["inspection"], "complete")
        self.assertEqual(self.optional(report)["inspection"], "unavailable")
        self.assertEqual(recovery_audit.exit_code(report), 2)

    def test_real_guarded_cli_never_discloses_fingerprint_revision_or_private_text(self):
        receipt = self.receipt()
        roots = self.fixture.snapshot()
        before = self.fixture.manifest(*roots)
        completed = self.fixture.cli(roots)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        report = json.loads(completed.stdout)
        self.assertIn("UPLOAD_INTENT_JOB_PRESENT", self.codes(report))
        self.fixture.assert_private(report)
        self.assertNotIn(receipt["request_fingerprint"], completed.stdout)
        self.assertNotIn(receipt["source_revision_id"], completed.stdout)
        self.assertEqual(before, self.fixture.manifest(*roots))


if __name__ == "__main__":
    unittest.main()
