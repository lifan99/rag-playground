# Experimental recovery snapshot audit

范围补充（2026-11-13）：现有捕获、清单核验和恢复检查不自动包含 `conversations.sqlite3`，不能作为整个应用聊天历史的完整恢复点；迁移会话需停服后另行保留会话库，见[连续对话](local-conversations.md)。本页批次验证数字仍属 2026-11-11 原时点，本次未重跑。

`evaluation.recovery_audit` inventories explicitly selected, already isolated
snapshot copies. It reads knowledge, task receipts, original files, and an
explicit trace archive copy. It reports discrepancies without initializing the
application or changing a document, task, deletion state, index, or archive.

**A successful audit is not evidence that a snapshot is current or safe to
restore.** Every report retains unverified snapshot provenance, latest deletion
facts, standalone-image provenance, and a missing common capture epoch.

The optional [stopped-source capture experiment](snapshot-capture.md) can produce
these isolated copies under its explicit quiescence and standalone-file contract.
This auditor does not parse that tool's capture manifest: an audit exit of zero
cannot establish capture completion or upgrade an incomplete/unconfirmed capture.
The separate [read-only manifest verifier](snapshot-verify.md) can check that the
current published capture manifest, fixed layout and bytes agree. It does not
authenticate the manifest or reconstruct the original capture acknowledgment.
Verify that result and this semantic audit separately; neither certifies freshness
or restore safety, even when both pass.

## Inputs and invocation

Run from a code checkout with its existing Linux/WSL Python environment:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m evaluation.recovery_audit \
  --snapshot-root /path/to/already-isolated/document-snapshot \
  --trace-snapshot-root /path/to/already-isolated/trace-snapshot
