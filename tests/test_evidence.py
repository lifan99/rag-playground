from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Evidence identity and additive upgrades, using only synthetic temporary data."""
from contextlib import contextmanager
from hashlib import sha256
import copy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from rag_app.documents.records import Store, ServiceError
from rag_app.config import ChunkingSpec
from rag_app.documents.evidence import canonical_json, make_parser_spec, make_revision, make_span_id, make_chunking_id, make_chunk_uid, text_sha256, decode_profile
from rag_app.tracing import QueryTrace, TraceArchive, fingerprint
from rag_app.documents.evidence import candidate_record
from tests.fixtures import pdf_bytes

class EvidenceTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rag-evidence-')
        self.store = Store(Path(self.tmp.name))
        self.store.initialize()

    def tearDown(self):
        self.tmp.cleanup()

    def ready(self, content=None):
        ident = self.store.ingest(content or pdf_bytes(), 'fixture.pdf')['document_id']
        rebuild(self.store, [ident])
        return ident

    def observed(self, ident):
        trace = {'candidates': []}
        result = search_index(self.store, 'ZX768 proxy', [ident], trace=trace)
        return (result, trace)

    def snapshot(self):
        with self.store.connection() as c:
            return {name: [tuple(row) for row in c.execute(f'SELECT {('rowid,' if name == 'chunks_fts' else '')}* FROM {name} ORDER BY rowid')] for name in ['documents', 'pages', 'chunks', 'chunks_fts', 'document_deletions']}

    def test_identity_dependencies_are_deterministic_and_do_not_merge_sources(self):
        parser = make_parser_spec()
        manifest = [[1, text_sha256('same')], [2, text_sha256('')]]
        source = sha256(b'original').hexdigest()
        revision = make_revision('source-a', source, parser, manifest)
        self.assertEqual(revision, make_revision('source-a', source, dict(reversed(list(parser.items()))), manifest))
        variations = [make_revision('source-b', source, parser, manifest), make_revision('source-a', sha256(b'other').hexdigest(), parser, manifest), make_revision('source-a', source, {**parser, 'version': 'other'}, manifest), make_revision('source-a', source, parser, [[1, text_sha256('changed')], [2, text_sha256('')]])]
        self.assertTrue(all((other != revision for other in variations)))
        span = make_span_id(revision, 1, manifest[0][1], 0, 4)
        uid = make_chunk_uid(revision, make_chunking_id(ChunkingSpec().as_dict()), span)
        self.assertNotEqual(uid, make_chunk_uid(revision, make_chunking_id(ChunkingSpec(901, 120).as_dict()), span))
        self.assertNotEqual(span, make_span_id(revision, 1, manifest[0][1], 4, 8))
        one, two = (self.ready(), self.ready())
        with self.store.connection() as c:
            profiles = c.execute('SELECT source_sha256,revision_id,page_manifest_json FROM document_evidence ORDER BY document_id').fetchall()
        self.assertEqual(profiles[0]['source_sha256'], profiles[1]['source_sha256'])
        self.assertNotEqual(profiles[0]['revision_id'], profiles[1]['revision_id'])
        self.assertEqual(json.loads(profiles[0]['page_manifest_json'])[-1], [3, text_sha256('')])

    def test_recorded_identity_matches_stored_span_and_decodes_once_per_document(self):
        ident = self.ready(pdf_bytes(['ZX768 proxy ' * 200]))
        with patch('rag_app.retrieval.search.decode_profile', wraps=decode_profile) as decode:
            result, trace = self.observed(ident)
        self.assertEqual(decode.call_count, 1)
        self.assertGreater(len(trace['candidates']), 1)
        for candidate in trace['candidates']:
            identity = candidate['identity']
            self.assertEqual(identity['identity_status'], 'recorded')
            self.assertEqual(identity['source_id'], ident)
            self.assertTrue(identity['chunk_uid'].startswith('chunk1:'))
            self.assertEqual(candidate['span_status'], 'verified_stored_offsets')
        self.assertEqual(len({c['identity']['span_id'] for c in trace['candidates']}), len(trace['candidates']))
        self.assertEqual(result, search_index(self.store, 'ZX768 proxy', [ident]))

    def test_unicode_repeated_offsets_and_invalid_span_are_not_guessed(self):
        page = '中文重复中文重复'
        manifest = [[1, text_sha256(page)]]
        parser = make_parser_spec()
        source = sha256(b'pdf').hexdigest()
        revision = make_revision('s', source, parser, manifest)
        row = {'document_id': 's', 'evidence_document_id': 's', 'identity_version': 1, 'source_sha256': source, 'parser_spec_json': canonical_json(parser), 'page_manifest_json': canonical_json(manifest), 'revision_id': revision, 'chunking_spec_json': canonical_json(ChunkingSpec().as_dict()), 'page_text': page, 'start_offset': 4, 'end_offset': 8, 'text': '中文重复', 'rank': 0.0, 'page_number': 1, 'chunk_id': 1}
        profile = decode_profile(row)
        observed = candidate_record(row, 1, profile)
        self.assertEqual(observed['identity']['span_id'], make_span_id(revision, 1, text_sha256(page), 4, 8))
        malformed_page = candidate_record({**row, 'page_number': '1'}, 1, profile)
        self.assertEqual(malformed_page['identity']['identity_status'], 'invalid')
        self.assertIsNone(malformed_page['identity']['chunk_uid'])
        for start, end in [(-1, 3), (4, 9), (4, 4), (0, 3)]:
            with self.subTest(start=start, end=end):
                item = candidate_record({**row, 'start_offset': start, 'end_offset': end}, 1, profile)
                self.assertEqual(item['identity']['identity_status'], 'invalid')
                self.assertIsNone(item['identity']['chunk_uid'])

    def test_legacy_upgrade_preserves_old_data_and_first_index_does_not_invent_history(self):
        ready = self.ready()
        unindexed = self.store.ingest(pdf_bytes(), 'legacy.pdf')['document_id']
        with self.store.connection() as c:
            c.execute('DROP TABLE document_evidence')
        before = self.snapshot()
        with patch('rag_app.documents.processing.PdfReader', side_effect=AssertionError('No background original parsing')):
            self.store.initialize()
            self.store.initialize()
        self.assertEqual(self.snapshot(), before)
        with self.store.connection() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM document_evidence').fetchone()[0], 0)
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
        rebuild(self.store, [unindexed])
        for ident in [ready, unindexed]:
            _, trace = self.observed(ident)
            for candidate in trace['candidates']:
                identity = candidate['identity']
                self.assertEqual(identity['identity_status'], 'legacy_unrecorded')
                self.assertTrue(identity['span_id'].startswith('lspan1:'))
                for key in ['source_sha256', 'parser_spec_id', 'revision_id', 'chunking_id', 'chunk_uid']:
                    self.assertIsNone(identity[key])

    def test_corrupt_profile_is_rejected_without_fabricating_legacy_identity(self):
        ident = self.ready()
        expected = search_index(self.store, 'ZX768 proxy', [ident])
        with self.store.connection() as c:
            original = dict(c.execute('SELECT * FROM document_evidence WHERE document_id=?', (ident,)).fetchone())
        for column, value, reason in [('parser_spec_json', 'bad-json', 'invalid_profile_json'), ('revision_id', 'rev1:wrong', 'revision_mismatch'), ('page_manifest_json', '[]', 'invalid_profile_fields'), ('chunking_spec_json', '{}', 'invalid_chunking_spec'), ('identity_version', 2, 'unsupported_identity_version')]:
            with self.subTest(column=column):
                with self.store.connection() as c:
                    c.execute('PRAGMA ignore_check_constraints=ON')
                    c.execute(f'UPDATE document_evidence SET {column}=? WHERE document_id=?', (value, ident))
                with self.assertRaises(ServiceError) as failure:
                    self.observed(ident)
                self.assertEqual(failure.exception.code, 'SOURCE_IDENTITY_INVALID')
                with self.store.connection() as c:
                    c.execute(f'UPDATE document_evidence SET {column}=? WHERE document_id=?', (original[column], ident))

    def test_changed_page_hash_cannot_receive_old_revision_uid(self):
        ident = self.ready()
        expected = search_index(self.store, 'ZX768 proxy', [ident])
        with self.store.connection() as c:
            c.execute("UPDATE pages SET text=text || ' changed' WHERE document_id=? AND page_number=2", (ident,))
        with self.assertRaises(ServiceError) as failure:
            self.observed(ident)
        self.assertEqual(failure.exception.code, 'SOURCE_IDENTITY_INVALID')

    def test_ingest_archive_and_pages_commit_or_rollback_together(self):
        with self.store.connection() as c:
            c.executescript("CREATE TRIGGER reject_profile BEFORE INSERT ON document_evidence BEGIN SELECT RAISE(FAIL,'synthetic'); END;")
        with self.assertRaises(ServiceError) as error:
            self.store.ingest(pdf_bytes(), 'fixture.pdf')
        self.assertEqual(error.exception.code, 'PERSIST_FAILED')
        with self.store.connection() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM pages').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM document_evidence').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT status FROM documents').fetchone()[0], 'failed')

    def test_index_chunk_config_rolls_back_with_fts_then_retry_records_actual_config(self):
        ident = self.store.ingest(pdf_bytes(), 'fixture.pdf')['document_id']
        with self.store.connection() as c:
            c.executescript("CREATE TRIGGER reject_ready BEFORE UPDATE OF index_status ON documents WHEN NEW.index_status='ready' BEGIN SELECT RAISE(FAIL,'synthetic'); END;")
        with self.assertRaises(ServiceError):
            rebuild(self.store, [ident])
        with self.store.connection() as c:
            self.assertIsNone(c.execute('SELECT chunking_spec_json FROM document_evidence').fetchone()[0])
            self.assertEqual(c.execute('SELECT count(*) FROM chunks').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM chunks_fts').fetchone()[0], 0)
            c.execute('DROP TRIGGER reject_ready')
        custom = Store(self.store.root, chunking=ChunkingSpec(80, 10))
        rebuild(custom, [ident])
        with custom.connection() as c:
            self.assertEqual(json.loads(c.execute('SELECT chunking_spec_json FROM document_evidence').fetchone()[0]), custom.chunking.as_dict())

    def test_pending_delete_removes_profile_before_files_and_final_cascade(self):
        ident = self.ready()
        with patch('rag_app.documents.records.unlink_originals', side_effect=OSError('synthetic')):
            with self.assertRaises(ServiceError) as error:
                self.store.delete(ident, lambda ident: 0)
        self.assertEqual(error.exception.code, 'DELETE_PENDING')
        with self.store.connection() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM document_evidence').fetchone()[0], 0)
        self.store.delete(ident, lambda ident: 0)
        with self.store.connection() as c:
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_bad_existing_table_is_rejected_without_rebuilding_or_altering_old_rows(self):
        self.ready()
        before = self.snapshot()
        with self.store.connection() as c:
            c.execute('DROP TABLE document_evidence')
            c.execute('CREATE TABLE document_evidence (document_id TEXT)')
            c.execute("INSERT INTO document_evidence VALUES('sentinel')")
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.initialize()
        self.assertEqual(self.snapshot(), before)
        with self.store.connection() as c:
            self.assertEqual(c.execute('SELECT * FROM document_evidence').fetchone()[0], 'sentinel')

    def test_additive_table_creation_failure_keeps_old_data(self):
        self.ready()
        with self.store.connection() as c:
            c.execute('DROP TABLE document_evidence')
        before = self.snapshot()

        class DeniedStore(Store):

            @contextmanager
            def connection(self):
                with super().connection() as c:
                    c.set_authorizer(lambda action, name, *rest: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_TABLE and name == 'document_evidence' else sqlite3.SQLITE_OK)
                    yield c
        with self.assertRaises(sqlite3.DatabaseError):
            DeniedStore(self.store.root).initialize()
        self.assertEqual(self.snapshot(), before)

    def test_old_trace_without_identity_remains_readable(self):
        ident = self.ready()
        record = QueryTrace('/search')
        record.bind('ZX768 proxy', [ident])
        result = search_index(self.store, 'ZX768 proxy', [ident], trace=record.record['retrieval'])
        record.record['retrieval']['result'] = result
        for candidate in record.record['retrieval']['candidates']:
            candidate.pop('identity')
        record.record['retrieval']['candidate_snapshot_sha256'] = fingerprint([{k: v for k, v in c.items() if k not in {'decision', 'citation_id', 'overlap_terms'}} for c in record.record['retrieval']['candidates']])
        archive = TraceArchive(self.store.root / 'traces', blocked_documents=self.store.has_deleted_documents)
        archive.save(record.finish(200))
        self.assertIsNotNone(archive.read(record.ident))
