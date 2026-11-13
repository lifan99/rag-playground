"""Fresh-process checks for the offline runner's owned temporary-root cleanup."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


CHILD = r'''
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests import run_offline

mode, base = sys.argv[1], Path(sys.argv[2])
tempfile.tempdir = str(base)
os.environ['TMPDIR'] = str(base)
receipt = {'mode': mode}
expected = RuntimeError('SYNTHETIC_DISCOVERY_FAILURE')

def prepare():
    root = Path(tempfile.gettempdir())
    receipt['root'] = str(root)
    (root / 'fixture.txt').write_text('synthetic evidence')
    return root

class Fixture(unittest.TestCase):
    def runTest(self):
        root = prepare()
        if mode in ('marker_pass', 'marker_fail'):
            (root / '.retain-for-inspection').write_text('SYNTHETIC_FIXTURE_RETAINED\n')
        elif mode == 'marker_symlink':
            (root / '.retain-for-inspection').symlink_to(root / 'absent-marker-target')
        elif mode == 'replaced_root':
            original = root.with_name(root.name + '-original')
            root.rename(original)
            root.mkdir()
            (root / 'replacement.txt').write_text('do not delete replacement')
            receipt['original_root'] = str(original)
        elif mode == 'symlink_root':
            original = root.with_name(root.name + '-original')
            root.rename(original)
            replacement = base / 'replacement'
            replacement.mkdir()
            (replacement / 'replacement.txt').write_text('do not follow symlink')
            root.symlink_to(replacement, target_is_directory=True)
            receipt['original_root'] = str(original)
            receipt['replacement'] = str(replacement)
        elif mode == 'removed_root':
            (root / 'fixture.txt').unlink()
            root.rmdir()
        if mode in ('fail', 'marker_fail'):
            self.fail('SYNTHETIC_TEST_FAILURE')

def discover(*args, **kwargs):
    if mode == 'discovery_error':
        prepare()
        raise expected
    return unittest.TestSuite([Fixture()])

try:
    with patch.object(unittest.defaultTestLoader, 'discover', side_effect=discover):
        if mode == 'cleanup_error':
            with patch('shutil.rmtree', side_effect=PermissionError('SYNTHETIC_CLEANUP_FAILURE')):
                code = run_offline.main()
        else:
            code = run_offline.main()
except BaseException as error:
    receipt['exception_type'] = type(error).__name__
    receipt['original_exception_preserved'] = error is expected
    code = 3
receipt['exit_code'] = code
print('RETENTION_RECEIPT', json.dumps(receipt, sort_keys=True))
raise SystemExit(code)
'''


class OfflineRunnerRetentionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='rag-runner-retention-'))
        self.identity = self.base.lstat()
        self.child = None
        self.addCleanup(self.cleanup)

    def cleanup(self):
        # Never delete a fixture while its own subprocess remains unreaped,
        # or remove a directory that has replaced our original test root.
        if self.child is not None and self.child.poll() is None:
            self.retain('OFFLINE_RUNNER_CHILD_UNREAPED')
            self.fail('Synthetic runner subprocess was not reaped; fixture retained')
        try:
            current = self.base.lstat()
            same = (current.st_dev, current.st_ino) == (self.identity.st_dev, self.identity.st_ino)
        except OSError:
            same = False
        if not same or self.base.is_symlink():
            self.retain('OFFLINE_RUNNER_FIXTURE_CHANGED')
            self.fail('Synthetic runner root changed; fixture retained')
        shutil.rmtree(self.base)

    def retain(self, code):
        marker = Path(tempfile.gettempdir()) / '.retain-for-inspection'
        try:
            descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            return
        with os.fdopen(descriptor, 'w') as stream:
            stream.write(json.dumps({'version': 1, 'code': code, 'fixture': str(self.base)}) + '\n')

    def run_case(self, mode):
        project = Path(__file__).resolve().parents[1]
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
                           PYTHONPATH=str(project), TMPDIR=str(self.base))
        self.child = subprocess.Popen(
            [sys.executable, '-B', '-c', CHILD, mode, str(self.base)],
            cwd=project, env=environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            stdout, stderr = self.child.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.communicate(timeout=5)
            self.fail('Synthetic offline runner exceeded its deadline')
        lines = [line.removeprefix('RETENTION_RECEIPT ') for line in stdout.splitlines()
                 if line.startswith('RETENTION_RECEIPT ')]
        self.assertEqual(len(lines), 1, 'Missing synthetic runner receipt')
        receipt = json.loads(lines[0])
        root = Path(receipt['root'])
        self.assertTrue(root.is_relative_to(self.base))
        self.assertEqual(root.parent, self.base)
        self.assertEqual(self.child.returncode, receipt['exit_code'])
        self.assertEqual(stderr.count('Network disabled in tests'), 0)
        return root, receipt, stdout

    def assert_retained(self, root, receipt, stdout, code=1):
        self.assertEqual(receipt['exit_code'], code)
        self.assertIn('OFFLINE_TEST_ROOT_RETAINED ' + str(root), stdout)

    def test_success_removes_owned_root(self):
        root, receipt, stdout = self.run_case('pass')
        self.assertEqual(receipt['exit_code'], 0)
        self.assertFalse(root.exists())
        self.assertNotIn('OFFLINE_TEST_ROOT_RETAINED', stdout)

    def test_recorded_failure_without_marker_keeps_existing_cleanup_behavior(self):
        root, receipt, stdout = self.run_case('fail')
        self.assertEqual(receipt['exit_code'], 1)
        self.assertFalse(root.exists())
        self.assertNotIn('OFFLINE_TEST_ROOT_RETAINED', stdout)

    def test_failed_fixture_marker_retains_evidence(self):
        root, receipt, stdout = self.run_case('marker_fail')
        self.assert_retained(root, receipt, stdout)
        self.assertEqual((root / 'fixture.txt').read_text(), 'synthetic evidence')

    def test_marker_forces_failure_even_when_suite_succeeds(self):
        root, receipt, stdout = self.run_case('marker_pass')
        self.assert_retained(root, receipt, stdout)
        self.assertTrue((root / 'fixture.txt').is_file())

    def test_dangling_marker_symlink_also_retains_root(self):
        root, receipt, stdout = self.run_case('marker_symlink')
        self.assert_retained(root, receipt, stdout)
        self.assertTrue((root / '.retain-for-inspection').is_symlink())

    def test_uncaught_discovery_error_is_preserved_with_its_root(self):
        root, receipt, stdout = self.run_case('discovery_error')
        self.assert_retained(root, receipt, stdout, code=3)
        self.assertTrue(receipt['original_exception_preserved'])
        self.assertEqual((root / 'fixture.txt').read_text(), 'synthetic evidence')

    def test_replaced_root_is_not_removed(self):
        root, receipt, stdout = self.run_case('replaced_root')
        self.assert_retained(root, receipt, stdout)
        self.assertEqual((root / 'replacement.txt').read_text(), 'do not delete replacement')
        self.assertTrue((Path(receipt['original_root']) / 'fixture.txt').is_file())

    def test_symlink_root_does_not_remove_target_or_original(self):
        root, receipt, stdout = self.run_case('symlink_root')
        self.assert_retained(root, receipt, stdout)
        self.assertTrue(root.is_symlink())
        self.assertTrue((Path(receipt['replacement']) / 'replacement.txt').is_file())
        self.assertTrue((Path(receipt['original_root']) / 'fixture.txt').is_file())

    def test_removed_root_is_reported_as_uncertain(self):
        root, receipt, stdout = self.run_case('removed_root')
        self.assert_retained(root, receipt, stdout)
        self.assertFalse(root.exists())

    def test_cleanup_failure_retains_root_and_forces_failure(self):
        root, receipt, stdout = self.run_case('cleanup_error')
        self.assert_retained(root, receipt, stdout)
        self.assertTrue((root / 'fixture.txt').is_file())


if __name__ == '__main__':
    unittest.main()
