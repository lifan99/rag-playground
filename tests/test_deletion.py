from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Deletion fault/concurrency checks use temporary, synthetic data exclusively."""
import asyncio
import httpx
import os
import copy
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4
from fastapi.testclient import TestClient
from rag_app.api import create_app
from rag_app.documents.records import ServiceError, Store
from rag_app.documents import processing
from rag_app.tracing import TraceArchive
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply

class DocumentDeletionTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rag-delete-test-')
        self.root = Path(self.tmp.name)
        self.model_handler = lambda request: self.fail('Unexpected model request')
        self.app = create_app(self.root, generation_enabled=False,
                              model_transport=httpx.MockTransport(lambda request: self.model_handler(request)))
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.store, self.traces = (self.app.state.store, self.app.state.traces)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def ready(self, indexed=True, pages=None):
        ident = self.store.ingest(pdf_bytes(pages), 'synthetic.pdf')['document_id']
        if indexed:
            rebuild(self.store, [ident])
        return ident

    def delete(self, ident):
        return self.client.request('DELETE', '/documents/' + ident, json={})

    def trace(self, ident):
        response = self.client.post('/search', json={'question': 'ZX768 proxy timeout', 'document_ids': [ident]})
        self.assertEqual(response.status_code, 200, response.text)
        return response.headers['X-Trace-ID']

    def counts(self, ident):
        with self.store.connection() as conn:
            return {name: conn.execute(f'SELECT count(*) FROM {name} WHERE document_id=?', (ident,)).fetchone()[0] for name in ['documents', 'pages', 'chunks']}

    def test_delete_removes_all_resources_and_associated_traces_only(self):
        ident, other = (self.ready(), self.ready())
        trace_id, keep_trace = (self.trace(ident), self.trace(other))
        original_other = (self.store.originals / (other + '.pdf')).read_bytes()
        response = self.delete(ident)
        self.assertEqual(response.json(), {'document_id': ident, 'status': 'deleted', 'already_deleted': False})
        self.assertEqual(self.counts(ident), {'documents': 0, 'pages': 0, 'chunks': 0})
        self.assertFalse((self.store.originals / (ident + '.pdf')).exists())
        self.assertEqual((self.store.originals / (other + '.pdf')).read_bytes(), original_other)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM chunks_fts WHERE rowid NOT IN (SELECT chunk_id FROM chunks)').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT state FROM document_deletions WHERE document_id=?', (ident,)).fetchone()[0], 'complete')
        for suffix in ['', '/pages/2', '/file']:
            self.assertEqual(self.client.get('/documents/' + ident + suffix).status_code, 410)
        self.assertEqual(self.client.post('/documents/' + ident + '/index', json={}).status_code, 410)
        self.assertEqual(self.client.post('/search', json={'question': 'ZX768', 'document_ids': [ident]}).status_code, 410)
        for suffix in ['', '/export']:
            self.assertEqual(self.client.get('/query-traces/' + trace_id + suffix).status_code, 404)
        self.assertEqual(self.client.get('/query-traces/' + keep_trace).status_code, 200)
        self.assertTrue(self.store.get(other)['queryable'])

    def test_unknown_and_repeated_delete_are_explicit_and_idempotent(self):
        self.assertEqual(self.delete(str(uuid4())).status_code, 404)
        ident = self.ready()
        self.assertEqual(self.delete(ident).status_code, 200)
        self.assertTrue(self.delete(ident).json()['already_deleted'])

    def test_missing_original_and_failed_parse_can_be_deleted(self):
        ident = self.ready()
        (self.store.originals / (ident + '.pdf')).unlink()
        self.assertEqual(self.delete(ident).status_code, 200)
        failed = self.client.post('/documents', files={'file': ('bad.pdf', b'not PDF', 'application/pdf')}).json()['document_id']
        self.assertEqual(self.delete(failed).status_code, 200)

    def test_busy_persisted_states_do_not_begin_deletion(self):
        for field, value in [('status', 'received'), ('index_status', 'indexing')]:
            with self.subTest(field=field):
                ident = self.ready()
                with self.store.connection() as conn:
                    conn.execute(f'UPDATE documents SET {field}=? WHERE document_id=?', (value, ident))
                response = self.delete(ident)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['error']['code'], 'DOCUMENT_BUSY')
                self.assertFalse(self.store.has_deleted_documents({ident}))
                self.assertTrue((self.store.originals / (ident + '.pdf')).exists())

    def test_strict_id_body_and_local_protection(self):
        ident = self.ready()
        for bad in ['bad', ident.upper(), '{' + ident + '}']:
            self.assertEqual(self.delete(bad).status_code, 422)
        self.assertEqual(self.client.request('DELETE', '/documents/' + ident, json={'extra': 1}).status_code, 422)
        self.assertEqual(self.client.request('DELETE', '/documents/' + ident, content='{}', headers={'content-type': 'text/plain'}).status_code, 415)
        self.assertEqual(self.client.request('DELETE', '/documents/' + ident, json={}, headers={'origin': 'https://untrusted.invalid'}).status_code, 403)
        self.assertEqual(self.client.request('DELETE', '/documents/' + ident, json={}, headers={'host': 'untrusted.invalid'}).status_code, 403)
        self.assertTrue(self.store.get(ident)['queryable'])

    def test_quarantine_transaction_rolls_back_together_on_failure(self):
        ident = self.ready()
        trace_id = self.trace(ident)
        before = search_index(self.store, 'ZX768 proxy timeout', [ident])
        with self.store.connection() as conn:
            conn.executescript("CREATE TRIGGER reject_delete BEFORE DELETE ON pages BEGIN SELECT RAISE(FAIL,'synthetic private fault'); END;")
        response = self.delete(ident)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error']['code'], 'DELETE_FAILED')
        self.assertFalse(self.store.has_deleted_documents({ident}))
        self.assertEqual(search_index(self.store, 'ZX768 proxy timeout', [ident]), before)
        self.assertEqual(self.client.get('/query-traces/' + trace_id).status_code, 200)
        self.assertTrue((self.store.originals / (ident + '.pdf')).exists())
        with self.store.connection() as conn:
            conn.execute('DROP TRIGGER reject_delete')
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_file_failure_is_pending_not_success_and_retry_completes(self):
        ident = self.ready()
        target = self.store.originals / (ident + '.pdf')
        unlink = os.unlink

        def fail(path, *args, **kwargs):
            if path == ident + '.pdf':
                raise PermissionError('synthetic sensitive path')
            return unlink(path, *args, **kwargs)
        with patch('rag_app.safe_paths.os.unlink', fail):
            response = self.delete(ident)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error']['code'], 'DELETE_PENDING')
        self.assertNotIn('synthetic sensitive', response.text)
        self.assertTrue(target.exists())
        self.assertEqual(self.client.get('/documents/' + ident + '/file').status_code, 410)
        pending = self.store.list()['items'][0]
        self.assertEqual((pending['status'], pending['error']['code'], pending['queryable']), ('failed', 'DELETE_PENDING', False))
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_trace_failure_blocks_export_then_restart_retry_preserves_intent(self):
        ident = self.ready()
        trace_id = self.trace(ident)
        with patch.object(self.traces, 'purge_document', side_effect=OSError('synthetic private record')):
            response = self.delete(ident)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.client.get('/query-traces/' + trace_id + '/export').status_code, 404)
        self.assertTrue((self.store.originals / (ident + '.pdf')).exists())
        recovered = Store(self.root)
        recovered.initialize()
        archive = TraceArchive(self.root / 'traces', blocked_documents=recovered.has_deleted_documents)
        with self.assertRaises(ServiceError) as caught:
            recovered.get(ident)
        self.assertEqual(caught.exception.http_status, 410)
        self.assertEqual(recovered.delete(ident, archive.purge_document)['status'], 'deleted')
        self.assertEqual(self.counts(ident)['documents'], 0)

    def test_final_commit_failure_remains_pending_without_resurrecting_content(self):
        ident = self.ready()
        with self.store.connection() as conn:
            conn.executescript("CREATE TRIGGER reject_final BEFORE DELETE ON documents BEGIN SELECT RAISE(FAIL,'synthetic final failure'); END;")
        response = self.delete(ident)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error']['code'], 'DELETE_PENDING')
        self.assertFalse((self.store.originals / (ident + '.pdf')).exists())
        self.assertEqual(self.counts(ident), {'documents': 1, 'pages': 0, 'chunks': 0})
        self.assertEqual(search_index(self.store, 'ZX768')['citations'], [])
        self.assertEqual(self.client.get('/documents/' + ident).status_code, 410)
        with self.store.connection() as conn:
            conn.execute('DROP TRIGGER reject_final')
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_late_trace_save_cannot_restore_deleted_content(self):
        ident = self.ready()
        trace_id = self.trace(ident)
        record = json.loads(self.traces.read(trace_id))
        record['trace_id'] = str(uuid4())
        self.assertEqual(self.delete(ident).status_code, 200)
        with self.assertRaises(ValueError):
            self.traces.save(record)
        self.assertIsNone(self.traces.read(record['trace_id']))

    def test_pending_archive_writer_cannot_allow_false_completed_delete(self):
        ident = self.ready()
        trace_id = self.trace(ident)
        record = json.loads(self.traces.read(trace_id))
        record['trace_id'] = str(uuid4())
        entered, release = (threading.Event(), threading.Event())
        errors = []
        check = self.traces.blocked_documents

        def paused(ids):
            result = check(ids)
            if threading.current_thread().name == 'late-writer':
                entered.set()
                release.wait(3)
            return result

        def writer():
            try:
                self.traces.save(record)
            except Exception as exc:
                errors.append(exc)
        with patch.object(self.traces, 'blocked_documents', paused):
            thread = threading.Thread(target=writer, name='late-writer')
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                response = self.delete(ident)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['error']['code'], 'DELETE_PENDING')
            finally:
                release.set()
                thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.traces.read(record['trace_id']))
        self.assertEqual(self.delete(ident).status_code, 200)
        with self.traces._connection(readonly=True) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM query_traces WHERE trace_id=?', (record['trace_id'],)).fetchone()[0], 0)

    def test_scope_and_filtered_candidate_traces_are_purged(self):
        ident = self.ready(pages=['alpha alpha'])
        response = self.client.post('/search', json={'question': 'alpha beta'})
        trace_id = response.headers['X-Trace-ID']
        record = json.loads(self.traces.read(trace_id))
        self.assertEqual(record['retrieval']['candidates'][0]['decision'], 'insufficient_term_overlap')
        self.assertEqual(self.delete(ident).status_code, 200)
        self.assertIsNone(self.traces.read(trace_id))

    def test_corrupt_trace_fails_closed_until_explicit_trace_cleanup(self):
        ident = self.ready()
        self.trace(ident)
        bad = str(uuid4())
        with self.traces._connection() as conn:
            conn.execute('INSERT INTO query_traces VALUES(?,?,?)', (bad, '2099-01-01', 'not-json'))
        self.assertEqual(self.delete(ident).status_code, 503)
        self.assertEqual(self.client.request('DELETE', '/query-traces/' + bad, json={}).status_code, 200)
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_old_database_upgrade_only_adds_tombstone_metadata(self):
        ident = self.ready()
        before = self.store.get(ident)
        with self.store.connection() as conn:
            conn.execute('DROP TABLE document_deletions')
            old_schema = conn.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
            old_schema = [tuple(row) for row in old_schema]
        self.store.initialize()
        self.assertEqual(self.store.get(ident), before)
        with self.store.connection() as conn:
            new_schema = [tuple(row) for row in conn.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND name!='document_deletions' ORDER BY name")]
            self.assertEqual(new_schema, old_schema)
            self.assertEqual(conn.execute('SELECT count(*) FROM document_deletions').fetchone()[0], 0)

    def test_processing_and_indexing_are_busy_across_store_instances(self):
        other = Store(self.root)
        with self.store.gate.operation():
            with self.assertRaises(ServiceError) as caught:
                other.delete(str(uuid4()), self.traces.purge_document)
        self.assertEqual(caught.exception.code, 'DOCUMENT_BUSY')

    def test_index_in_flight_is_not_deleted_or_rewritten_later(self):
        import rag_app.documents.records as core
        ident = self.ready(indexed=False)
        entered, release = (threading.Event(), threading.Event())
        errors = []
        original = processing.page_chunks

        def delayed(text, *args, **kwargs):
            entered.set()
            release.wait(3)
            yield from original(text, *args, **kwargs)

        def index():
            try:
                rebuild(self.store, [ident])
            except Exception as exc:
                errors.append(exc)
        with patch('rag_app.retrieval.index.page_chunks', delayed):
            thread = threading.Thread(target=index)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.delete(ident).status_code, 409)
            finally:
                release.set()
                thread.join(3)
        self.assertFalse(errors)
        self.assertTrue(self.store.get(ident)['queryable'])
        self.assertEqual(self.delete(ident).status_code, 200)
        self.assertEqual(self.counts(ident)['chunks'], 0)

    def test_ingest_in_flight_cannot_be_deleted(self):
        import rag_app.documents.records as core
        entered, release = (threading.Event(), threading.Event())
        result = []
        errors = []
        reader = processing.PdfReader

        def delayed(path):
            entered.set()
            release.wait(3)
            return reader(path)

        def ingest():
            try:
                result.append(self.store.ingest(pdf_bytes(), 'inflight.pdf'))
            except Exception as exc:
                errors.append(exc)
        with patch('rag_app.documents.processing.PdfReader', delayed):
            thread = threading.Thread(target=ingest)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                ident = self.store.list()['items'][0]['document_id']
                self.assertEqual(self.delete(ident).status_code, 409)
            finally:
                release.set()
                thread.join(3)
        self.assertFalse(errors)
        self.assertEqual(result[0]['status'], 'parsed')
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_query_in_flight_rejects_deletion_until_result_finishes(self):
        ident = self.ready()
        entered, release = (threading.Event(), threading.Event())
        responses = []

        async def respond(request):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(.01)
            payload = {'outcome': 'answered', **{key: [{'text': 'Synthetic check', 'citation_ids': [1]}] for key in ['possible_causes', 'steps', 'verification']}}
            return httpx.Response(200, json=model_reply(payload))
        self.app.state.generation_enabled = True
        self.model_handler = respond
        configure_model(self.client)
        thread = threading.Thread(target=lambda: responses.append(self.client.post('/ask', json={'question': 'ZX768'})))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.delete(ident).status_code, 409)
        finally:
            release.set()
            thread.join(3)
        self.assertEqual(responses[0].status_code, 200)
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_file_response_holds_operation_lease_through_body(self):
        from starlette.responses import FileResponse
        ident = self.ready()
        entered, release = (threading.Event(), threading.Event())
        responses = []
        original = FileResponse.__call__

        async def delayed(response, scope, receive, send):
            entered.set()
            await asyncio.to_thread(release.wait, 3)
            return await original(response, scope, receive, send)
        with patch.object(FileResponse, '__call__', delayed):
            thread = threading.Thread(target=lambda: responses.append(self.client.get('/documents/' + ident + '/file')))
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.delete(ident).status_code, 409)
            finally:
                release.set()
                thread.join(3)
        self.assertEqual(responses[0].status_code, 200)
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_reads_reject_during_exclusive_delete_and_recover_after(self):
        ident = self.ready()
        with self.store.gate.exclusive():
            self.assertEqual(self.client.get('/documents/' + ident).status_code, 409)
            self.assertEqual(self.client.post('/search', json={'question': 'ZX768'}).status_code, 409)
        self.assertEqual(self.client.get('/documents/' + ident).status_code, 200)
if __name__ == '__main__':
    unittest.main()
