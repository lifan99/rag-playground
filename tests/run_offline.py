"""Portable runner: project tests own their guards; no old task directory needed."""
from pathlib import Path
import os
import shutil
import socket
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
from tests.sqlite_isolation import install_sqlite_guard

def main():
    directory = Path(tempfile.mkdtemp(prefix='rag-offline-tests-'))
    original = directory.lstat()
    completed, retained = False, False
    try:
        os.environ['TMPDIR'] = str(directory)
        tempfile.tempdir = str(directory)
        install_sqlite_guard(Path(directory))
        attempts = []

        def guard(event, args):
            if event == 'socket.getaddrinfo' or (event in ('socket.connect', 'socket.bind', 'socket.sendto') and args[0].family in (socket.AF_INET, socket.AF_INET6)):
                attempts.append(event)
                raise RuntimeError('Network disabled in tests')
        sys.addaudithook(guard)
        with patch('socket.has_ipv6', False):
            suite = unittest.defaultTestLoader.discover('tests')
            result = unittest.TextTestRunner(verbosity=2).run(suite)
        print('OFFLINE_NETWORK_ATTEMPTS', len(attempts))
        exit_code = 0 if result.wasSuccessful() and (not attempts) else 1
        completed = True
    finally:
        # Failed crash fixtures may still have an owned child that could not
        # be reaped. Never let an outer temporary-directory finalizer erase
        # their evidence. Any marker, including a dangling symlink, retains it.
        retained = not completed
        try:
            current = directory.lstat()
            retained = retained or not stat.S_ISDIR(current.st_mode) or (
                current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)
            retained = retained or os.path.lexists(directory / '.retain-for-inspection')
        except OSError:
            retained = True
        try:
            if not retained:
                try:
                    shutil.rmtree(directory)
                except Exception:
                    retained = True
                except BaseException:
                    retained = True
                    raise
        finally:
            if retained:
                print('OFFLINE_TEST_ROOT_RETAINED', directory)
    return 1 if retained else exit_code
if __name__ == '__main__':
    raise SystemExit(main())