```

The document snapshot contains `knowledge.sqlite3`, `jobs.sqlite3`, and the
direct children of `originals/`. The trace snapshot contains
`query-traces.sqlite3`. An external configured archive must be supplied
explicitly; the command does not discover application configuration, read an
environment data-root fallback, or search other directories.

Use `--trace-not-supplied` instead of `--trace-snapshot-root` for a deliberately
partial audit. This always leaves trace coverage unavailable and exits 2.
Missing jobs/archive files may mean a feature was never used or a backup was
incomplete; the command reports absence without inventing that history.

Inputs must be absolute paths to separate quiescent snapshot copies. They must
be standalone database images: any matching WAL, SHM, rollback journal, or
super-journal artifact makes that component unsupported. Even an empty sidecar
causes refusal to inspect that database. The tool does not discard sidecars,
checkpoint, reconstruct a WAL view, or prepare a snapshot for the caller.
Absence of sidecars cannot prove completeness: a required WAL could already
have been omitted before the audit received the files.

This is an experimental evaluator, not a production recovery command. There
are no repair, restore, delete, purge, retry, schema-migration, or service-start
options. Never use the result as permission to replace active databases or
serve a restored copy.

## What the report means

The single stdout document has schema `rag-recovery-audit/1`, component coverage,
fixed finding codes, default bounds, runtime SQLite version, and permanent
limitations. Findings are sorted deterministically. The report excludes
document filenames/text, query/answer text, trace records, task payloads, claim
tokens, source paths, raw exception messages, and raw SQLite diagnostics.
Validated generated IDs identify affected records; other names/identifiers are
represented by hashes. Database digests identify inspected artifacts, not
their authenticity or freshness. Treat even this reduced report as local
metadata; the tool sends nothing over a network.

| Exit | Meaning |
| --- | --- |
| 0 | Requested checks completed with informational findings only. This is not a restore-safety or freshness certificate. |
| 1 | Checks completed and found warnings or errors. |
| 2 | Inspection was refused or incomplete: missing components, unsupported sidecars/schema, invalid authoritative records, unavailable reference coverage, exceeded budgets, read failure, or observed source changes. This takes precedence over exit 1. |

The supported schema projection checks ordinary-table identity, required
column names/types/nullability, primary-key structure, and expected foreign-key
declarations. An optional `upload_intents` table is described separately below;
its absence is a supported legacy snapshot and does not make coverage partial.
It then runs SQLite integrity and foreign-key checks against private copies.
This is not authentication of every schema constraint or a full FTS/vector
consistency proof. Unknown schemas are reported rather than migrated.

Important finding groups:

- `ORIGINAL_MISSING`, `ORIGINAL_SIZE_MISMATCH`, `ORIGINAL_HASH_MISMATCH`: a parsed
  source lacks its original or differs from recorded size/evidence SHA-256.
  Missing supported evidence produces `ORIGINAL_HASH_UNVERIFIABLE`; no PDF is
  reparsed to manufacture a replacement identity.
- `ORIGINAL_UNREFERENCED`, `FAILED_UPLOAD_RESIDUAL`,
  `UPLOAD_STATE_REQUIRES_REVIEW`, `ORIGINAL_PART_RESIDUAL`: observed leftovers or
  unfinished upload states. These are findings, never deletion instructions.
- `DELETION_PENDING` and `PENDING_DELETION_*_RESIDUAL`: cleanup is unfinished.
  A remaining PDF or trace does not make the source eligible for indexing.
- `COMPLETE_DELETION_ORIGINAL_RESIDUAL`, `COMPLETE_DELETION_TRACE_RESIDUAL`,
  `COMPLETE_DELETION_DOCUMENT_RESIDUAL`, `TOMBSTONE_CONTENT_RESIDUAL`: the selected
  artifacts contain data inconsistent with their tombstones. A complete
  tombstone can hide an old copied original while leaving it on disk; the
  application's idempotent delete returns early for complete tombstones. This
  auditor neither repairs that mismatch nor claims physical erasure.
- `JOB_INDEX_HISTORICAL`: a successful receipt refers to a different index ID.
  This is informational and can follow an ordinary later rebuild or deletion;
  it does not by itself diagnose a mismatched backup. `JOB_INDEX_ID_MATCH` is
  also only informational. Neither result proves current source usability.
- `JOB_SUCCESS_WITHOUT_CURRENT_INDEX`, `JOB_SCOPE_NO_LONGER_PRESENT`: historical
  success does not establish that the source/index exists in the selected
  knowledge copy. If authoritative knowledge records are invalid, dependent
  comparisons are unavailable instead of inferring absence from filtered rows.
- `JOB_RUNNING_SNAPSHOT`, `JOB_TARGET_DELETED`, `JOB_TARGET_MISSING`: persisted
  work requires review against the selected knowledge. The auditor never claims,
  recovers, cancels, or retries the task. A failed task is not a deletion ledger.
- `TRACE_RECORD_INVALID`, `JOB_RECORD_INVALID`: malformed records are not
  interpreted as empty references. Reference coverage is marked incomplete.
- `SOURCE_CHANGED_DURING_AUDIT`: a source entry, file identity/metadata, or
  directory binding changed during observation. All derived observations and
  findings are suppressed; the result is incomplete.

Raw copied trace rows are inspected, including expired and currently hidden
records. The normal `TraceArchive.read()` API is deliberately not used because
its retention/deletion filters can hide physical residuals. The current pure
trace-schema/reference validator is reused after strict, bounded JSON decoding.
Unknown document references are informational: failed queries can legitimately
refer to nonexistent sources. Stored residuals do not prove that the current
application would expose those records.

## Optional durable upload receipts

When `upload_intents` is present, the auditor checks its version-1 ordered
column/type/nullability/default/primary-key projection, absence of foreign keys,
and full unique indexes for request, document, and job identities. A partial
unique index does not establish this constraint. This is a supported projection,
not SQL DDL equivalence. It validates bounded rows for canonical identities,
policy version, allowed states, UTC timestamps, fingerprint/revision formats,
and the fixed UUIDv5 job identity. Parsed receipt states require a `rev1:`
revision. Deleted receipts must scrub their fingerprint and revision.

Source comparisons use the selected knowledge copy's documents, tombstones,
and evidence revision. Job comparisons use the selected jobs copy's fixed job
ID, HTTP origin, retry policy, and exact rebuild scope. Invalid authoritative
knowledge or job records make dependent comparisons unavailable; omitted invalid
rows are never treated as proof of absence. A malformed optional component can
remain separately incomplete while independently checked physical source
inventory remains available.

| Finding group | Meaning |
| --- | --- |
| `UPLOAD_INTENT_DOCUMENT_MISSING`, `UPLOAD_INTENT_SOURCE_STATE_MISMATCH`, `UPLOAD_INTENT_TOMBSTONE_MISMATCH`, `UPLOAD_INTENT_DELETED_WITHOUT_TOMBSTONE` | Receipt and selected source/deletion facts disagree. |
| `UPLOAD_INTENT_REVISION_MISMATCH`, `UPLOAD_INTENT_REVISION_UNAVAILABLE` | Receipt revision differs from evidence, or that comparison lacks valid evidence. |
| `UPLOAD_INTENT_DELETED_UNSCRUBBED`, `UPLOAD_INTENT_JOB_ID_MISMATCH` | Deleted receipt retains a fingerprint/revision, or its job ID violates the deterministic contract. |
| `UPLOAD_INTENT_PUBLISHED_JOB_MISSING`, `UPLOAD_INTENT_JOB_CONFLICT`, `UPLOAD_INTENT_JOB_BEFORE_READY` | Published history is missing, the fixed job has a conflicting scope, or job delivery precedes a ready source state. |
| `UPLOAD_INTENT_DELIVERY_PENDING`, `UPLOAD_INTENT_DELIVERY_PUBLISHING`, `UPLOAD_INTENT_DELIVERY_UNCERTAIN` | Saved delivery state needs review; the auditor does not dispatch, acknowledge, or retry it. |
| `UPLOAD_INTENT_JOB_PRESENT`, `UPLOAD_INTENT_DELIVERY_UNACKNOWLEDGED` | A matching job exists in the selected history, in any execution state. This does not execute it or prove current index usability. |
| `UPLOAD_INTENT_RECEIVING`, `UPLOAD_INTENT_PARSE_FAILED`, `UPLOAD_INTENT_UPLOAD_INTERRUPTED` | Incomplete upload/parse inventory, without automatic reparse. |

The fingerprint is checked for format and deletion scrubbing; it is not
recomputed from a normalized multipart request that is absent from the snapshot.
A historical successful job's index difference remains informational. Receipt
checks cannot establish a common database epoch, the latest deletion facts, or
snapshot freshness.

The optional component may violate CHECK constraints independently of readable
core data. Only fewer than 100 global integrity diagnostics, all exactly the
SQLite diagnostic for a CHECK failure in `upload_intents`, permit a conservative
isolation attempt on the private copy. With CHECK evaluation temporarily
disabled, a second global structural check must pass. CHECK evaluation is then
restored, and each fixed core table must independently pass its integrity check.
Other errors, mixed errors, a possibly truncated 100-error result, and exhausted
budgets refuse this isolation. Restoration occurs even after exceptions or a
progress interruption. This case reports `UPLOAD_INTENT_CONSTRAINT_FAILED` and
`integrity: core_checked_optional_constraints_failed`; overall coverage remains
incomplete with exit 2. It never reports the entire database's integrity as clean.

## Read boundary and limits

Source directory components are opened without following symlinks. File reads
use pinned directory descriptors, regular-file checks, `O_NOFOLLOW`, and
`O_NONBLOCK`; hardlinks and special files are rejected. Only canonical document
UUIDs can form expected original basenames. User filenames and persisted path
strings are never used as filesystem targets.

SQLite never connects to a source path. Standalone database bytes are copied
into fresh private files created with mode 0600. SQLite opens only the existing
private copies using `mode=rw` (which does not create a missing database), then
immediately enables `query_only`, disables trusted schema and extension loading,
and installs a strict diagnostic authorizer before inspecting schema or records.
DML, DDL, ATTACH, and dangerous configuration changes are denied. Its FTS5
reader's internal `data_version` read is allowed. Original PDFs are streamed only
for hash/size checks and are not parsed or copied into scratch.

This private-copy connection mode matters on the tested SQLite 3.45.1 runtime:
its schema loader omits CHECK expressions for a read-only Btree, so an immutable
or `mode=ro` connection can return clean integrity results without evaluating
those CHECKs. The pinned [SQLite 3.45.1 schema-loader source](https://raw.githubusercontent.com/sqlite/sqlite/version-3.45.1/src/build.c)
documents that conditional in `sqlite3AddCheckConstraint`. This is a correction
to the earlier read-only-copy implementation, not a claim about every SQLite
version. Earlier dated test receipts remain historical evidence and do not
establish CHECK coverage. Source read-only boundaries are unchanged.

Scratch-parent validation happens before any temporary-file probe or creation.
Creation, SQLite access, and cleanup are anchored through a pinned parent
descriptor under `/proc/self/fd`, so replacement of the parent pathname cannot
redirect them into an input. Ordinary path overlap and same-directory aliases
are rejected. Use ordinary isolated local directories: exotic bind-mount alias
topologies and hostile mount manipulation are not certified or supported.

The promise is no intentional source-content or source-namespace writes.
Ordinary reads may update filesystem access times. Private scratch contains
copied database content and may acquire SQLite sidecars; private bytes are not
promised unchanged. Scratch is removed on normal exit and is not securely erased;
an abrupt process termination can leave private scratch files behind. No source
cleanup, chmod, lock creation, or checkpoint occurs.

Source identity, metadata and directory entries are rechecked before returning
observations. These checks detect observed changes; they cannot prove that every
possible writer was excluded. Quiescence is declared by the caller. The service
lock is not used to certify it: some queue writes occur outside that lock and
the configured trace archive can have independent writers.

Default budgets are 256 MiB per database, 100,000 rows per inspected table,
10,000 entries per inspected directory, 1 GiB of original bytes hashed, 256 KiB
per JSON field, 64 JSON nesting levels, 100,000 decoded JSON nodes, and 5 million
SQLite virtual-machine steps per database. JSON is bounded before recursive
decoding; duplicate keys and non-finite constants are rejected. SQLite work has
a separate progress budget. The Python API can reduce these bounds for tests,
not increase them. There is no CLI bypass. Hitting a budget means incomplete
coverage rather than a truncated clean inventory.

Full PDF parsing, retrieval quality, FTS content equivalence, vectors, a trusted
latest tombstone ledger, source backup creation, live-database access, and
cross-resource restore coordination remain outside scope.

## Isolated verification

`tests/test_recovery_audit.py` and `tests/test_upload_intent_audit.py` build synthetic application fixtures, copy
standalone SQLite images with the backup API, and passes only those copies to
the auditor. Tests deny source-write attempts and source SQLite connections,
check filesystem fingerprints, exercise guarded real CLI subprocesses, and
cover mismatched artifacts, malformed data, unsafe paths, resource limits, and
source changes. The upload-intent matrix covers legacy absence, delivery and
failure states, source/revision/job conflicts, deleted scrubbing, optional-only
versus mixed integrity failures, a real 100-error truncated result, and CHECK
configuration restoration after exceptions/progress interruption. Actual private
connections prove that CHECK violations are detected while SQL writes remain
denied; source fingerprints and the source-write guard remain checked. The
truncation test does not depend on SQLite's unspecified error enumeration order
or claim that a mixed error was necessarily hidden. No real user data or network
is required.

Run these two modules using the actual project offline guards:

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python - <<'PY'
import unittest
from unittest.mock import patch
from tests import run_offline

loader = unittest.defaultTestLoader
with patch.object(loader, 'discover', side_effect=lambda *args, **kwargs:
                  unittest.TestSuite(loader.loadTestsFromName(name) for name in
                    ('tests.test_recovery_audit', 'tests.test_upload_intent_audit'))):
    raise SystemExit(run_offline.main())
PY
```

Use the existing interpreter path if testing a staging copy without its own
environment. Judge the current run by exit status, test failures/errors/skips,
and `OFFLINE_NETWORK_ATTEMPTS`, not by a historic pass count.
