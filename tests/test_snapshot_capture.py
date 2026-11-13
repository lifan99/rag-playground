"""Independent stopped-source capture contracts; synthetic files, no service."""
from contextlib import closing, redirect_stdout
import errno
import fcntl
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid4, uuid5

from evaluation import snapshot_capture as capture
from evaluation import recovery_audit
from rag_app.documents.records import Store
from rag_app.jobs import JobQueue, work
from rag_app.tracing import QueryTrace, TraceArchive
from tests import test_recovery_audit as baseline
from tests.fixtures import pdf_bytes

PRIVATE = 'PRIVATE_CAPTURE_SENTINEL_864279'
PROBE = Path(__file__).with_name('snapshot_capture_probe.py')
RESULT_KEYS = {'schema_version', 'capture_id', 'status', 'code', 'destination_created', 'copied_files', 'copied_bytes'}
CHILD_SUMMARIES = []
CHILD_PROBES = []


def retain(root):
    marker = Path(tempfile.gettempdir()) / '.retain-for-inspection'
    encoded = (json.dumps({'version': 1, 'code': 'SNAPSHOT_CAPTURE_FIXTURE_RETAINED', 'fixture': str(root)}) + '\n').encode()
    try:
        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return
    try:
        if len(encoded) > 8192:
            raise RuntimeError('Bounded capture retention marker exceeded')
        with os.fdopen(descriptor, 'wb', closefd=False) as output:
            output.write(encoded)
            output.flush()
    finally:
        os.close(descriptor)


class OwnedProbe:
    """Exact owned child, bounded output, no numeric-PID signal fallback."""
    def __init__(self, root, mode, source, traces, destination, checkpoint=None):
        self.root, self.mode, self.nonce = root, mode, uuid4().hex
        self.process, self.pidfd, self.launch_attempted = None, None, False
        self.selector = selectors.DefaultSelector()
        self.output, self.errors = bytearray(), bytearray()
        self.frames, self.sequence = [], 0
        (root / ('.capture-probe-' + self.nonce)).write_text(self.nonce)
        (root / ('probe-config-' + self.nonce + '.json')).write_text(json.dumps({
            'source_root': str(source), 'trace_root': str(traces), 'destination': str(destination), 'checkpoint': checkpoint}))
        CHILD_PROBES.append(self)

    def start(self):
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', TMPDIR=str(Path(tempfile.gettempdir())))
        self.launch_attempted = True
        self.process = subprocess.Popen([sys.executable, '-B', '-u', str(PROBE), self.mode, str(self.root), self.nonce],
                                        cwd=PROBE.parents[1], env=environment, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, bufsize=0)
        self.pidfd = os.pidfd_open(self.process.pid)
        for stream, name in ((self.process.stdout, 'stdout'), (self.process.stderr, 'stderr')):
            os.set_blocking(stream.fileno(), False)
            self.selector.register(stream, selectors.EVENT_READ, name)
        return self

    def read(self, timeout):
        for key, _ in self.selector.select(timeout):
            data = os.read(key.fileobj.fileno(), 4096)
            if not data:
                self.selector.unregister(key.fileobj)
                continue
            buffer = self.output if key.data == 'stdout' else self.errors
            buffer.extend(data)
            if len(buffer) > 65536:
                raise RuntimeError('Capture child output exceeded bound')

    def event(self, expected, timeout=12):
        until = time.monotonic() + timeout
        while b'\n' not in self.output:
            if time.monotonic() >= until or not self.selector.get_map():
                raise RuntimeError('Capture child did not reach expected fixed event')
            self.read(min(.2, max(0, until - time.monotonic())))
        raw, _, remainder = self.output.partition(b'\n')
        self.output[:] = remainder
        frame = json.loads(raw)
        if (frame.get('version'), frame.get('nonce'), frame.get('mode'), frame.get('event')) != (1, self.nonce, self.mode, expected):
            raise RuntimeError('Capture child event identity mismatch')
        self.frames.append(frame)
        if frame['network_attempts'] or frame['source_violations']:
            raise AssertionError('Capture child guard violation')
        return frame

    def command(self, command):
        self.sequence += 1
        frame = (json.dumps({'nonce': self.nonce, 'seq': self.sequence, 'command': command}) + '\n').encode()
        descriptor = self.process.stdin.fileno()
        os.set_blocking(descriptor, False)
        until = time.monotonic() + 5
        with selectors.DefaultSelector() as writable:
            writable.register(descriptor, selectors.EVENT_WRITE)
            while frame:
                remaining = until - time.monotonic()
                if remaining <= 0 or not writable.select(remaining):
                    raise RuntimeError('Capture child command deadline expired')
                try:
                    frame = frame[os.write(descriptor, frame):]
                except BlockingIOError:
                    pass

    def finish(self, timeout=12):
        until = time.monotonic() + timeout
        while self.process.poll() is None or self.selector.get_map():
            if time.monotonic() >= until:
                raise RuntimeError('Capture child completion not confirmed')
            self.read(.05)
        return self.process.wait(timeout=1)

    def kill(self):
        if self.process is None or self.pidfd is None:
            raise RuntimeError('Capture child identity is not pinned')
        if self.process.poll() is None:
            try:
                signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return self.finish(8)

    def close(self):
        confirmed = False
        try:
            if self.process is None:
                if self.launch_attempted:
                    raise RuntimeError('Capture child launch result unknown')
                confirmed = True
            else:
                if self.process.poll() is None:
                    if self.pidfd is not None:
                        self.kill()
                    else:
                        # No unpinned PID fallback. The child's fixed watchdog
                        # may establish exit; otherwise preserve its fixture.
                        self.process.wait(timeout=35)
                self.process.wait(timeout=1)
                confirmed = True
        finally:
            try:
                guard = self.root / ('probe-guard-' + self.nonce + '.json')
                report = json.loads(guard.read_text()) if guard.exists() else None
                if report is not None and (report.get('version'), report.get('nonce'), report.get('mode'), report.get('exit_code')) != (
                        1, self.nonce, self.mode, self.process.poll() if self.process is not None else None):
                    raise RuntimeError('Capture child guard receipt identity mismatch')
                checkpoint = next((frame for frame in reversed(self.frames) if frame['event'].startswith('checkpoint:')), None)
                counts = report or checkpoint
                summary = {'mode': self.mode, 'nonce': self.nonce, 'exit_confirmed': confirmed,
                           'returncode': self.process.poll() if self.process is not None else None,
                           'guard_evidence': 'normal_exit' if report else 'blocked_checkpoint' if checkpoint else 'unknown',
                           'network_attempts': counts.get('network_attempts') if counts else None,
                           'source_violations': counts.get('source_violations') if counts else None}
                CHILD_SUMMARIES.append(summary)
                print('SNAPSHOT_CAPTURE_CHILD_SUMMARY ' + json.dumps(summary, sort_keys=True), flush=True)
            finally:
                if confirmed:
                    if self.process is not None:
                        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                            stream.close()
                    self.selector.close()
                    if self.pidfd is not None:
                        os.close(self.pidfd)
                        self.pidfd = None


class SnapshotCaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rag-capture-tests-'))
        info = self.root.lstat()
        self.identity = info.st_dev, info.st_ino
        self.probes, self.sequence = [], 0
        self.addCleanup(self.cleanup)
        self.observer = baseline.RecoveryAuditTests('runTest')
        self.fixture()

    def cleanup(self):
        try:
            errors = []
            for probe in self.probes:
                try:
                    probe.close()
                except BaseException as error:
                    errors.append(type(error).__name__)
            if errors:
                raise RuntimeError('Capture child cleanup unresolved: ' + ','.join(errors))
            current = self.root.lstat()
            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != self.identity:
                raise RuntimeError('Capture fixture identity changed')
            temporary = Path(tempfile.gettempdir()).resolve(strict=True)
            if self.root == temporary or not self.root.resolve(strict=True).is_relative_to(temporary):
                raise RuntimeError('Capture fixture is not an owned temporary descendant')
            shutil.rmtree(self.root)
        except BaseException:
            retain(self.root)
            raise

    def fixture(self, layout='external'):
        self.sequence += 1
        case = self.root / ('case-' + str(self.sequence))
        case.mkdir()
        self.source = case / ('documents-' + PRIVATE)
        self.source.mkdir()
        self.originals = self.source / 'originals'
        self.originals.mkdir()
        self.traces = self.source if layout == 'same' else self.source / 'traces' if layout == 'nested' else case / ('traces-' + PRIVATE)
        self.traces.mkdir(exist_ok=True)
        self.destination = case / 'bundle'
        (self.source / '.local-service.lock').write_bytes(b'unchanged-lock-content')
        (self.source / 'knowledge.sqlite3').write_bytes((PRIVATE.encode() + b' knowledge\x00') * 257)
        (self.source / 'jobs.sqlite3').write_bytes(b'jobs ' + PRIVATE.encode())
        (self.traces / 'query-traces.sqlite3').write_bytes(b'traces ' + PRIVATE.encode())
        (self.originals / (PRIVATE + '.pdf')).write_bytes(b'original ' + PRIVATE.encode())
        (self.originals / 'residual.part').write_bytes(b'incomplete-original')
        (self.originals / 'unexpected.bin').write_bytes(b'\x00\x01inventory')
        (self.source / 'unrelated-credential').write_bytes(PRIVATE.encode())

    def launch(self, mode, checkpoint=None):
        probe = OwnedProbe(self.root, mode, self.source, self.traces, self.destination, checkpoint)
        self.probes.append(probe)
        return probe.start()

    def result(self, *, guarded=True, **options):
        options.setdefault('all_connections_closed', True)
        if guarded:
            before = self.observer.manifest(self.source, self.traces)
            with self.observer.source_guard(self.source, self.traces) as evidence:
                result = capture.capture(self.source, self.traces, self.destination, **options)
            self.assertEqual(evidence['violations'], [])
            self.assertEqual(evidence['sqlite_targets'], [])
            self.assertEqual(before, self.observer.manifest(self.source, self.traces))
            for _path, flags in evidence['source_opens']:
                self.assertTrue(flags & os.O_NOFOLLOW)
                if not flags & os.O_DIRECTORY:
                    self.assertTrue(flags & os.O_NONBLOCK)
        else:
            result = capture.capture(self.source, self.traces, self.destination, **options)
        self.assert_result_schema(result)
        return result

    def assert_result_schema(self, result):
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result['schema_version'], 'rag-snapshot-capture-result/1')
        self.assertNotIn(PRIVATE, json.dumps(result))
        for key in ('copied_files', 'copied_bytes'):
            self.assertIs(type(result[key]), int)
            self.assertGreaterEqual(result[key], 0)
        if result['capture_id'] is not None:
            self.assertRegex(result['capture_id'], r'^[0-9a-f]{32}$')

    def rejected(self, code, **options):
        result = self.result(**options)
        self.assertEqual((result['status'], result['code'], capture.exit_code(result)), ('refused', code, 2), result)
        self.assertFalse(result['destination_created'])
        self.assertFalse(os.path.lexists(self.destination))
        return result

    def incomplete(self, result, code):
        self.assertEqual((result['status'], result['code'], capture.exit_code(result)), ('incomplete', code, 2), result)
        self.assertTrue(result['destination_created'])
        manifest = self.destination / 'manifest.json'
        if manifest.exists():
            try:
                value = json.loads(manifest.read_text())
            except (ValueError, UnicodeError):
                return
            self.assertEqual(value['status'], 'incomplete')
            self.assertEqual(value['capture_id'], result['capture_id'])

    def files(self):
        return [('knowledge', self.source / 'knowledge.sqlite3', Path('documents/knowledge.sqlite3')),
                ('jobs', self.source / 'jobs.sqlite3', Path('documents/jobs.sqlite3')),
                ('trace', self.traces / 'query-traces.sqlite3', Path('traces/query-traces.sqlite3'))] + [
                    ('original', path, Path('documents/originals') / path.name) for path in self.originals.iterdir()]

    def assert_complete(self, result):
        self.assertEqual((result['status'], result['code'], capture.exit_code(result)), ('complete', 'CAPTURE_COMPLETE', 0), result)
        self.assertTrue(result['destination_created'])
        manifest = json.loads((self.destination / 'manifest.json').read_text())
        self.assertEqual(set(manifest), {'schema_version', 'capture_id', 'status', 'started_at', 'source_verified_at',
                         'method', 'limits', 'assumptions', 'limitations', 'sources', 'files', 'copied_files', 'copied_bytes'})
        self.assertEqual(manifest['schema_version'], 'rag-snapshot-capture-manifest/1')
        self.assertEqual(manifest['capture_id'], result['capture_id'])
        self.assertEqual(manifest['status'], 'complete')
        expected = []
        for role, source, relative in self.files():
            data = source.read_bytes()
            self.assertEqual((self.destination / relative).read_bytes(), data)
            expected.append({'role': role, 'name_ref': sha256(os.fsencode(source.name)).hexdigest(),
                             'bytes': len(data), 'sha256': sha256(data).hexdigest()})
        expected.sort(key=lambda item: (item['role'], item['name_ref']))
        self.assertEqual(manifest['files'], expected)
        self.assertEqual((manifest['copied_files'], manifest['copied_bytes']),
                         (len(expected), sum(item['bytes'] for item in expected)))
        self.assertEqual((result['copied_files'], result['copied_bytes']),
                         (manifest['copied_files'], manifest['copied_bytes']))
        self.assertEqual(manifest['method'], 'stopped-standalone-byte-copy/1')
        self.assertEqual(manifest['assumptions'], {'all_sqlite_connections_closed': True,
                         'stable_namespaces_declared': True, 'cooperating_lock_only': True})
        self.assertEqual(manifest['limitations'], {'latest_deletion_facts': 'unverified',
                         'common_historical_epoch': 'unverified', 'source_authenticity': 'unverified',
                         'standalone_image_provenance': 'unverified', 'restore_safety': 'unverified',
                         'power_loss_durability': 'not_tested'})
        for role, source in [('documents', self.source), ('traces', self.traces)]:
            info = source.stat()
            self.assertEqual(manifest['sources'][role], {'path_ref': sha256(os.fsencode(os.path.abspath(source))).hexdigest(),
                                                        'device': info.st_dev, 'inode': info.st_ino})
        self.assertTrue(manifest['started_at'].endswith('Z'))
        self.assertTrue(manifest['source_verified_at'].endswith('Z'))
        self.assertNotIn(PRIVATE, json.dumps(manifest))
        self.assertFalse((self.destination / 'documents/.local-service.lock').exists())
        self.assertFalse((self.destination / 'documents/unrelated-credential').exists())
        for directory, subdirs, files in os.walk(self.destination):
            self.assertEqual(stat.S_IMODE(Path(directory).stat().st_mode) & 0o077, 0)
            for filename in files:
                self.assertEqual(stat.S_IMODE((Path(directory) / filename).stat().st_mode) & 0o077, 0)
        return manifest

    def test_explicit_external_nested_and_identical_trace_roots_copy_exact_bytes(self):
        for layout in ('external', 'nested', 'same'):
            with self.subTest(layout=layout):
                self.fixture(layout)
                self.assert_complete(self.result())

    def test_empty_original_inventory_is_supported(self):
        for path in self.originals.iterdir():
            path.unlink()
        manifest = self.assert_complete(self.result())
        self.assertEqual(manifest['copied_files'], 3)

    def test_quiescence_requires_literal_true_without_creating_destination(self):
        for declaration in (False, None, 1, 'true'):
            with self.subTest(declaration=declaration):
                self.rejected('QUIESCENCE_NOT_DECLARED', all_connections_closed=declaration)

    def test_invalid_limits_and_relative_inputs_are_refused(self):
        for limits in ({'unknown': 1}, {'db_bytes': True}, {'db_bytes': 0}, {'entries': -1},
                       {'manifest_bytes': 4194305}, {'original_bytes': 1.5}, []):
            with self.subTest(limits=limits):
                self.rejected('INVALID_ARGUMENT', limits=limits)
        for index in range(3):
            arguments = [self.source, self.traces, self.destination]
            arguments[index] = 'relative-' + PRIVATE
            result = capture.capture(*arguments, all_connections_closed=True)
            self.assertEqual((result['status'], result['code']), ('refused', 'INVALID_ARGUMENT'))
            self.assertFalse(self.destination.exists())

    def test_missing_inputs_and_lock_never_initialize_or_create_source_files(self):
        for name, code in [('knowledge.sqlite3', 'SOURCE_MISSING'), ('jobs.sqlite3', 'SOURCE_MISSING'),
                           ('.local-service.lock', 'LOCK_MISSING')]:
            with self.subTest(name=name):
                self.fixture()
                (self.source / name).unlink()
                self.rejected(code)
                self.assertFalse((self.source / name).exists())
        self.fixture()
        (self.traces / 'query-traces.sqlite3').unlink()
        self.rejected('SOURCE_MISSING')
        self.fixture()
        for path in self.originals.iterdir():
            path.unlink()
        self.originals.rmdir()
        self.rejected('SOURCE_MISSING')

    def test_existing_lock_symlink_hardlink_and_directory_are_not_acquired_or_rewritten(self):
        for kind in ('symlink', 'hardlink', 'directory'):
            with self.subTest(kind=kind):
                self.fixture()
                lock = self.source / '.local-service.lock'
                if kind == 'hardlink':
                    os.link(lock, self.source.parent / 'lock-peer')
                else:
                    lock.unlink()
                    if kind == 'directory':
                        lock.mkdir()
                    else:
                        peer = self.source.parent / 'lock-peer'
                        peer.write_bytes(b'unchanged peer')
                        lock.symlink_to(peer)
                self.rejected('LOCK_UNSUPPORTED')

    def test_sidecar_prefix_is_refused_even_empty_unfamiliar_or_symlinked(self):
        for role in ('knowledge', 'jobs', 'trace'):
            for suffix in ('-wal', '-shm', '-journal', '-mj-fixed', '-unexpected'):
                with self.subTest(role=role, suffix=suffix):
                    self.fixture()
                    directory, name = (self.traces, 'query-traces.sqlite3') if role == 'trace' else (self.source, role + '.sqlite3')
                    (directory / (name + suffix)).touch()
                    self.rejected('SQLITE_SIDECARS_UNSUPPORTED')
        self.fixture()
        (self.source / 'knowledge.sqlite3-wal').symlink_to(self.root / 'absent')
        self.rejected('SQLITE_SIDECARS_UNSUPPORTED')

    def test_wal_only_commits_are_not_silently_captured_from_main_file(self):
        (self.source / 'knowledge.sqlite3').unlink()
        connection = sqlite3.connect(self.source / 'knowledge.sqlite3')
        try:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('CREATE TABLE private_data(value TEXT)')
            connection.execute('INSERT INTO private_data VALUES(?)', (PRIVATE,))
            connection.commit()
            self.assertTrue((self.source / 'knowledge.sqlite3-wal').exists())
            self.rejected('SQLITE_SIDECARS_UNSUPPORTED')
        finally:
            connection.close()

    def test_hardlinks_symlinks_nested_originals_and_duplicate_resource_roles_refuse(self):
        for kind in ('hardlink', 'symlink', 'directory'):
            with self.subTest(kind=kind):
                self.fixture()
                target = self.originals / 'unsafe'
                if kind == 'hardlink':
                    os.link(self.originals / 'unexpected.bin', target)
                elif kind == 'symlink':
                    target.symlink_to(self.originals / 'unexpected.bin')
                else:
                    target.mkdir()
                self.rejected('SOURCE_PATH_UNSUPPORTED')
        self.fixture()
        (self.originals / 'query-traces.sqlite3').write_bytes(b'duplicate selected role')
        self.traces = self.originals
        self.rejected('SOURCE_PATH_UNSUPPORTED')

    def test_existing_target_and_unsafe_parent_are_not_overwritten(self):
        for kind in ('directory', 'file', 'dangling_symlink'):
            with self.subTest(kind=kind):
                self.fixture()
                if kind == 'directory':
                    self.destination.mkdir()
                    (self.destination / 'keep').write_text(PRIVATE)
                elif kind == 'file':
                    self.destination.write_text(PRIVATE)
                else:
                    self.destination.symlink_to(self.root / 'missing')
                before = self.observer.manifest(self.destination.parent)
                result = self.result()
                self.assertEqual((result['status'], result['code']), ('refused', 'DESTINATION_EXISTS'))
                self.assertEqual(before, self.observer.manifest(self.destination.parent))
        self.fixture()
        self.destination = self.destination.parent / 'missing-parent' / 'bundle'
        self.rejected('DESTINATION_PARENT_UNSUPPORTED')

    def test_source_symlink_and_destination_overlap_cannot_redirect_output(self):
        alias = self.source.parent / 'source-alias'
        alias.symlink_to(self.source, target_is_directory=True)
        result = capture.capture(alias, self.traces, self.destination, all_connections_closed=True)
        self.assertEqual((result['status'], result['code']), ('refused', 'SOURCE_PATH_UNSUPPORTED'))
        self.assertFalse(self.destination.exists())
        for parent in (self.source, self.traces):
            with self.subTest(parent=parent):
                self.destination = parent / 'forbidden-output'
                self.rejected('DESTINATION_OVERLAP')
        self.destination = self.source / 'originals' / '..' / 'forbidden-output'
        self.rejected('INVALID_ARGUMENT')

    def test_budgets_refuse_oversize_inputs_and_leave_large_manifest_incomplete(self):
        for key, code in [('db_bytes', 'DATABASE_LIMIT_EXCEEDED'), ('original_bytes', 'ORIGINAL_BYTES_LIMIT_EXCEEDED'),
                          ('entries', 'ENTRY_LIMIT_EXCEEDED')]:
            with self.subTest(key=key):
                self.rejected(code, limits={key: 1})
        result = self.result(limits={'manifest_bytes': 512})
        self.incomplete(result, 'MANIFEST_LIMIT_EXCEEDED')

    def test_surrogateescaped_paths_and_original_names_have_hashed_private_references(self):
        renamed = self.source.with_name(os.fsdecode(b'documents-\xfe-' + PRIVATE.encode()))
        self.source.rename(renamed)
        self.source, self.originals = renamed, renamed / 'originals'
        bad_name = os.fsdecode(b'original-\xff-' + PRIVATE.encode() + b'.pdf')
        (self.originals / bad_name).write_bytes(b'bad-name bytes ' + PRIVATE.encode())
        manifest = self.assert_complete(self.result())
        self.assertIn(sha256(os.fsencode(bad_name)).hexdigest(), {item['name_ref'] for item in manifest['files']})
        self.assertEqual((self.destination / 'documents/originals' / bad_name).read_bytes(), (self.originals / bad_name).read_bytes())

    def test_checkpoint_contract_and_copy_order_do_not_extend_past_verification(self):
        events = []
        with patch.object(capture, '_checkpoint', side_effect=events.append):
            self.assert_complete(self.result())
        self.assertEqual(events, ['after_lock_acquired', 'after_initial_manifest', 'after_knowledge_copy', 'after_jobs_copy',
                                 *(['after_original_copy'] * 3), 'after_originals_copy', 'after_trace_copy', 'before_final_verification'])

    def test_opened_descriptor_is_validated_again_after_path_inspection(self):
        fifo = self.root / 'owned-substitution-fifo'
        os.mkfifo(fifo)
        original = os.open
        replaced = []
        def substituted(path, flags, mode=0o777, *, dir_fd=None):
            if os.fsdecode(path) == 'knowledge.sqlite3' and not replaced and not flags & os.O_CREAT:
                replaced.append(True)
                return original(fifo, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            return original(path, flags, mode, dir_fd=dir_fd)
        with patch.object(capture.os, 'open', side_effect=substituted):
            result = self.result()
        self.assertEqual(replaced, [True])
        self.assertEqual(result['status'], 'incomplete', result)
        self.assertEqual(result['code'], 'SOURCE_CHANGED_DURING_CAPTURE')
        self.assertEqual(json.loads((self.destination / 'manifest.json').read_text())['status'], 'incomplete')

    @staticmethod
    def descriptor_path(descriptor):
        try:
            return Path(os.readlink('/proc/self/fd/' + str(descriptor)))
        except OSError:
            return None

    def test_short_positive_writes_are_completed_and_zero_writes_leave_incomplete(self):
        original = os.write
        for kind in ('short', 'zero'):
            with self.subTest(kind=kind):
                self.fixture()
                observed = []
                def write(descriptor, data):
                    path = self.descriptor_path(descriptor)
                    if path is not None and path.name == 'knowledge.sqlite3' and path.is_relative_to(self.destination):
                        observed.append(len(data))
                        if kind == 'zero':
                            return 0
                        return original(descriptor, data[:max(1, len(data) // 2)])
                    return original(descriptor, data)
                with patch.object(capture.os, 'write', side_effect=write):
                    result = self.result()
                self.assertTrue(observed)
                if kind == 'short':
                    self.assertGreater(len(observed), 1)
                    self.assert_complete(result)
                else:
                    self.incomplete(result, 'DESTINATION_WRITE_FAILED')

    def test_source_read_failure_and_premature_eof_leave_incomplete_without_source_repair(self):
        original = os.read
        for kind in ('exception', 'eof'):
            with self.subTest(kind=kind):
                self.fixture()
                triggered = []
                def read(descriptor, size):
                    if self.descriptor_path(descriptor) == self.source / 'knowledge.sqlite3':
                        triggered.append(True)
                        if kind == 'eof':
                            return b''
                        raise OSError(errno.EIO, PRIVATE)
                    return original(descriptor, size)
                with patch.object(capture.os, 'read', side_effect=read):
                    result = self.result()
                self.assertTrue(triggered)
                self.incomplete(result, 'SOURCE_READ_FAILED')

    def test_enospc_classifies_artifact_and_both_manifest_writes(self):
        original = os.write
        for basename, code in [('knowledge.sqlite3', 'DESTINATION_WRITE_FAILED'),
                               ('manifest.json', 'MANIFEST_WRITE_FAILED'), ('.manifest.next.json', 'MANIFEST_WRITE_FAILED')]:
            with self.subTest(basename=basename):
                self.fixture()
                triggered = []
                def write(descriptor, data):
                    path = self.descriptor_path(descriptor)
                    if path is not None and path.name == basename and path.is_relative_to(self.destination):
                        triggered.append(True)
                        raise OSError(errno.ENOSPC, PRIVATE)
                    return original(descriptor, data)
                with patch.object(capture.os, 'write', side_effect=write):
                    result = self.result()
                self.assertTrue(triggered)
                self.incomplete(result, code)

    def test_artifact_creation_enospc_leaves_initial_manifest_and_no_source_changes(self):
        original = os.open
        def opened(path, flags, mode=0o777, *, dir_fd=None):
            if os.fsdecode(path) == 'knowledge.sqlite3' and flags & os.O_CREAT:
                raise OSError(errno.ENOSPC, PRIVATE)
            return original(path, flags, mode, dir_fd=dir_fd)
        with patch.object(capture.os, 'open', side_effect=opened):
            result = self.result()
        self.incomplete(result, 'DESTINATION_WRITE_FAILED')

    def test_prepublication_exception_and_keyboard_interrupt_leave_incomplete_target(self):
        for exception, code in [(RuntimeError(PRIVATE), 'CAPTURE_FAILED'), (KeyboardInterrupt(), 'CAPTURE_INTERRUPTED'),
                                (SystemExit(91), 'CAPTURE_INTERRUPTED')]:
            with self.subTest(code=code):
                self.fixture()
                def hook(name):
                    if name == 'after_initial_manifest':
                        raise exception
                with patch.object(capture, '_checkpoint', side_effect=hook):
                    result = self.result()
                self.incomplete(result, code)
                again = self.result()
                self.assertEqual((again['status'], again['code']), ('refused', 'DESTINATION_EXISTS'))

    def test_source_content_entry_and_sidecar_mutations_cannot_publish_complete(self):
        for change, code in [('bytes', 'SOURCE_CHANGED_DURING_CAPTURE'), ('entry', 'SOURCE_CHANGED_DURING_CAPTURE'),
                             ('sidecar', 'SQLITE_SIDECARS_UNSUPPORTED'), ('lock', 'LOCK_CHANGED')]:
            with self.subTest(change=change):
                self.fixture()
                def hook(name):
                    if name != 'before_final_verification':
                        return
                    if change == 'bytes':
                        target = self.source / 'knowledge.sqlite3'
                        data = target.read_bytes()
                        target.write_bytes(b'X' + data[1:])
                    elif change == 'entry':
                        (self.originals / 'new-uncooperative-original').write_bytes(b'new')
                    elif change == 'sidecar':
                        (self.traces / 'query-traces.sqlite3-wal').touch()
                    else:
                        (self.source / '.local-service.lock').rename(self.source / 'old-lock')
                        (self.source / '.local-service.lock').touch()
                with patch.object(capture, '_checkpoint', side_effect=hook):
                    result = self.result(guarded=False)
                self.incomplete(result, code)

    def test_destination_byte_tampering_and_unexpected_entries_cannot_publish_complete(self):
        for change in ('bytes', 'entry', 'manifest', 'directory_mode'):
            with self.subTest(change=change):
                self.fixture()
                def hook(name):
                    if name == 'before_final_verification':
                        if change == 'bytes':
                            (self.destination / 'documents/jobs.sqlite3').write_bytes(b'tampered')
                        elif change == 'entry':
                            (self.destination / 'unexpected').touch()
                        elif change == 'directory_mode':
                            (self.destination / 'documents').chmod(0o755)
                        else:
                            (self.destination / 'manifest.json').write_text('{}')
                with patch.object(capture, '_checkpoint', side_effect=hook):
                    result = self.result()
                self.assertEqual(result['status'], 'incomplete')
                self.assertEqual(result['code'], 'DESTINATION_CHANGED')

    def test_actual_created_artifact_permissions_are_checked_not_just_requested(self):
        original = os.open
        changed = []
        def opened(path, flags, mode=0o777, *, dir_fd=None):
            descriptor = original(path, flags, mode, dir_fd=dir_fd)
            if os.fsdecode(path) == 'knowledge.sqlite3' and flags & os.O_CREAT:
                os.fchmod(descriptor, 0o644)
                changed.append(True)
            return descriptor
        with patch.object(capture.os, 'open', side_effect=opened):
            result = self.result()
        self.assertEqual(changed, [True])
        self.incomplete(result, 'DESTINATION_WRITE_FAILED')

    def test_target_parent_replacement_keeps_writes_on_pinned_private_directory(self):
        parent = self.destination.parent / 'output-parent'
        parent.mkdir()
        self.destination = parent / 'bundle'
        moved = parent.with_name('moved-output-parent')
        before = self.observer.manifest(self.source, self.traces)
        def hook(name):
            if name == 'after_initial_manifest':
                parent.rename(moved)
                parent.symlink_to(self.source, target_is_directory=True)
        with patch.object(capture, '_checkpoint', side_effect=hook):
            result = self.result(guarded=False)
        self.assertEqual((result['status'], result['code']), ('incomplete', 'DESTINATION_CHANGED'))
        self.assertEqual(before, self.observer.manifest(self.source, self.traces))
        self.assertFalse((self.source / 'bundle').exists())
        self.assertEqual(json.loads((moved / 'bundle/manifest.json').read_text())['status'], 'incomplete')

    def test_publication_perform_then_raise_is_unconfirmed_and_does_not_rewrite_complete(self):
        original = os.replace
        for error in (OSError(errno.EIO, PRIVATE), KeyboardInterrupt(), SystemExit(91)):
            with self.subTest(exception=type(error).__name__):
                self.fixture()
                calls = []
                def uncertain(*args, **kwargs):
                    calls.append(1)
                    original(*args, **kwargs)
                    raise error
                with patch.object(capture.os, 'replace', side_effect=uncertain):
                    result = self.result()
                self.assertEqual((result['status'], result['code'], result['destination_created'], capture.exit_code(result)),
                                 ('unconfirmed', 'CAPTURE_PUBLICATION_UNCONFIRMED', True, 2))
                self.assertEqual(calls, [1])
                manifest = json.loads((self.destination / 'manifest.json').read_text())
                self.assertEqual((manifest['status'], manifest['capture_id']), ('complete', result['capture_id']))
                self.assertEqual(self.result()['code'], 'DESTINATION_EXISTS')

    def test_publication_failure_before_effect_is_still_unconfirmed_without_retry(self):
        with patch.object(capture.os, 'replace', side_effect=OSError(errno.EIO, PRIVATE)) as replacement:
            result = self.result()
        self.assertEqual((result['status'], result['code']), ('unconfirmed', 'CAPTURE_PUBLICATION_UNCONFIRMED'))
        replacement.assert_called_once()
        self.assertEqual(json.loads((self.destination / 'manifest.json').read_text())['status'], 'incomplete')
        self.assertTrue((self.destination / '.manifest.next.json').exists())

    def test_postpublication_descriptor_close_error_keeps_complete_manifest_unconfirmed(self):
        original_replace, original_close = os.replace, os.close
        publication, failures = [], []
        def replace(*args, **kwargs):
            result = original_replace(*args, **kwargs)
            publication.append(True)
            return result
        def close(descriptor):
            original_close(descriptor)
            if publication and not failures:
                failures.append(True)
                raise OSError(errno.EIO, PRIVATE)
        with patch.object(capture.os, 'replace', side_effect=replace), patch.object(capture.os, 'close', side_effect=close):
            result = self.result()
        self.assertEqual(failures, [True])
        self.assertEqual((result['status'], result['code']), ('unconfirmed', 'CAPTURE_PUBLICATION_UNCONFIRMED'))
        self.assertEqual(json.loads((self.destination / 'manifest.json').read_text())['status'], 'complete')

    def test_destination_mkdir_perform_then_raise_preserves_uncertain_created_target(self):
        original = os.mkdir
        for error in (OSError(errno.EIO, PRIVATE), FileExistsError(errno.EEXIST, PRIVATE)):
            with self.subTest(exception=type(error).__name__):
                self.fixture()
                def uncertain(path, mode=0o777, *, dir_fd=None):
                    result = original(path, mode, dir_fd=dir_fd)
                    if os.fsdecode(path) == self.destination.name:
                        raise error
                    return result
                with patch.object(capture.os, 'mkdir', side_effect=uncertain):
                    result = self.result()
                self.assertEqual((result['status'], result['code'], result['destination_created']),
                                 ('unconfirmed', 'DESTINATION_CREATION_UNCONFIRMED', None))
                self.assertTrue(self.destination.is_dir())

    def test_cli_validation_is_bounded_private_and_has_no_hook_or_default_paths(self):
        for arguments, code in [([], 'INVALID_ARGUMENT'), (['--unknown', PRIVATE], 'INVALID_ARGUMENT'),
                                (['--source-root', str(self.source), '--trace-root', str(self.traces), '--destination', str(self.destination)],
                                 'QUIESCENCE_NOT_DECLARED')]:
            with self.subTest(arguments=arguments):
                output = io.StringIO()
                with redirect_stdout(output):
                    status = capture.main(arguments)
                self.assertEqual(status, 2)
                result = json.loads(output.getvalue())
                self.assertEqual(result['code'], code)
                self.assertNotIn(PRIVATE, output.getvalue())
                self.assertLess(len(output.getvalue()), 8192)
                self.assertFalse(self.destination.exists())

    def test_cli_help_and_parser_interrupt_do_not_access_capture_inputs(self):
        with patch.object(capture, 'capture', side_effect=AssertionError('Parser inspected input')):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(capture.main(['--help']), 0)
            self.assertNotIn(PRIVATE, output.getvalue())
            with patch.object(capture._Parser, 'parse_args', side_effect=KeyboardInterrupt()):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(capture.main([]), 2)
                self.assertEqual(json.loads(output.getvalue())['code'], 'CAPTURE_INTERRUPTED')
        self.assertFalse(self.destination.exists())

    def test_real_guarded_cli_copies_bytes_with_independent_child_evidence(self):
        before = self.observer.manifest(self.source, self.traces)
        probe = self.launch('cli')
        self.assertEqual(probe.finish(), 0)
        result = json.loads(probe.output)
        self.assert_complete(result)
        self.assertEqual(before, self.observer.manifest(self.source, self.traces))
        record = json.loads((self.root / ('probe-guard-' + probe.nonce + '.json')).read_text())
        self.assertEqual((record['network_attempts'], record['source_violations']), (0, 0))
        self.assertEqual(probe.errors, b'')

    def test_real_cli_failed_stdout_preserves_complete_manifest_without_raw_exception(self):
        probe = self.launch('cli_broken_stdout')
        self.assertEqual(probe.finish(), 2)
        self.assertEqual(probe.output, b'')
        self.assertEqual(probe.errors, b'')
        self.assertEqual(json.loads((self.destination / 'manifest.json').read_text())['status'], 'complete')
        record = json.loads((self.root / ('probe-guard-' + probe.nonce + '.json')).read_text())
        self.assertEqual((record['network_attempts'], record['source_violations']), (0, 0))

    def test_real_fifo_inputs_refuse_without_blocking_open(self):
        for kind, code in [('lock', 'LOCK_UNSUPPORTED'), ('database', 'SOURCE_PATH_UNSUPPORTED'), ('original', 'SOURCE_PATH_UNSUPPORTED')]:
            with self.subTest(kind=kind):
                self.fixture()
                target = self.source / '.local-service.lock' if kind == 'lock' else self.source / 'knowledge.sqlite3' if kind == 'database' else self.originals / 'fifo'
                if target.exists():
                    target.unlink()
                os.mkfifo(target)
                probe = self.launch('cli')
                self.assertEqual(probe.finish(), 2)
                result = json.loads(probe.output)
                self.assertEqual((result['status'], result['code']), ('refused', code))
                self.assertFalse(self.destination.exists())

    def test_real_owner_and_duplicate_lease_refuse_before_destination_creation(self):
        probe = self.launch('hold_lock')
        probe.event('owner_held')
        self.rejected('LOCK_BUSY')
        probe.command('DUP_AND_CLOSE_OWNER')
        probe.event('lease_held')
        self.rejected('LOCK_BUSY')
        probe.command('RELEASE')
        probe.event('released')
        self.assertEqual(probe.finish(), 0)
        self.assert_complete(self.result())

    def test_real_child_interruption_keeps_incomplete_capture_and_cannot_resume(self):
        for checkpoint in ('after_initial_manifest', 'after_knowledge_copy', 'before_final_verification'):
            with self.subTest(checkpoint=checkpoint):
                self.fixture()
                before = self.observer.manifest(self.source, self.traces)
                probe = self.launch('capture_checkpoint', checkpoint)
                probe.event('checkpoint:' + checkpoint)
                self.assertEqual(probe.kill(), -signal.SIGKILL)
                self.assertEqual(before, self.observer.manifest(self.source, self.traces))
                self.assertEqual(json.loads((self.destination / 'manifest.json').read_text())['status'], 'incomplete')
                self.assertEqual(self.result()['code'], 'DESTINATION_EXISTS')

    def actual_fixture(self):
        self.fixture()
        for filename in ('knowledge.sqlite3', 'jobs.sqlite3'):
            (self.source / filename).unlink()
        for path in self.originals.iterdir():
            path.unlink()
        (self.traces / 'query-traces.sqlite3').unlink()
        store = Store(self.source)
        store.initialize()
        queue = JobQueue(self.source)
        queue.initialize()
        archive = TraceArchive(self.traces, blocked_documents=store.has_deleted_documents)
        document = store.ingest(pdf_bytes(['ZX768 ' + PRIVATE]), PRIVATE + '.pdf')['document_id']
        queue.enqueue([document])
        work(queue)
        trace = QueryTrace('/search')
        trace.bind(PRIVATE, [document])
        archive.save(trace.finish(200))
        # The archive's last tombstone check uses a read-only WAL connection,
        # which can leave empty sidecars after close. Finish fixture preparation
        # with an ordinary owned RW read/close; never unlink or checkpoint them
        # to make the capture implementation accept a live source.
        with store.connection() as connection:
            connection.execute('SELECT count(*) FROM documents').fetchone()
        for directory, basename in ((self.source, 'knowledge.sqlite3'), (self.source, 'jobs.sqlite3'),
                                    (self.traces, 'query-traces.sqlite3')):
            self.assertFalse(any(path.name.startswith(basename + '-') for path in directory.iterdir()))
        return store, queue, archive, document

    def test_capture_preserves_unrecovered_upload_deletion_receipt_and_all_job_states(self):
        from tests import test_upload_intent_audit as intent_fixtures
        store, queue, archive, parsed = self.actual_fixture()
        received, failed, deleted, request = str(uuid4()), str(uuid4()), str(uuid4()), uuid4().hex
        stamp = '2026-11-11T00:00:00Z'
        with store.connection() as connection:
            for document, state in [(received, 'received'), (failed, 'failed')]:
                connection.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,index_status,created_at,updated_at) "
                                   "VALUES(?,?,0,?,'not_indexed',?,?)", (document, PRIVATE, state, stamp, stamp))
            connection.execute("INSERT INTO document_deletions VALUES(?,'pending',?,?)", (received, stamp, stamp))
            connection.execute("INSERT INTO document_deletions VALUES(?,'complete',?,?)", (deleted, stamp, stamp))
            connection.executescript(intent_fixtures.SCHEMA)
            job = uuid5(NAMESPACE_URL, 'rag-playground/upload-index/v1/' + request).hex
            connection.execute('INSERT INTO upload_intents VALUES(?,?,?,1,NULL,NULL,\'deleted\',NULL,?,?)',
                               (request, deleted, job, stamp, stamp))
        (store.originals / (received + '.part')).write_bytes(b'unfinished upload')
        (store.originals / (deleted + '.pdf')).write_bytes(b'complete tombstone residual')
        for state in ('queued', 'running', 'failed', 'interrupted', 'cancelled'):
            ident = queue.enqueue([parsed])['job_id']
            with closing(sqlite3.connect(queue.db)) as connection:
                with connection:
                    connection.execute('UPDATE jobs SET state=? WHERE job_id=?', (state, ident))
        before = store.db.read_bytes(), queue.db.read_bytes()
        with patch.object(Store, 'initialize', side_effect=AssertionError('Capture initialized Store')), \
                patch.object(JobQueue, 'initialize', side_effect=AssertionError('Capture initialized jobs')), \
                patch.object(TraceArchive, 'save', side_effect=AssertionError('Capture wrote trace archive')):
            self.assert_complete(self.result())
        self.assertEqual((store.db.read_bytes(), queue.db.read_bytes()), before)

    def test_capture_complete_does_not_mean_sqlite_integrity_or_restore_safety(self):
        result = self.result()
        self.assert_complete(result)
        audit = recovery_audit.audit(self.destination / 'documents', trace_root=self.destination / 'traces')
        self.assertEqual(recovery_audit.exit_code(audit), 2)
        self.assertEqual(audit['limitations']['restore_safety'], 'not_assessed')

    def test_complete_tombstone_residual_bytes_are_preserved_then_reported_by_audit(self):
        store, queue, archive, document = self.actual_fixture()
        original = (store.originals / (document + '.pdf')).read_bytes()
        store.delete(document, archive.purge_document)
        (store.originals / (document + '.pdf')).write_bytes(original)
        self.assert_complete(self.result())
        audit = recovery_audit.audit(self.destination / 'documents', trace_root=self.destination / 'traces')
        self.assertIn('COMPLETE_DELETION_ORIGINAL_RESIDUAL', {item['code'] for item in audit['findings']})
        self.assertEqual(recovery_audit.exit_code(audit), 1)
        self.assertEqual(audit['limitations']['latest_deletion_facts'], 'unverified')

    def test_old_knowledge_with_new_jobs_is_exactly_copied_without_common_epoch_claim(self):
        store, queue, archive, document = self.actual_fixture()
        old_knowledge = store.db.read_bytes()
        newer = store.ingest(pdf_bytes(['ZXNEW another generation']), 'new.pdf')['document_id']
        queue.enqueue([newer])
        store.db.write_bytes(old_knowledge)
        manifest = self.assert_complete(self.result())
        self.assertEqual(manifest['limitations']['common_historical_epoch'], 'unverified')
        audit = recovery_audit.audit(self.destination / 'documents', trace_root=self.destination / 'traces')
        self.assertIn('JOB_TARGET_MISSING', {item['code'] for item in audit['findings']})
        self.assertGreater(recovery_audit.exit_code(audit), 0)
        self.assertEqual(audit['limitations']['cross_resource_epoch'], 'unavailable')

    def test_jobs_control_can_write_despite_capture_flock_and_observed_change_is_refused(self):
        store, queue, archive, document = self.actual_fixture()
        observed = []
        stages = []
        def hook(name):
            if name == 'before_final_verification':
                stages.append('entered_checkpoint')
                with (self.source / '.local-service.lock').open('rb') as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                stages.append('flock_conflict_confirmed')
                observed.append(queue.enqueue([document])['job_id'])
                stages.append('queue_write_completed')
        with patch.object(capture, '_checkpoint', side_effect=hook):
            result = self.result(guarded=False)
        self.assertEqual(len(observed), 1, {'result': result, 'stages': stages})
        self.assertEqual(queue.get(observed[0])['state'], 'queued')
        self.incomplete(result, 'SOURCE_CHANGED_DURING_CAPTURE')


if __name__ == '__main__':
    unittest.main()
