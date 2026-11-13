"""Owned offline child for snapshot CLI, flock leases, and interruption seams."""
import fcntl
import json
import os
from pathlib import Path
import runpy
import select
import stat
import sys
import threading
from uuid import UUID

FRAME_LIMIT = 8192
EVENTS = {'after_initial_manifest', 'after_knowledge_copy', 'after_jobs_copy',
          'after_originals_copy', 'after_trace_copy', 'before_final_verification'}


def require(condition):
    if not condition:
        raise RuntimeError('Invalid isolated capture probe input')


def read_owned(path, maximum):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= maximum)
        value = os.read(descriptor, maximum + 1)
        require(len(value) <= maximum)
        return value
    finally:
        os.close(descriptor)


def main():
    require(len(sys.argv) == 4)
    mode, raw_root, nonce = sys.argv[1:]
    require(mode in {'cli', 'cli_broken_stdout', 'hold_lock', 'capture_checkpoint'})
    require(UUID(nonce).hex == nonce)
    temporary = Path(os.environ['TMPDIR']).resolve(strict=True)
    root = Path(raw_root)
    require(root.is_absolute() and not root.is_symlink())
    root = root.resolve(strict=True)
    require(root != temporary and root.is_relative_to(temporary))
    require(read_owned(root / ('.capture-probe-' + nonce), 32) == nonce.encode('ascii'))
    watchdog = threading.Timer(30, lambda: os._exit(94))
    watchdog.daemon = True
    watchdog.start()
    config = json.loads(read_owned(root / ('probe-config-' + nonce + '.json'), FRAME_LIMIT))
    require(set(config) == {'source_root', 'trace_root', 'destination', 'checkpoint'})
    for key in ('source_root', 'trace_root', 'destination'):
        supplied = Path(config[key])
        require(supplied.is_absolute() and supplied.is_relative_to(root) and supplied != root)
    require(config['checkpoint'] in EVENTS or config['checkpoint'] is None)
    attempts = []

    def network_guard(event, args):
        if event.startswith('socket.') or event in {'subprocess.Popen', 'os.fork', 'os.forkpty', 'os.posix_spawn'}:
            attempts.append(event)
            raise RuntimeError('Capture child network or descendant forbidden')

    sys.addaudithook(network_guard)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.sqlite_isolation import install_sqlite_guard
    install_sqlite_guard(root)
    from tests import test_recovery_audit as baseline
    observer = baseline.RecoveryAuditTests('runTest')
    source = Path(config['source_root'])
    trace = Path(config['trace_root'])
    sequence = 0

    def emit(event, evidence=None):
        frame = {'version': 1, 'mode': mode, 'nonce': nonce, 'event': event,
                 'network_attempts': len(attempts),
                 'source_violations': len(evidence['violations']) if evidence is not None else 0}
        encoded = (json.dumps(frame, sort_keys=True) + '\n').encode()
        require(len(encoded) <= FRAME_LIMIT)
        sys.stdout.buffer.write(encoded)
        sys.stdout.buffer.flush()

    def command(expected):
        nonlocal sequence
        require(select.select([sys.stdin.fileno()], [], [], 12)[0])
        raw = bytearray()
        while not raw.endswith(b'\n'):
            chunk = os.read(sys.stdin.fileno(), 1)
            require(bool(chunk))
            raw.extend(chunk)
            require(len(raw) <= FRAME_LIMIT)
        frame = json.loads(raw)
        sequence += 1
        require(frame == {'nonce': nonce, 'seq': sequence, 'command': expected})

    evidence = None
    exit_code = 1
    try:
        with observer.source_guard(source, trace) as evidence:
            if mode == 'hold_lock':
                owner = os.open(source / '.local-service.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                lease = None
                try:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    emit('owner_held', evidence)
                    command('DUP_AND_CLOSE_OWNER')
                    from rag_app.worker_lease import WorkerLockLease
                    lease = WorkerLockLease.duplicate(owner)
                    os.close(owner)
                    owner = None
                    emit('lease_held', evidence)
                    command('RELEASE')
                    lease.close()
                    emit('released', evidence)
                    exit_code = 0
                finally:
                    if lease is not None:
                        lease.close()
                    if owner is not None:
                        os.close(owner)
            elif mode in {'cli', 'cli_broken_stdout'}:
                if mode == 'cli_broken_stdout':
                    read_end, write_end = os.pipe()
                    os.close(read_end)
                    # Real TextIOWrapper and kernel EPIPE, confined to this
                    # exact child; the parent's result pipe remains separate.
                    sys.stdout = os.fdopen(write_end, 'w', encoding='utf-8')
                sys.argv = ['evaluation.snapshot_capture', '--source-root', str(source), '--trace-root', str(trace),
                            '--destination', config['destination'], '--all-connections-closed']
                try:
                    runpy.run_module('evaluation.snapshot_capture', run_name='__main__')
                except SystemExit as error:
                    exit_code = error.code if type(error.code) is int else 1
                else:
                    exit_code = 0
            else:
                from evaluation import snapshot_capture

                def checkpoint(name):
                    if name == config['checkpoint']:
                        emit('checkpoint:' + name, evidence)
                        # No further capture/network work occurs after this
                        # frame. The parent kills this exact owned process.
                        command('NEVER_SENT')
                        raise RuntimeError('Unexpected interruption continuation')

                snapshot_capture._checkpoint = checkpoint
                result = snapshot_capture.capture(source, trace, config['destination'], all_connections_closed=True)
                emit('unexpected_return', evidence)
                exit_code = snapshot_capture.exit_code(result)
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        exit_code = 96
    finally:
        record = {'version': 1, 'nonce': nonce, 'mode': mode, 'exit_code': exit_code,
                  'network_attempts': len(attempts),
                  'source_violations': len(evidence['violations']) if evidence is not None else None}
        target = root / ('probe-guard-' + nonce + '.json')
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as output:
            json.dump(record, output, sort_keys=True)
            output.write('\n')
        watchdog.cancel()
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
