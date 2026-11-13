"""One real CLI invocation with process-local read-only/no-SQLite guards."""
import json
import os
from pathlib import Path
import runpy
import stat
import sys
import threading
from uuid import UUID


def require(value):
    if not value:
        raise RuntimeError('Invalid isolated verifier probe input')


def main():
    require(len(sys.argv) == 4)
    raw_root, raw_bundle, nonce = sys.argv[1:]
    require(UUID(nonce).hex == nonce)
    root, bundle = Path(raw_root), Path(raw_bundle)
    temporary = Path(os.environ['TMPDIR']).resolve(strict=True)
    require(root.is_absolute() and not root.is_symlink())
    root = root.resolve(strict=True)
    require(root != temporary and root.is_relative_to(temporary))
    require(bundle.is_absolute() and bundle.resolve(strict=True).is_relative_to(root))
    descriptor = os.open(root / '.verify-probe', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(stat.S_ISREG(os.fstat(descriptor).st_mode) and os.read(descriptor, 33) == nonce.encode())
    finally:
        os.close(descriptor)
    watchdog = threading.Timer(25, lambda: os._exit(94))
    watchdog.daemon = True
    watchdog.start()
    project = Path(__file__).resolve().parents[1]
    protected = (project / 'data', (Path.home() / 'projects/rag-playground/data'))
    network, violations, sqlite_calls = [], [], []
    active = [True]
    writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def deny(event):
        violations.append(event)
        raise RuntimeError('Verifier probe read-only boundary denied')

    def guard(event, args):
        if not active[0]:
            return
        if event.startswith('socket.') or event in ('subprocess.Popen', 'os.fork', 'os.forkpty', 'os.posix_spawn'):
            network.append(event)
            raise RuntimeError('Verifier probe network/descendant forbidden')
        if event == 'sqlite3.connect':
            sqlite_calls.append('sqlite3.connect')
            deny(event)
        if event == 'open':
            if args[2] & writes:
                deny(event)
            if isinstance(args[0], (str, bytes)):
                path = Path(os.fsdecode(args[0])).resolve(strict=False)
                if any(path.is_relative_to(item) for item in protected):
                    deny(event)
        elif event in ('os.remove', 'os.rmdir', 'os.mkdir', 'os.chmod', 'os.chown',
                       'os.utime', 'os.truncate', 'os.rename', 'os.link', 'os.symlink'):
            deny(event)

    sys.addaudithook(guard)
    sys.path.insert(0, str(project))
    # All product imports and CLI parsing execute after these guards are active.
    code = 91
    try:
        sys.argv = ['evaluation.snapshot_verify', '--bundle-root', str(bundle), '--bundle-stopped']
        try:
            runpy.run_module('evaluation.snapshot_verify', run_name='__main__')
        except SystemExit as error:
            code = error.code if type(error.code) is int else 0 if error.code is None else 92
        else:
            code = 0
    except BaseException:
        code = 93
    finally:
        active[0] = False
        record = {'version': 1, 'nonce': nonce, 'exit_code': code,
                  'network_attempts': len(network), 'source_violations': len(violations),
                  'sqlite_attempts': len(sqlite_calls),
                  'guard_scope': 'Python audit write/namespace events and all SQLite connections denied during CLI; ordinary code/library reads allowed; data-root reads denied'}
        (root / 'guard.json').write_text(json.dumps(record, sort_keys=True) + '\n')
        watchdog.cancel()
    return code


if __name__ == '__main__':
    raise SystemExit(main())
