from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Astra v1 deletion contract: fixed paths, durable intent and recovery."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from fastapi.testclient import TestClient
from rag_app.api import create_app
from rag_app.documents.records import Store
from rag_app.tracing import QueryTrace, TraceArchive
from tests.fixtures import pdf_bytes

class DeletionContractTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rag-contract-')
        self.root = Path(self.tmp.name)
        self.app = create_app(self.root, generation_enabled=False)
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.store, self.archive = (self.app.state.store, self.app.state.traces)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def ready(self):
        ident = self.store.ingest(pdf_bytes(), 'same-name.pdf')['document_id']
        rebuild(self.store, [ident])
        return ident

    def delete(self, ident):
        return self.client.request('DELETE', '/documents/' + ident, json={})

    def trace(self, ident):
        response = self.client.post('/search', json={'question': 'ZX768', 'document_ids': [ident]})
        return response.headers['X-Trace-ID']

    def test_originals_parent_symlink_preserves_external_sentinel_and_true_file(self):
        ident = self.ready()
        real = self.root / 'actual-originals'
        self.store.originals.rename(real)
        outside = self.root / 'external-sentinel'
        outside.mkdir()
        sentinel = outside / (ident + '.pdf')
        sentinel.write_bytes(b'synthetic sentinel')
        self.store.originals.symlink_to(outside, target_is_directory=True)
        try:
            response = self.delete(ident)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['error']['code'], 'DELETE_PENDING')
            self.assertEqual(sentinel.read_bytes(), b'synthetic sentinel')
            self.assertTrue((real / (ident + '.pdf')).exists())
            self.assertEqual(self.store.deletion_status(ident)['state'], 'pending')
        finally:
            self.store.originals.unlink()
            real.rename(self.store.originals)
        self.assertEqual(self.delete(ident).status_code, 200)
        self.assertTrue(sentinel.exists())

    def test_replaced_regular_directory_is_not_mistaken_for_missing_files(self):
        ident = self.ready()
        real = self.root / 'actual-originals'
        self.store.originals.rename(real)
        self.store.originals.mkdir()
        sentinel = self.store.originals / (ident + '.pdf')
        sentinel.write_bytes(b'replacement')
        try:
            self.assertEqual(self.delete(ident).status_code, 503)
            self.assertEqual(sentinel.read_bytes(), b'replacement')
            self.assertTrue((real / (ident + '.pdf')).exists())
        finally:
            sentinel.unlink()
            self.store.originals.rmdir()
            real.rename(self.store.originals)
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_file_symlink_unlinks_link_only_and_directory_target_fails(self):
        ident = self.ready()
        outside = self.root / 'outside-file'
        outside.write_bytes(b'sentinel')
        original = self.store.originals / (ident + '.pdf')
        original.unlink()
        original.symlink_to(outside)
        self.assertEqual(self.delete(ident).status_code, 200)
        self.assertEqual(outside.read_bytes(), b'sentinel')
        second = self.ready()
        original = self.store.originals / (second + '.pdf')
        original.unlink()
        original.mkdir()
        self.assertEqual(self.delete(second).status_code, 503)
        self.assertTrue(original.is_dir())
        original.rmdir()
        self.assertEqual(self.delete(second).status_code, 200)

    def test_directory_fsync_failure_stays_pending_then_retries(self):
        ident = self.ready()
        with patch('rag_app.safe_paths.os.fsync', side_effect=OSError('synthetic fsync fault')):
            response = self.delete(ident)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['deletion_state'], 'pending')
        self.assertTrue(response.json()['retryable'])
        self.assertEqual(self.store.deletion_status(ident)['state'], 'pending')
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_archive_parent_symlink_is_not_purged_or_exported(self):
        ident = self.ready()
        trace_id = self.trace(ident)
        real = self.root / 'actual-traces'
        self.archive.root.rename(real)
        outside = TraceArchive(self.root / 'outside-traces')
        foreign = QueryTrace('/search').finish(200)
        outside.save(foreign)
        self.archive.root.symlink_to(outside.root, target_is_directory=True)
        try:
            self.assertEqual(self.delete(ident).status_code, 503)
            self.assertEqual(self.client.get('/query-traces/' + trace_id + '/export').status_code, 503)
            self.assertIsNotNone(outside.read(foreign['trace_id']))
        finally:
            self.archive.root.unlink()
            real.rename(self.archive.root)
        self.assertEqual(self.delete(ident).status_code, 200)
        self.assertIsNotNone(outside.read(foreign['trace_id']))

    def test_configured_root_symlink_is_rejected_without_following_it(self):
        outside = self.root / 'outside'
        outside.mkdir()
        link = self.root / 'linked'
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            Store(link).initialize()
        self.assertEqual(list(outside.iterdir()), [])
        archive = TraceArchive(link / 'traces')
        with self.assertRaises(OSError):
            archive.save(QueryTrace('/search').finish(200))
        self.assertEqual(list(outside.iterdir()), [])

    def test_sqlite_commits_use_full_synchronous(self):
        ident = self.ready()
        self.trace(ident)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('PRAGMA synchronous').fetchone()[0], 2)
        with self.archive._connection() as conn:
            self.assertEqual(conn.execute('PRAGMA synchronous').fetchone()[0], 2)

    def test_same_name_content_other_document_snapshot_is_unchanged(self):
        ident, other = (self.ready(), self.ready())
        before = self.store.get(other)
        with self.store.connection() as conn:
            rows = {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} WHERE document_id=?', (other,))] for table in ['pages', 'chunks', 'source_units', 'document_evidence']}
            target_chunks = [row[0] for row in conn.execute('SELECT chunk_id FROM chunks WHERE document_id=?', (ident,))]
        original = (self.store.originals / (other + '.pdf')).read_bytes()
        result = search_index(self.store, 'ZX768', [other])
        self.assertEqual(self.delete(ident).status_code, 200)
        after = self.store.get(other)
        self.assertEqual(before['provenance'].pop('same_bytes_other_documents'), 1)
        self.assertEqual(after['provenance'].pop('same_bytes_other_documents'), 0)
        self.assertEqual(after, before)
        self.assertEqual((self.store.originals / (other + '.pdf')).read_bytes(), original)
        self.assertEqual(search_index(self.store, 'ZX768', [other]), result)
        with self.store.connection() as conn:
            for table, expected in rows.items():
                self.assertEqual([tuple(row) for row in conn.execute(f'SELECT * FROM {table} WHERE document_id=?', (other,))], expected)
            for chunk in target_chunks:
                self.assertIsNone(conn.execute('SELECT rowid FROM chunks_fts WHERE rowid=?', (chunk,)).fetchone())
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_readonly_state_pending_complete_unknown_and_openapi(self):
        ident = self.ready()
        self.assertEqual(self.client.get('/document-deletions/' + ident).status_code, 404)
        self.assertEqual(self.client.get('/document-deletions/BAD').status_code, 422)
        with patch.object(self.archive, 'purge_document', side_effect=OSError('synthetic')):
            self.delete(ident)
        status = self.client.get('/document-deletions/' + ident)
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()['state'], 'pending')
        self.assertEqual(self.client.get('/document-deletions/' + ident).json(), status.json())
        self.assertEqual(self.client.get('/health').json()['deletion']['pending'], 1)
        self.assertEqual(self.delete(ident).status_code, 200)
        self.assertEqual(self.client.get('/document-deletions/' + ident).json()['state'], 'complete')
        self.assertTrue(self.delete(ident).json()['already_deleted'])
        schema = self.client.get('/openapi.json').json()
        self.assertEqual(schema['paths']['/document-deletions/{ident}']['get']['responses']['200']['content']['application/json']['schema']['$ref'], '#/components/schemas/DeletionStateResponse')

    def test_startup_continues_accepted_pending_and_failure_does_not_hide_other_items(self):
        one, two = (self.ready(), self.ready())
        with patch.object(self.archive, 'purge_document', side_effect=OSError('synthetic')):
            self.delete(one)
            self.delete(two)
        unlink = os.unlink

        def fail_one(name, *args, **kwargs):
            if name == one + '.pdf':
                raise PermissionError('synthetic')
            return unlink(name, *args, **kwargs)
        with patch('rag_app.safe_paths.os.unlink', fail_one):
            with TestClient(create_app(self.root, generation_enabled=False)) as client:
                self.assertEqual(client.get('/document-deletions/' + one).json()['state'], 'pending')
                self.assertEqual(client.get('/document-deletions/' + two).json()['state'], 'complete')
                self.assertEqual(client.get('/health').json()['deletion']['pending'], 1)
        with TestClient(create_app(self.root, generation_enabled=False)) as client:
            self.assertEqual(client.get('/document-deletions/' + one).json()['state'], 'complete')

    def test_incompatible_existing_deletion_table_fails_without_rewriting_it(self):
        root = self.root / 'incompatible'
        root.mkdir()
        with sqlite3.connect(root / 'knowledge.sqlite3') as conn:
            conn.execute('CREATE TABLE document_deletions (document_id TEXT PRIMARY KEY,state TEXT,created_at TEXT,updated_at TEXT)')
        with self.assertRaises(sqlite3.DatabaseError):
            Store(root).initialize()
        with sqlite3.connect(root / 'knowledge.sqlite3') as conn:
            self.assertNotIn('CHECK', conn.execute("SELECT sql FROM sqlite_master WHERE name='document_deletions'").fetchone()[0])

    def test_unknown_trace_formats_cannot_be_exported_or_declared_unrelated(self):
        ident = self.ready()
        trace_id = self.trace(ident)
        valid = json.loads(self.archive.read(trace_id))
        cases = [[], {'schema_version': 'unknown'}, dict(valid, schema_version='rag-query-trace/999'), dict(valid, document_ids={'bad': ident})]
        bad = copy.deepcopy(valid)
        bad['retrieval']['candidates'][0]['document_id'] = [ident]
        cases.append(bad)
        for record in cases:
            with self.subTest(root_type=type(record).__name__):
                with self.archive._connection() as conn:
                    conn.execute('UPDATE query_traces SET record=? WHERE trace_id=?', (json.dumps(record), trace_id))
                response = self.client.get('/query-traces/' + trace_id + '/export')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['error']['code'], 'TRACE_UNAVAILABLE')
                self.assertEqual(self.delete(ident).status_code, 503)
        self.assertEqual(self.store.deletion_status(ident)['state'], 'pending')
        self.assertEqual(self.client.request('DELETE', '/query-traces/' + trace_id, json={}).status_code, 200)
        self.assertEqual(self.delete(ident).status_code, 200)

    def test_all_v1_reference_branches_and_mixed_trace_are_purged(self):
        one, two = (self.ready(), self.ready())
        # Seed a full legacy trace, then save each variant through the
        # default text-free writer. References must survive the projection.
        with patch.object(self.archive, 'detailed', True):
            trace_id = self.trace(two)
            valid = json.loads(self.archive.read(trace_id))
        for branch in ['scope', 'candidate', 'retrieval', 'generation', 'business']:
            record = copy.deepcopy(valid)
            record['trace_id'] = str(uuid4())
            if branch == 'scope':
                record['document_ids'] = [one, two]
            if branch == 'candidate':
                record['retrieval']['candidates'][0]['document_id'] = one
            if branch == 'retrieval':
                record['retrieval']['result']['citations'][0]['document_id'] = one
            if branch == 'generation':
                record['generation']['response'] = copy.deepcopy(record['retrieval']['result'])
                record['generation']['response']['citations'][0]['document_id'] = one
            if branch == 'business':
                record['business_response']['citations'][0]['document_id'] = one
            self.archive.save(record)
        self.assertEqual(self.delete(one).status_code, 200)
        with self.archive._connection(readonly=True) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM query_traces').fetchone()[0], 1)
        self.assertIsNotNone(self.archive.read(trace_id))

    def test_both_deletes_reject_large_body_and_local_boundary_before_mutation(self):
        ident = self.ready()
        trace = self.trace(ident)
        for url in ['/documents/' + ident, '/query-traces/' + trace]:
            self.assertEqual(self.client.request('DELETE', url, content='x' * 32769, headers={'content-type': 'application/json'}).status_code, 413)
            self.assertEqual(self.client.request('DELETE', url, json={}, headers={'origin': 'https://untrusted.invalid'}).status_code, 403)
            self.assertEqual(self.client.request('DELETE', url, json={}, headers={'host': 'untrusted.invalid'}).status_code, 403)
            self.assertEqual(self.client.request('DELETE', url, content='{}', headers={'content-type': 'text/plain'}).status_code, 415)
            self.assertEqual(self.client.request('DELETE', url, json={'unexpected': 1}).status_code, 422)
        self.assertFalse(self.store.has_deleted_documents({ident}))
        self.assertIsNotNone(self.archive.read(trace))

    def test_cross_process_crashes_and_startup_recovery(self):
        probe = Path(__file__).with_name('deletion_crash_probe.py')
        for index, mode in enumerate(['precommit', 'quarantine', 'one_file', 'files_done', 'complete']):
            with self.subTest(mode=mode):
                root = self.root / ('process-' + mode)
                env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': os.environ['HOME'], 'TMPDIR': tempfile.gettempdir(), 'PYTHONDONTWRITEBYTECODE': '1', 'RAG_ENABLE_GENERATION': '0'}
                crashed = subprocess.run([sys.executable, str(probe), mode, str(root)], env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(crashed.returncode, 70 + index, crashed.stderr)
                recovered = subprocess.run([sys.executable, str(probe), 'recover', str(root)], env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                result = json.loads((root / 'recovery-result.json').read_text())
                if mode == 'precommit':
                    self.assertEqual(result['status_http'], 404)
                    self.assertEqual(result['document_http'], 200)
                    self.assertTrue(result['pdf_exists'])
                else:
                    self.assertEqual(result['state'], 'complete')
                    self.assertEqual(result['document_http'], 410)
                    self.assertFalse(result['pdf_exists'])
                    self.assertFalse(result['part_exists'])
                self.assertEqual(result['pending'], 0)
if __name__ == '__main__':
    unittest.main()
