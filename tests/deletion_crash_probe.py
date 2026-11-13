"""Controlled child process: synthetic data only, no network, isolated SQLite."""
from pathlib import Path
from contextlib import contextmanager
import json
import os
import socket
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.sqlite_isolation import install_sqlite_guard
target = Path(sys.argv[2]).resolve()
temporary_root = Path(os.environ['TMPDIR']).resolve()
if target == temporary_root or not target.is_relative_to(temporary_root):
    raise RuntimeError('Crash probe target outside task temporary directory')
install_sqlite_guard(target)

def guard(event, args):
    if event == 'socket.getaddrinfo' or (event in ('socket.connect', 'socket.bind') and args[0].family in (socket.AF_INET, socket.AF_INET6)):
        raise RuntimeError('No network in crash probe')
    if event == 'subprocess.Popen':
        raise RuntimeError('No grandchildren in crash probe')
sys.addaudithook(guard)
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
from rag_app.documents.records import Store
from rag_app.tracing import QueryTrace, TraceArchive
from rag_app.api import create_app
from fastapi.testclient import TestClient
from tests.fixtures import pdf_bytes
import rag_app.safe_paths as safe_paths
mode = sys.argv[1]
if mode == 'recover':
    info = json.loads((target / 'probe.json').read_text())
    with TestClient(create_app(target, generation_enabled=False)) as client:
        status = client.get('/document-deletions/' + info['document_id'])
        doc = client.get('/documents/' + info['document_id'])
        result = {'status_http': status.status_code, 'state': status.json().get('state'), 'document_http': doc.status_code, 'pdf_exists': (target / 'originals' / (info['document_id'] + '.pdf')).exists(), 'part_exists': (target / 'originals' / (info['document_id'] + '.part')).exists(), 'pending': client.get('/health').json()['deletion']['pending']}
    (target / 'recovery-result.json').write_text(json.dumps(result))
else:
    store = Store(target)
    store.initialize()
    ident = store.ingest(pdf_bytes(), 'synthetic-crash.pdf')['document_id']
    rebuild(store, [ident])
    archive = TraceArchive(target / 'traces', blocked_documents=store.has_deleted_documents)
    trace = QueryTrace('/search')
    trace.bind('ZX768', [ident])
    trace.record['retrieval']['result'] = search_index(store, 'ZX768', [ident], trace=trace.record['retrieval'])
    trace.record['retrieval']['status'] = 'completed'
    archive.save(trace.finish(200))
    (target / 'probe.json').write_text(json.dumps({'document_id': ident, 'trace_id': trace.ident}))
    (store.originals / (ident + '.part')).write_bytes(b'synthetic partial')
    if mode == 'precommit':
        with store.connection() as conn:
            conn.executescript('CREATE TRIGGER terminate_before_commit BEFORE DELETE ON pages BEGIN SELECT probe_exit(); END;')
        original = store.connection

        @contextmanager
        def connection():
            with original() as conn:
                conn.create_function('probe_exit', 0, lambda: os._exit(70))
                yield conn
        store.connection = connection
    if mode == 'quarantine':
        store.delete(ident, lambda value: os._exit(71))
    elif mode == 'one_file':
        unlink = safe_paths.os.unlink

        def one_file(name, *args, **kwargs):
            unlink(name, *args, **kwargs)
            os._exit(72)
        safe_paths.os.unlink = one_file
        store.delete(ident, archive.purge_document)
    elif mode == 'files_done':
        fsync = safe_paths.os.fsync

        def files_done(fd):
            fsync(fd)
            os._exit(73)
        safe_paths.os.fsync = files_done
        store.delete(ident, archive.purge_document)
    else:
        store.delete(ident, archive.purge_document)
        os._exit(74)
