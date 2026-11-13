"""Guarded test child: real service worker, synthetic Store, pipes only."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import stat
import sys
import threading
import time
from uuid import UUID

WATCHDOG_SECONDS = 30
FRAME_LIMIT = 8192


def require(condition, message):
    # Input/isolation checks must still execute under python -O.
    if not condition:
        raise RuntimeError(message)


def arguments():
    require(len(sys.argv) == 6, 'Expected mode, root, job, index, nonce')
    mode, raw_root, job, index, nonce = sys.argv[1:]
    require(mode in ('before_commit', 'after_commit_before_receipt', 'recover'), 'Unknown mode')
    for value in (job, index, nonce):
        require(UUID(value).hex == value, 'Expected canonical UUID hex')
    temporary = Path(os.environ['TMPDIR']).resolve(strict=True)
    supplied = Path(raw_root)
    require(supplied.is_absolute() and not supplied.is_symlink(), 'Invalid fixture path')
    root = supplied.resolve(strict=True)
    require(root != temporary and root.is_relative_to(temporary), 'Fixture outside isolated TMPDIR')
    require(root.is_dir(), 'Fixture must be a directory')
    descriptor = os.open(root / '.service-crash-fixture', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(stat.S_ISREG(os.fstat(descriptor).st_mode), 'Invalid fixture marker')
        require(os.read(descriptor, 33) == nonce.encode('ascii'), 'Fixture marker mismatch')
    finally:
        os.close(descriptor)
    return mode, root, job, index, nonce


def run():
    mode, root, ident, expected_index, nonce = arguments()
    watchdog = threading.Timer(WATCHDOG_SECONDS, lambda: os._exit(94))
    watchdog.daemon = True
    watchdog.start()
    violations = []

    def guard(event, args):
        if event.startswith('socket.') or event in ('subprocess.Popen', 'os.fork', 'os.forkpty', 'os.posix_spawn'):
            violations.append(event)
            raise RuntimeError('Network and grandchildren are forbidden in crash probe')
    sys.addaudithook(guard)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.sqlite_isolation import install_sqlite_guard
    install_sqlite_guard(root)
    import rag_app.jobs as jobs
    from rag_app.documents.records import Store
    from rag_app.job_worker import ServiceJobWorker
    from rag_app.retrieval.index import status

    output_lock = threading.Lock()

    def emit(event, seq=0, **values):
        frame = json.dumps({'version': 1, 'nonce': nonce, 'mode': mode, 'job_id': ident,
                            'event': event, 'seq': seq, **values}, separators=(',', ':')).encode() + b'\n'
        require(len(frame) <= FRAME_LIMIT, 'Oversize output frame')
        with output_lock:
            sys.stdout.buffer.write(frame)
            sys.stdout.buffer.flush()

    store = Store(root)
    worker = ServiceJobWorker(store)
    condition = threading.Condition()
    observed = {'scans': 0, 'requested_epoch': 0, 'completed_epoch': -1,
                'executions': 0, 'manual_retry': False, 'unexpected': False}
    finished = threading.Event()
    input_buffer = bytearray()

    def snapshot():
        with condition:
            counts = dict(observed)
        return {'job': worker.queue.get(ident), 'index_id': status(store)['index_id'],
                **counts, 'guard_attempts': len(violations)}

    def boundary(candidate):
        job = worker.queue.get(ident)
        require((job['state'], job['attempts'], job['result']) == ('running', 1, None), 'Wrong crash claim')
        require(worker.status()['active_job_id'] == ident, 'Wrong active worker')
        emit('boundary', candidate_index=candidate, state=job['state'], attempts=job['attempts'],
             result=job['result'], guard_attempts=len(violations))
        threading.Event().wait(WATCHDOG_SECONDS + 5)
        os._exit(95)

    def command(sequence):
        until = time.monotonic() + 12
        while b'\n' not in input_buffer:
            remaining = until - time.monotonic()
            require(remaining > 0 and select.select([sys.stdin.fileno()], [], [], remaining)[0], 'Command timeout')
            chunk = os.read(sys.stdin.fileno(), 1024)
            require(bool(chunk), 'Command pipe closed')
            input_buffer.extend(chunk)
            require(len(input_buffer) <= FRAME_LIMIT, 'Oversize command')
        raw, _, rest = input_buffer.partition(b'\n')
        input_buffer[:] = rest
        value = json.loads(raw)
        require(isinstance(value, dict) and set(value) == {'version', 'nonce', 'seq', 'command'}, 'Invalid command')
        require(type(value['version']) is int and value['version'] == 1 and value['nonce'] == nonce, 'Command identity mismatch')
        require(type(value['seq']) is int and value['seq'] == sequence, 'Command sequence mismatch')
        require(value['command'] in ('CHECK', 'REPLAY', 'RETRY', 'STOP'), 'Unknown command')
        return value['command']

    def wait_scan(target):
        with condition:
            require(condition.wait_for(lambda: observed['scans'] >= target, timeout=8), 'Worker scan timeout')
            require(not observed['unexpected'], 'Worker executed before manual retry')

    def next_scan():
        with condition:
            observed['requested_epoch'] += 1
            target = observed['requested_epoch']
        worker.notify()
        with condition:
            require(condition.wait_for(lambda: observed['completed_epoch'] >= target, timeout=8), 'Worker epoch timeout')
            require(not observed['unexpected'], 'Worker executed before manual retry')

    try:
        with worker:
            store.initialize()
            require(status(store)['index_id'] == expected_index, 'Unexpected initial committed index')
            initial = worker.queue.get(ident)
            require(initial['origin'] == 'http' and len(initial['payload']['document_ids']) == 1, 'Expected one HTTP-origin document')
            require((initial['state'], initial['attempts']) == (('running', 1) if mode == 'recover' else ('queued', 0)), 'Unexpected initial task state')
            original_finish = worker.queue._finish
            if mode == 'before_commit':
                real_rebuild = jobs.rebuild

                def held_rebuild(actual_store, *args, **kwargs):
                    original_connection = actual_store.connection

                    @contextmanager
                    def held_connection():
                        with original_connection() as connection:
                            yield connection
                            if connection.in_transaction:
                                candidate = connection.execute('SELECT index_id FROM index_metadata WHERE singleton=1').fetchone()[0]
                                if candidate != expected_index:
                                    boundary(candidate)
                    actual_store.connection = held_connection
                    try:
                        return real_rebuild(actual_store, *args, **kwargs)
                    finally:
                        actual_store.connection = original_connection
                jobs.rebuild = held_rebuild

            if mode != 'recover':
                def held_finish(job_id, token, **kwargs):
                    require(job_id == ident and kwargs.get('result') is not None and not kwargs.get('error_code'), 'Rebuild failed before crash boundary')
                    require(mode == 'after_commit_before_receipt', 'Precommit hook did not run')
                    candidate = kwargs['result']['index_id']
                    require(status(store)['index_id'] == candidate, 'Index did not commit before receipt')
                    boundary(candidate)
                worker.queue._finish = held_finish
                worker.start()
                threading.Event().wait(WATCHDOG_SECONDS + 5)
                os._exit(95)

            original_claim = worker.queue._claim
            original_execute = jobs._execute

            def observe_claim(*args, **kwargs):
                with condition:
                    epoch = observed['requested_epoch']
                claim = original_claim(*args, **kwargs)
                with condition:
                    observed['scans'] += 1
                    observed['completed_epoch'] = epoch
                    observed['unexpected'] |= claim is not None and not observed['manual_retry']
                    condition.notify_all()
                return claim

            def observe_execute(*args, **kwargs):
                with condition:
                    observed['executions'] += 1
                    observed['unexpected'] |= not observed['manual_retry']
                return original_execute(*args, **kwargs)

            def observe_finish(*args, **kwargs):
                result = original_finish(*args, **kwargs)
                finished.set()
                return result

            worker.queue._claim = observe_claim
            worker.queue._finish = observe_finish
            jobs._execute = observe_execute
            worker.start()
            wait_scan(1)
            emit('recovered', **snapshot())
            sequence = 0
            while True:
                sequence += 1
                action = command(sequence)
                if action == 'STOP':
                    require(observed['manual_retry'] and finished.is_set(), 'Stop before retry completion')
                    break
                require(not observed['manual_retry'], 'Only one manual retry is allowed')
                if action == 'CHECK':
                    next_scan()
                    emit('checked', sequence, **snapshot())
                elif action == 'REPLAY':
                    before = worker.queue.get(ident)
                    replay = worker.queue.enqueue(before['payload']['document_ids'], request_id=ident)
                    require(replay == before, 'Receipt replay changed the job')
                    next_scan()
                    emit('replayed', sequence, **snapshot())
                elif action == 'RETRY':
                    with condition:
                        observed['manual_retry'] = True
                    worker.queue.retry(ident)
                    worker.notify()
                    require(finished.wait(10), 'Retry completion timeout')
                    emit('retried', sequence, **snapshot())
        emit('stopped', sequence, thread_alive=worker._thread.is_alive(), worker=worker.status(),
             guard_attempts=len(violations))
        require(not violations, 'Guarded operation was attempted')
        return 0
    except BaseException as error:
        emit('error', error_type=type(error).__name__, message=str(error)[:300], guard_attempts=len(violations))
        raise
    finally:
        watchdog.cancel()


if __name__ == '__main__':
    raise SystemExit(run())
