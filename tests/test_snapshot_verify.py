"""Independent current-bundle byte verification; only synthetic capture output."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from evaluation import snapshot_capture as capture
from evaluation import snapshot_verify as verifier
from tests import test_recovery_audit as baseline

PRIVATE = 'PRIVATE_VERIFY_SENTINEL_375189'
PROBE = Path(__file__).with_name('snapshot_verify_probe.py')
CHILD_GUARD_SUMMARIES = []
CHILD_COUNT = 0
READONLY_GUARD_CALLS = 0
READONLY_SQLITE_ATTEMPTS = 0
READONLY_VIOLATIONS = 0
RESULT_KEYS = {'schema_version', 'status', 'code', 'capture_id', 'expected_capture_id_matched',
               'manifest_sha256', 'checked_files', 'checked_bytes', 'limitations'}
LIMITATIONS = {'manifest_authenticity': 'unverified', 'source_authenticity': 'unverified',
              'latest_deletion_facts': 'unverified', 'common_historical_epoch': 'unverified',
              'restore_safety': 'unverified', 'sqlite_integrity': 'not_checked',
              'capture_acknowledgment': 'not_reconstructed', 'quiescence': 'not_verified'}


class SnapshotVerifyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rag-verify-tests-'))
        info = self.root.lstat()
        self.identity = info.st_dev, info.st_ino
        self.child, self.sequence = None, 0
        self.observer = baseline.RecoveryAuditTests('runTest')
        self.addCleanup(self.cleanup)
        self.fixture()

    def cleanup(self):
        child = self.child
        try:
            if child is not None:
                process, pidfd = child['process'], child['pidfd']
                confirmed = False
                try:
                    if process is None:
                        if child['attempted']:
                            raise RuntimeError('Verifier child launch result unknown')
                        confirmed = True
                    else:
                        if process.poll() is None:
                            if pidfd is None:
                                process.wait(timeout=30)  # Fixed watchdog; no unpinned PID signal.
                            else:
                                try:
                                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                                except ProcessLookupError:
                                    pass
                                process.wait(timeout=5)
                        process.wait(timeout=1)
                        confirmed = True
                finally:
                    try:
                        path = self.root / 'guard.json'
                        guard = json.loads(path.read_text()) if path.exists() else {}
                        if guard and (guard.get('version'), guard.get('nonce'), guard.get('exit_code')) != (
                                1, child['nonce'], process.poll() if process else None):
                            raise RuntimeError('Verifier child guard identity mismatch')
                        summary = {'exit_confirmed': confirmed, 'network_attempts': guard.get('network_attempts'),
                                   'source_violations': guard.get('source_violations'),
                                   'sqlite_attempts': guard.get('sqlite_attempts'), 'guard_scope': guard.get('guard_scope'),
                                   'returncode': process.poll() if process else None}
                        CHILD_GUARD_SUMMARIES.append(summary)
                        print('SNAPSHOT_VERIFY_CHILD_SUMMARY ' + json.dumps(summary, sort_keys=True), flush=True)
                    finally:
                        if confirmed:
                            if process is not None:
                                process.stdout.close()
                                process.stderr.close()
                            if pidfd is not None:
                                os.close(pidfd)
            info = self.root.lstat()
            outer = Path(tempfile.gettempdir()).resolve(strict=True)
            if (not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != self.identity
                    or self.root == outer or not self.root.resolve(strict=True).is_relative_to(outer)):
                raise RuntimeError('Verifier fixture identity/root changed')
            shutil.rmtree(self.root)
        except BaseException:
            marker = Path(tempfile.gettempdir()) / '.retain-for-inspection'
            encoded = (json.dumps({'version': 1, 'code': 'VERIFY_CHILD_COMPLETION_UNKNOWN', 'fixture': str(self.root)}) + '\n').encode()
            try:
                descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass
            else:
                try:
                    if len(encoded) > 8192:
                        raise RuntimeError('Verifier retention marker bound exceeded')
                    with os.fdopen(descriptor, 'wb', closefd=False) as output:
                        output.write(encoded)
                finally:
                    os.close(descriptor)
            raise

    def fixture(self, *, empty=False, uncertain=False):
        self.sequence += 1
        case = self.root / ('case-' + str(self.sequence))
        case.mkdir()
        source, traces = case / ('documents-' + PRIVATE), case / ('traces-' + PRIVATE)
        source.mkdir()
        traces.mkdir()
        originals = source / 'originals'
        originals.mkdir()
        (source / '.local-service.lock').write_bytes(b'existing-lock')
        (source / 'knowledge.sqlite3').write_bytes(b'not SQLite: knowledge ' + PRIVATE.encode())
        (source / 'jobs.sqlite3').write_bytes(b'not SQLite: jobs')
        (traces / 'query-traces.sqlite3').write_bytes(b'not SQLite: traces')
        if not empty:
            (originals / (PRIVATE + '.pdf')).write_bytes(b'synthetic original')
            (originals / os.fsdecode(b'bad-\xff-name.part')).write_bytes(b'partial original')
        self.bundle = case / 'bundle'
        original_replace = os.replace

        def acknowledged_lost(*args, **kwargs):
            original_replace(*args, **kwargs)
            raise OSError(PRIVATE)

        if uncertain:
            with patch.object(capture.os, 'replace', side_effect=acknowledged_lost):
                result = capture.capture(source, traces, self.bundle, all_connections_closed=True)
            self.assertEqual((result['status'], result['code']), ('unconfirmed', 'CAPTURE_PUBLICATION_UNCONFIRMED'))
        else:
            result = capture.capture(source, traces, self.bundle, all_connections_closed=True)
            self.assertEqual((result['status'], result['code']), ('complete', 'CAPTURE_COMPLETE'))
        self.manifest_path = self.bundle / 'manifest.json'
        self.manifest = json.loads(self.manifest_path.read_text())
        self.assertEqual(self.manifest['status'], 'complete')
        return result

    def save(self, manifest=None):
        self.manifest_path.write_text(json.dumps(self.manifest if manifest is None else manifest, sort_keys=True) + '\n')

    @contextmanager
    def readonly(self):
        global READONLY_GUARD_CALLS, READONLY_SQLITE_ATTEMPTS, READONLY_VIOLATIONS
        active, violations = [True], []
        evidence = {'sqlite_targets': [], 'violations': []}
        writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

        def denied(event):
            violations.append(event)
            raise AssertionError('Verifier attempted a write or SQLite connection')

        def hook(event, args):
            if not active[0]:
                return
            if event == 'open' and args[2] & writes:
                denied(event)
            elif event in ('sqlite3.connect', 'os.remove', 'os.rmdir', 'os.mkdir', 'os.chmod', 'os.chown',
                           'os.utime', 'os.truncate', 'os.rename', 'os.link', 'os.symlink'):
                denied(event)

        sys.addaudithook(hook)
        try:
            with self.observer.source_guard(self.root) as evidence:
                yield evidence
            self.assertEqual(evidence['violations'], [])
            self.assertEqual(evidence['sqlite_targets'], [])
            self.assertEqual(violations, [])
        finally:
            active[0] = False
            READONLY_GUARD_CALLS += 1
            READONLY_SQLITE_ATTEMPTS += len(evidence['sqlite_targets'])
            READONLY_VIOLATIONS += len(violations) + len(evidence['violations'])

    def observation(self):
        # atime may change on reads; all other selected metadata must remain.
        result = self.observer.manifest(self.bundle)
        for directory, subdirs, files in os.walk(self.bundle, followlinks=False):
            for path in [Path(directory)] + [Path(directory) / name for name in subdirs + files]:
                info = path.lstat()
                result[('stat', str(path.relative_to(self.bundle)))] = (
                    info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
                    info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return result

    def inspect(self, **options):
        options.setdefault('bundle_stopped', True)
        before = self.observation()
        with self.readonly() as evidence:
            result = verifier.verify(self.bundle, **options)
        self.assertEqual(before, self.observation())
        for path, flags in evidence['source_opens']:
            self.assertTrue(flags & os.O_NOFOLLOW, path)
            if not flags & os.O_DIRECTORY:
                self.assertTrue(flags & os.O_NONBLOCK, path)
        self.assertNotIn(PRIVATE, json.dumps(result))
        self.assertNotIn(str(self.root), json.dumps(result))
        self.last_evidence = evidence
        self.assert_result(result)
        return result

    def assert_result(self, result, code=None, status=None):
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result['schema_version'], 'rag-snapshot-verify/1')
        self.assertEqual(result['limitations'], LIMITATIONS)
        for key in ('checked_files', 'checked_bytes'):
            self.assertIs(type(result[key]), int)
            self.assertGreaterEqual(result[key], 0)
        self.assertEqual(verifier.exit_code(result), {'consistent': 0, 'inconsistent': 1, 'unavailable': 2}[result['status']])
        if result['status'] == 'unavailable':
            self.assertEqual((result['capture_id'], result['expected_capture_id_matched'], result['manifest_sha256']), (None, None, None))
            self.assertEqual((result['checked_files'], result['checked_bytes']), (0, 0))
        if code is not None:
            self.assertEqual(result['code'], code, result)
        if status is not None:
            self.assertEqual(result['status'], status, result)

    def rejected(self, code, **options):
        result = self.inspect(**options)
        self.assert_result(result, code, 'unavailable')
        return result

    def test_real_capture_matches_empty_and_raw_byte_originals_without_sqlite_or_writes(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                self.fixture(empty=empty)
                result = self.inspect(expected_capture_id=self.manifest['capture_id'])
                self.assert_result(result, 'BUNDLE_CONSISTENT', 'consistent')
                self.assertTrue(result['expected_capture_id_matched'])
                self.assertEqual(result['capture_id'], self.manifest['capture_id'])
                self.assertEqual(result['manifest_sha256'], sha256(self.manifest_path.read_bytes()).hexdigest())
                self.assertEqual((result['checked_files'], result['checked_bytes']),
                                 (self.manifest['copied_files'], self.manifest['copied_bytes']))
                if not empty:
                    bad = os.fsdecode(b'bad-\xff-name.part')
                    self.assertTrue((self.bundle / 'documents/originals' / bad).exists())
                    self.assertIn(sha256(os.fsencode(bad)).hexdigest(),
                                  [item['name_ref'] for item in self.manifest['files'] if item['role'] == 'original'])

    def test_published_but_unconfirmed_capture_and_self_consistent_rewrite_do_not_authenticate_history(self):
        self.fixture(uncertain=True)
        self.assert_result(self.inspect(), 'BUNDLE_CONSISTENT', 'consistent')
        changed = b'changed opaque bytes; still not SQLite and no historical guarantee'
        (self.bundle / 'documents/knowledge.sqlite3').write_bytes(changed)
        item = next(item for item in self.manifest['files'] if item['role'] == 'knowledge')
        item.update(bytes=len(changed), sha256=sha256(changed).hexdigest())
        self.manifest['copied_bytes'] = sum(item['bytes'] for item in self.manifest['files'])
        self.manifest['sources'] = {role: {'path_ref': '0' * 64, 'device': 0, 'inode': 0} for role in ('documents', 'traces')}
        self.manifest['started_at'] = '2026-11-11T20:00:01Z'
        self.manifest['source_verified_at'] = '2026-11-11T20:00:00Z'  # Legal wall-clock rollback.
        self.save()
        result = self.inspect()
        self.assert_result(result, 'BUNDLE_CONSISTENT', 'consistent')
        self.assertIsNone(result['expected_capture_id_matched'])
        self.assertEqual(result['limitations'], LIMITATIONS)

    def test_expected_id_mismatch_rechecks_manifest_without_opening_artifact_bytes(self):
        result = self.inspect(expected_capture_id='0' * 32)
        self.assert_result(result, 'EXPECTED_CAPTURE_ID_MISMATCH', 'inconsistent')
        self.assertFalse(result['expected_capture_id_matched'])
        self.assertEqual(result['capture_id'], self.manifest['capture_id'])
        self.assertEqual((result['checked_files'], result['checked_bytes']), (0, 0))
        opened = [path.name for path, flags in self.last_evidence['source_opens'] if not flags & os.O_DIRECTORY]
        self.assertTrue(opened)
        self.assertEqual(set(opened), {'manifest.json'})

    def test_declaration_arguments_and_local_limit_values_fail_before_bundle_open(self):
        cases = [({'bundle_stopped': value}, 'BUNDLE_STOP_NOT_DECLARED') for value in (False, None, 1, 'true')]
        cases += [({'expected_capture_id': value}, 'INVALID_ARGUMENT') for value in ('A' * 32, '0' * 31, 1, PRIVATE)]
        cases += [({'limits': value}, 'INVALID_ARGUMENT') for value in
                  ({'unknown': 1}, {'db_bytes': True}, {'entries': 0}, {'json_depth': 17}, {'json_nodes': -1}, [])]
        for options, code in cases:
            with self.subTest(options=options):
                self.rejected(code, **options)
                self.assertEqual(self.last_evidence['source_opens'], [])
        for root in ('relative-' + PRIVATE, str(self.bundle) + '/..', str(self.bundle) + '\0'):
            with self.subTest(root=root), self.readonly() as evidence:
                result = verifier.verify(root, bundle_stopped=True)
            self.assert_result(result, 'INVALID_ARGUMENT', 'unavailable')
            self.assertEqual(evidence['source_opens'], [])

    def test_only_published_complete_manifest_is_eligible(self):
        raw = self.manifest_path.read_bytes()
        self.save({key: self.manifest[key] for key in ('schema_version', 'capture_id')} | {'status': 'incomplete'})
        self.rejected('MANIFEST_INCOMPLETE')
        self.manifest_path.unlink()
        self.rejected('MANIFEST_MISSING')
        candidate = self.bundle / '.manifest.next.json'
        candidate.write_bytes(raw)
        result = self.inspect()
        self.assertEqual(result['status'], 'unavailable')  # Missing marker + candidate: no precedence claim.
        self.assertIn(result['code'], ('MANIFEST_MISSING', 'CANDIDATE_MANIFEST_PRESENT'))
        self.manifest_path.write_bytes(raw)
        self.rejected('CANDIDATE_MANIFEST_PRESENT')

    def test_strict_json_rejects_duplicate_keys_nonfinite_float_bom_and_invalid_encoding(self):
        raw = json.dumps(self.manifest, sort_keys=True)
        # Keep each malformed JSON example independent from schema mutations.
        cases = [raw.replace('"status": "complete"', '"status": "complete", "status": "complete"'),
                 raw.replace('"device":', '"device": 0, "device":', 1)]
        cases.extend(raw.replace('"copied_files": ' + str(self.manifest['copied_files']), '"copied_files": ' + value)
                     for value in ('NaN', 'Infinity', '-Infinity', '1.0', '9' * 21))
        cases.extend(('\ufeff' + raw, '{', raw + ' trailing'))
        for index, value in enumerate(cases):
            with self.subTest(index=index):
                self.manifest_path.write_bytes(value.encode())
                self.rejected('MANIFEST_INVALID')
        self.manifest_path.write_bytes(b'\xff')
        self.rejected('MANIFEST_INVALID')

    def test_complete_schema_is_exact_and_disallows_upgraded_claims_or_ambiguous_types(self):
        mutations = [lambda m: m.update(extra=PRIVATE), lambda m: m.pop('sources'),
                     lambda m: m.update(capture_id='A' * 32), lambda m: m.update(copied_files=True),
                     lambda m: m.update(copied_bytes=-1), lambda m: m['limits'].update(db_bytes=True),
                     lambda m: m['assumptions'].update(all_sqlite_connections_closed=1),
                     lambda m: m['limitations'].update(restore_safety='verified'),
                     lambda m: m['sources']['documents'].update(inode=True),
                     lambda m: m['sources']['traces'].update(path_ref='g' * 64),
                     lambda m: m['sources']['documents'].update(inode=2**64),
                     lambda m: m.update(started_at='2026-02-30T00:00:00Z'),
                     lambda m: m.update(source_verified_at='2026-11-11T00:00:00+00:00'),
                     lambda m: m['files'][0].update(extra=PRIVATE)]
        baseline_json = json.dumps(self.manifest)
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                value = json.loads(baseline_json)
                mutate(value)
                self.save(value)
                self.rejected('MANIFEST_INVALID')
        for key, value in (('schema_version', 'rag-snapshot-capture-manifest/99'), ('method', 'other-method')):
            modified = json.loads(baseline_json)
            modified[key] = value
            self.save(modified)
            self.rejected('MANIFEST_SCHEMA_UNSUPPORTED')

    def test_manifest_record_refs_order_totals_and_declared_limits_are_validated(self):
        def wrong_fixed(m):
            next(item for item in m['files'] if item['role'] == 'knowledge')['name_ref'] = '0' * 64

        def duplicate(m):
            m['files'].append(dict(next(item for item in m['files'] if item['role'] == 'original')))
            m['files'].sort(key=lambda item: (item['role'], item['name_ref']))
            m['copied_files'] = len(m['files'])
            m['copied_bytes'] = sum(item['bytes'] for item in m['files'])

        def missing_fixed(m):
            m['files'] = [item for item in m['files'] if item['role'] != 'trace']
            m['copied_files'] = len(m['files'])
            m['copied_bytes'] = sum(item['bytes'] for item in m['files'])

        mutations = [wrong_fixed, duplicate, missing_fixed, lambda m: m['files'].reverse(),
                     lambda m: m['files'][0].update(role='unknown'), lambda m: m['files'][0].update(bytes=True),
                     lambda m: m['files'][0].update(sha256='G' * 64), lambda m: m.update(copied_files=999),
                     lambda m: m.update(copied_bytes=m['copied_bytes'] + 1),
                     lambda m: m['limits'].update(db_bytes=1), lambda m: m['limits'].update(original_bytes=1),
                     lambda m: m['limits'].update(entries=2), lambda m: m['limits'].update(manifest_bytes=1)]
        baseline_json = json.dumps(self.manifest)
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                value = json.loads(baseline_json)
                mutate(value)
                self.save(value)
                self.rejected('MANIFEST_INVALID')

    def test_local_budgets_enforce_actual_scope_without_rejecting_larger_declared_caps(self):
        max_db = max(item['bytes'] for item in self.manifest['files'] if item['role'] != 'original')
        originals = sum(item['bytes'] for item in self.manifest['files'] if item['role'] == 'original')
        raw_size = self.manifest_path.stat().st_size
        result = self.inspect(limits={'db_bytes': max_db, 'original_bytes': originals, 'entries': 3, 'manifest_bytes': raw_size})
        self.assert_result(result, 'BUNDLE_CONSISTENT', 'consistent')
        for limits in ({'db_bytes': max_db - 1}, {'original_bytes': originals - 1}, {'entries': 2},
                       {'manifest_bytes': raw_size - 1}, {'json_depth': 1}, {'json_nodes': 1}):
            with self.subTest(limits=limits):
                self.rejected('VERIFICATION_LIMIT_EXCEEDED', limits=limits)

    def test_changed_bytes_sizes_missing_and_extra_entries_have_stable_mismatch_results(self):
        for mutation, code in (
                ('hash', 'FILE_HASH_MISMATCH'), ('size', 'FILE_SIZE_MISMATCH'),
                ('missing_original', 'FILE_SET_MISMATCH'), ('extra_original', 'FILE_SET_MISMATCH'),
                ('renamed_original', 'FILE_SET_MISMATCH'), ('missing_database', 'BUNDLE_LAYOUT_MISMATCH'),
                ('extra_root', 'BUNDLE_LAYOUT_MISMATCH')):
            with self.subTest(mutation=mutation):
                self.fixture()
                database = self.bundle / 'documents/knowledge.sqlite3'
                original = self.bundle / 'documents/originals' / (PRIVATE + '.pdf')
                if mutation == 'hash':
                    data = database.read_bytes()
                    database.write_bytes(b'X' + data[1:])
                elif mutation == 'size':
                    database.write_bytes(database.read_bytes() + b'X')
                elif mutation == 'missing_original':
                    original.unlink()
                elif mutation == 'extra_original':
                    (original.parent / 'extra').write_bytes(b'X')
                elif mutation == 'renamed_original':
                    original.rename(original.with_name('renamed'))
                elif mutation == 'missing_database':
                    database.unlink()
                else:
                    (self.bundle / 'extra').write_bytes(b'X')
                self.assert_result(self.inspect(), code, 'inconsistent')

    def test_unsafe_types_links_and_sidecars_are_refused_without_following_or_blocking(self):
        for kind in ('manifest_symlink', 'manifest_hardlink', 'manifest_fifo', 'database_symlink',
                     'original_hardlink', 'original_fifo', 'original_directory', 'ancestor_symlink'):
            with self.subTest(kind=kind):
                self.fixture()
                target = self.manifest_path if kind.startswith('manifest') else (
                    self.bundle / 'documents/knowledge.sqlite3' if kind == 'database_symlink'
                    else self.bundle / 'documents/originals' / (PRIVATE + '.pdf'))
                peer = self.bundle.parent / 'peer'
                if kind == 'ancestor_symlink':
                    actual = self.bundle.parent / 'actual'
                    self.bundle.rename(actual)
                    self.bundle.symlink_to(actual, target_is_directory=True)
                elif kind.endswith('hardlink'):
                    os.link(target, peer)
                else:
                    payload = target.read_bytes()
                    target.unlink()
                    if kind.endswith('symlink'):
                        peer.write_bytes(payload)
                        target.symlink_to(peer)
                    elif kind.endswith('fifo'):
                        os.mkfifo(target)
                    else:
                        target.mkdir()
                self.rejected('BUNDLE_PATH_UNSUPPORTED')
        for relative in ('documents/knowledge.sqlite3-wal', 'documents/jobs.sqlite3-unfamiliar', 'traces/query-traces.sqlite3-shm'):
            self.fixture()
            (self.bundle / relative).write_bytes(b'')
            self.rejected('SQLITE_SIDECARS_UNSUPPORTED')

    def test_observed_identity_namespace_and_manifest_changes_clear_all_derived_evidence(self):
        for event, kind in (('before_final_verification', 'replace_file'),
                            ('before_final_verification', 'replace_root'),
                            ('after_manifest_validated', 'manifest'),
                            ('before_final_verification', 'extra')):
            with self.subTest(event=event, kind=kind):
                self.fixture()
                calls = []

                def change(name):
                    if name != event or calls:
                        return
                    calls.append(name)
                    if kind == 'replace_file':
                        path = self.bundle / 'documents/knowledge.sqlite3'
                        replacement = self.bundle.parent / 'replacement'
                        replacement.write_bytes(path.read_bytes())
                        replacement.replace(path)
                    elif kind == 'replace_root':
                        replacement = self.bundle.parent / 'replacement'
                        shutil.copytree(self.bundle, replacement)
                        self.bundle.rename(self.bundle.parent / 'prior-bundle')
                        replacement.rename(self.bundle)
                    elif kind == 'manifest':
                        self.manifest_path.write_bytes(self.manifest_path.read_bytes() + b' ')
                    else:
                        (self.bundle / 'extra').write_bytes(b'X')

                # Deliberate test-side mutation is outside the read-only guard.
                with patch.object(verifier, '_checkpoint', side_effect=change):
                    result = verifier.verify(self.bundle, bundle_stopped=True)
                self.assertEqual(calls, [event])
                self.assert_result(result, 'BUNDLE_CHANGED_DURING_VERIFY', 'unavailable')

    def test_regular_to_fifo_replacement_is_nonblocking_and_never_a_consistent_result(self):
        original_open = os.open
        observed = []

        def changed_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == 'knowledge.sqlite3' and dir_fd is not None and not observed:
                observed.append(flags)
                if not flags & os.O_NONBLOCK:
                    raise AssertionError('Unsafe blocking open avoided by fixture')
                os.unlink(path, dir_fd=dir_fd)
                os.mkfifo(path, dir_fd=dir_fd)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(verifier.os, 'open', side_effect=changed_open):
            result = verifier.verify(self.bundle, bundle_stopped=True)
        self.assertEqual(len(observed), 1)
        self.assertTrue(observed[0] & os.O_NONBLOCK)
        self.assertTrue(observed[0] & os.O_NOFOLLOW)
        self.assert_result(result, 'BUNDLE_CHANGED_DURING_VERIFY', 'unavailable')

    def test_read_close_and_interruption_failures_are_private_and_clear_partial_counts(self):
        original_read, original_close = os.read, os.close
        for kind, code in (('read', 'BUNDLE_READ_FAILED'), ('close', 'BUNDLE_READ_FAILED'),
                           ('interrupt', 'VERIFICATION_INTERRUPTED'), ('system_exit', 'VERIFICATION_INTERRUPTED'),
                           ('unexpected', 'VERIFICATION_FAILED')):
            with self.subTest(kind=kind):
                hits = []

                def read(fd, count):
                    if os.readlink('/proc/self/fd/' + str(fd)).endswith('/knowledge.sqlite3'):
                        hits.append('read')
                        raise OSError(PRIVATE)
                    return original_read(fd, count)

                def close(fd):
                    selected = os.readlink('/proc/self/fd/' + str(fd)).endswith('/knowledge.sqlite3') and not hits
                    original_close(fd)
                    if selected:
                        hits.append('close')
                        raise OSError(PRIVATE)

                def interrupt(name):
                    if name == 'before_final_verification':
                        hits.append(kind)
                        raise {'interrupt': KeyboardInterrupt, 'system_exit': SystemExit, 'unexpected': RuntimeError}[kind](PRIVATE)

                target, replacement = ('read', read) if kind == 'read' else ('close', close) if kind == 'close' else ('_checkpoint', interrupt)
                module = verifier.os if kind in ('read', 'close') else verifier
                with patch.object(module, target, side_effect=replacement):
                    self.rejected(code)
                self.assertTrue(hits)

    def test_actual_main_parsing_and_private_fixed_results(self):
        normal = ['--bundle-root', str(self.bundle), '--bundle-stopped']
        cases = [(normal, 0, 'BUNDLE_CONSISTENT'), ([], 2, 'INVALID_ARGUMENT'),
                 (normal + ['--unknown-' + PRIVATE], 2, 'INVALID_ARGUMENT'),
                 (normal + ['--expected-capture-id', PRIVATE], 2, 'INVALID_ARGUMENT'),
                 (['--bundle-root', str(self.bundle)], 2, 'BUNDLE_STOP_NOT_DECLARED')]
        for arguments, expected_exit, code in cases:
            with self.subTest(code=code):
                output, errors = io.StringIO(), io.StringIO()
                with self.readonly(), redirect_stdout(output), redirect_stderr(errors):
                    actual = verifier.main(arguments)
                self.assertEqual(actual, expected_exit)
                self.assertEqual(errors.getvalue(), '')
                self.assertLess(len(output.getvalue().encode()), 4096)
                self.assertNotIn(PRIVATE, output.getvalue())
                self.assertNotIn(str(self.root), output.getvalue())
                self.assert_result(json.loads(output.getvalue()), code)

    def test_real_cli_child_has_no_write_sqlite_or_network_attempts_and_exits(self):
        global CHILD_COUNT
        nonce = uuid4().hex
        (self.root / '.verify-probe').write_text(nonce)
        before = self.observation()
        self.child = {'attempted': False, 'process': None, 'pidfd': None, 'nonce': nonce}
        CHILD_COUNT += 1
        self.child['attempted'] = True
        process = subprocess.Popen([sys.executable, '-B', '-u', str(PROBE), str(self.root), str(self.bundle), nonce],
                                   cwd=PROBE.parents[1], env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, bufsize=0)
        self.child['process'] = process
        self.child['pidfd'] = os.pidfd_open(process.pid)
        outputs = {'stdout': bytearray(), 'stderr': bytearray()}
        with selectors.DefaultSelector() as selector:
            for stream, name in ((process.stdout, 'stdout'), (process.stderr, 'stderr')):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            deadline = time.monotonic() + 20
            while process.poll() is None or selector.get_map():
                if time.monotonic() >= deadline:
                    raise RuntimeError('Verifier child deadline exceeded')
                for key, _ in selector.select(.1):
                    data = os.read(key.fileobj.fileno(), 4096)
                    if not data:
                        selector.unregister(key.fileobj)
                    else:
                        outputs[key.data].extend(data)
                        if len(outputs[key.data]) > 16384:
                            raise RuntimeError('Verifier child output bound exceeded')
        self.assertEqual(process.wait(timeout=1), 0)
        self.assertEqual(outputs['stderr'], b'')
        self.assertNotIn(PRIVATE.encode(), outputs['stdout'])
        self.assert_result(json.loads(outputs['stdout']), 'BUNDLE_CONSISTENT', 'consistent')
        guard = json.loads((self.root / 'guard.json').read_text())
        self.assertEqual((guard['network_attempts'], guard['source_violations'], guard['sqlite_attempts']), (0, 0, 0))
        self.assertEqual(before, self.observation())
