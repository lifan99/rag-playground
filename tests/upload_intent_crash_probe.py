"""Pipe-controlled child for actual durable-upload worker crash boundaries."""
import json
import os
from pathlib import Path
import select
import stat
import sys
import threading
import time
from uuid import NAMESPACE_URL, UUID, uuid5

WATCHDOG_SECONDS = 30
FRAME_LIMIT = 8192
MODES = ('before_publication', 'after_enqueue', 'recover_missing', 'recover_queued')


def require(condition, message):
    if not condition:  # These input guards also execute under python -O.
        raise RuntimeError(message)


def arguments():
    require(len(sys.argv) == 6, 'Expected mode, root, job, request, nonce')
    mode, raw_root, job, request, nonce = sys.argv[1:]
    require(mode in MODES, 'Unknown mode')
    for value in (job, request, nonce):
        require(UUID(value).hex == value, 'Expected canonical UUID hex')
    require(uuid5(NAMESPACE_URL, 'rag-playground/upload-index/v1/' + request).hex == job,
            'Upload and job identity mismatch')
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
    return mode, root, job, request, nonce


def run():
    mode, root, ident, request, nonce = arguments()
    watchdog = threading.Timer(WATCHDOG_SECONDS, lambda: os._exit(94))
    watchdog.daemon = True
    watchdog.start()
    violations = []

    def guard(event, args):
        if event.startswith('socket.') or event in ('subprocess.Popen', 'os.fork', 'os.forkpty', 'os.posix_spawn'):
            violations.append(event)
            raise RuntimeError('Network and grandchildren are forbidden in upload crash probe')
    sys.addaudithook(guard)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.sqlite_isolation import install_sqlite_guard
    install_sqlite_guard(root)
    from rag_app.documents import parsing, records
    import rag_app.jobs as jobs
    import rag_app.retrieval.index as index
    from rag_app.job_worker import ServiceJobWorker
    from rag_app.retrieval.index import status
    from tests.fixtures import pdf_bytes

    store = records.Store(root)
    worker = ServiceJobWorker(store, durable_imports=True)
    content = pdf_bytes(['ZXDUR518 synthetic durable upload'])
    condition, output_lock = threading.Condition(), threading.Lock()
    finished = threading.Event()
    observed = {'scans': 0, 'requested_epoch': 0, 'completed_epoch': -1,
                'executions': 0, 'execution_entries': 0, 'enqueues': 0,
                'manual_dispatch': False, 'unexpected': False}
    input_buffer = bytearray()

    def emit(event, seq=0, **values):
        frame = json.dumps({'version': 1, 'nonce': nonce, 'mode': mode, 'job_id': ident,
                            'event': event, 'seq': seq, **values}, separators=(',', ':')).encode() + b'\n'
        require(len(frame) <= FRAME_LIMIT, 'Oversize output frame')
        with output_lock:
            sys.stdout.buffer.write(frame)
            sys.stdout.buffer.flush()

    def snapshot():
        with condition:
            counts = dict(observed)
        receipt = worker.upload_intents.get(request)
        with store.connection() as connection:
            document = connection.execute('SELECT status FROM documents WHERE document_id=?', (receipt['document_id'],)).fetchone()[0]
            pages = connection.execute('SELECT count(*) FROM pages WHERE document_id=?', (receipt['document_id'],)).fetchone()[0]
        return {'receipt': receipt, 'job_count': len(worker.queue.list()), 'document_status': document,
                'pages': pages, 'index_id': status(store)['index_id'], **counts, 'guard_attempts': len(violations)}

    def boundary():
        values = snapshot()
        receipt = values['receipt']
        require(values['document_status'] == 'parsed' and values['pages'] > 0, 'Parse was not committed')
        require(receipt['state'] == ('pending' if mode == 'before_publication' else 'publishing'), 'Wrong outbox boundary')
        if mode == 'before_publication':
            require(receipt['job'] is None and values['job_count'] == 0, 'Unexpected pre-publication job')
        else:
            job = receipt['job']
            require((job['state'], job['attempts'], job['origin']) == ('queued', 0, 'http'), 'Enqueue did not commit')
            require(values['job_count'] == 1, 'Unexpected job count')
        emit('boundary', **values)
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
        require(value['command'] in ('CHECK', 'REPLAY', 'DISPATCH', 'STOP'), 'Unknown command')
        return value['command']

    def next_scan():
        with condition:
            observed['requested_epoch'] += 1
            target = observed['requested_epoch']
        worker.notify()
        with condition:
            require(condition.wait_for(lambda: observed['completed_epoch'] >= target, timeout=8), 'Worker epoch timeout')
            require(not observed['unexpected'], 'Unconfirmed missing task was executed or enqueued')

    try:
        with worker:
            store.initialize()
            if mode == 'before_publication':
                def held_dispatch(candidate, confirmed):
                    require(candidate == request, 'Unexpected upload request')
                    boundary()
                worker.upload_intents._dispatch = held_dispatch
            elif mode == 'after_enqueue':
                enqueue = worker.queue.enqueue

                def held_enqueue(*args, **kwargs):
                    result = enqueue(*args, **kwargs)
                    require(result['job_id'] == ident, 'Unexpected enqueued job')
                    boundary()
                    return result
                worker.queue.enqueue = held_enqueue

            if mode in ('before_publication', 'after_enqueue'):
                worker.start()
                worker.upload_intents.ingest(content, 'synthetic.pdf', None, None, request, lease=worker.acquire_lease())
                threading.Event().wait(WATCHDOG_SECONDS + 5)
                os._exit(95)

            original_claim, original_finish = worker.queue._claim, worker.queue._finish
            original_enqueue, original_execute = worker.queue.enqueue, jobs._execute
            original_rebuild = index._rebuild

            def allowed():
                return mode == 'recover_queued' or observed['manual_dispatch']

            def observe_claim(*args, **kwargs):
                with condition:
                    epoch = observed['requested_epoch']
                claim = original_claim(*args, **kwargs)
                with condition:
                    observed['scans'] += 1
                    observed['completed_epoch'] = epoch
                    observed['unexpected'] |= claim is not None and not allowed()
                    condition.notify_all()
                return claim

            def observe_enqueue(*args, **kwargs):
                with condition:
                    observed['enqueues'] += 1
                    observed['unexpected'] |= not observed['manual_dispatch']
                return original_enqueue(*args, **kwargs)

            def observe_execute(*args, **kwargs):
                with condition:
                    # A busy rejection happens before rebuild work and is
                    # intentionally deferred without consuming an attempt.
                    observed['execution_entries'] += 1
                    observed['unexpected'] |= not allowed()
                return original_execute(*args, **kwargs)

            def observe_rebuild(*args, **kwargs):
                with condition:
                    observed['executions'] += 1
                    observed['unexpected'] |= not allowed()
                return original_rebuild(*args, **kwargs)

            def observe_finish(*args, **kwargs):
                result = original_finish(*args, **kwargs)
                finished.set()
                return result

            def forbidden_retry(*args, **kwargs):
                raise RuntimeError('Recovery must not retry an existing job')

            def forbidden_parse(*args, **kwargs):
                raise RuntimeError('Receipt replay must not parse again')

            worker.queue._claim, worker.queue._finish = observe_claim, observe_finish
            worker.queue.enqueue, jobs._execute = observe_enqueue, observe_execute
            index._rebuild = observe_rebuild
            worker.queue.retry, parsing.parse_pdf = forbidden_retry, forbidden_parse
            worker.start()
            if mode == 'recover_queued':
                require(finished.wait(10), 'Previously queued task did not complete')
            next_scan()
            emit('recovered', **snapshot())
            sequence = 0
            while True:
                sequence += 1
                action = command(sequence)
                if action == 'STOP':
                    require(finished.is_set(), 'Stop before completion')
                    break
                if action == 'CHECK':
                    next_scan()
                    emit('checked', sequence, **snapshot())
                elif action == 'REPLAY':
                    before = worker.upload_intents.get(request)
                    replay = worker.upload_intents.ingest(content, 'synthetic.pdf', None, None, request, lease=worker.acquire_lease())
                    require(replay == before, 'Replay changed the upload receipt')
                    next_scan()
                    emit('replayed', sequence, **snapshot())
                elif action == 'DISPATCH':
                    require(mode == 'recover_missing' and not observed['manual_dispatch'], 'Only one manual dispatch is allowed')
                    with condition:
                        observed['manual_dispatch'] = True
                    worker.upload_intents.dispatch(request, confirmed_uncertainty=True, lease=worker.acquire_lease())
                    require(finished.wait(10), 'Confirmed dispatch did not complete')
                    next_scan()
                    emit('dispatched', sequence, **snapshot())
        emit('stopped', sequence, thread_alive=worker._thread.is_alive(), worker=worker.status(), guard_attempts=len(violations))
        require(not violations, 'Guarded operation was attempted')
        return 0
    except BaseException as error:
        emit('error', error_type=type(error).__name__, message=str(error)[:300], guard_attempts=len(violations))
        raise
    finally:
        watchdog.cancel()


if __name__ == '__main__':
    raise SystemExit(run())
