"""Compatibility, rollback and recovery for synthetic multi-format storage."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from evaluation import recovery_audit
from rag_app.api import create_app
from rag_app.documents.evidence import canonical_json, make_parser_spec, make_revision, text_sha256
from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.retrieval.index import rebuild
from tests import test_recovery_audit as audit_fixtures
from tests.fixtures import pdf_bytes
from tests.test_multiformat_ingestion import report_docx


class MultiFormatStorageTests(unittest.TestCase):
    def test_existing_pdf_archive_keeps_its_evidence_index_and_original(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        store = Store(directory)
        store.initialize()
        ident = str(uuid4())
        pages = ['Cover', 'Atlas ZQ771 metric was 42.']
        original = pdf_bytes(pages)
        (store.originals / (ident + '.pdf')).write_bytes(original)

        # Build the pre-multiformat archive directly in its bdee36a representation.
        metadata = canonical_json({'source_path': f'data/originals/{ident}.pdf', 'total_pages': 2,
                                   'title': 'Synthetic support fixture', 'author': None})
        digest = sha256(original).hexdigest()
        parser = make_parser_spec()
        manifest = [[i, text_sha256(text)] for i, text in enumerate(pages, 1)]
        revision = make_revision(ident, digest, parser, manifest)
        with store.connection() as db:
            db.execute('DROP TABLE source_units')
            db.execute("""INSERT INTO documents
                (document_id, original_filename, byte_size, status, page_count, text, metadata_json,
                 document_version, created_at, updated_at)
                VALUES (?, 'atlas.pdf', ?, 'parsed', 2, ?, ?, 'v1', '2025-01-01', '2025-01-01')""",
                       (ident, len(original), '\n\n'.join(pages), metadata))
            db.executemany('INSERT INTO pages VALUES(?,?,?)',
                           [(ident, i, text) for i, text in enumerate(pages, 1)])
            db.execute('INSERT INTO document_evidence VALUES(?,1,?,?,?,?,NULL)',
                       (ident, digest, canonical_json(parser), canonical_json(manifest), revision))
        rebuild(store, [ident])
        with store.connection() as db:
            archived_evidence = tuple(db.execute('SELECT * FROM document_evidence').fetchone())

        app = create_app(directory, generation_enabled=False)
        client = self.enterContext(TestClient(app))
        url = '/documents/' + ident
        page = client.get(url + '/pages/2')
        self.assertEqual(page.status_code, 200, page.text)
        page = page.json()
        self.assertEqual(page['source_unit'], {'kind': 'page', 'label': '第 2 页',
                                              'locator': {'page': 2}, 'quality': 'unassessed'})
        self.assertEqual(page['text'], pages[1])
        self.assertEqual(page['document']['metadata']['quality_counts'], {})
        self.assertEqual(page['document']['provenance']['revision_id'], revision)
        download = client.get(url + '/file')
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, original)
        found = client.get('/library/' + ident + '/find', params={'q': 'ZQ771'})
        self.assertEqual(found.status_code, 200, found.text)
        hit, = found.json()['items']
        self.assertEqual((hit['page_number'], hit['start_offset'], hit['match']), (2, 6, 'ZQ771'))
        result = client.post('/search', json={'question': 'ZQ771 metric', 'document_ids': [ident]})
        self.assertEqual(result.status_code, 200, result.text)
        citation = result.json()['citations'][0]
        self.assertEqual((citation['document_id'], citation['document_version'], citation['page_number']),
                         (ident, 'v1', 2))
        self.assertIn('42', citation['quote'])
        with store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_units').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT metadata_json FROM documents').fetchone()[0], metadata)
            self.assertEqual(tuple(db.execute('SELECT * FROM document_evidence').fetchone()), archived_evidence)

    def test_second_unit_failure_rolls_back_word_and_removes_original(self):
        store = Store(Path(self.enterContext(TemporaryDirectory())))
        store.initialize()
        with store.connection() as db:
            db.execute("""CREATE TRIGGER fail_second_unit BEFORE INSERT ON source_units
                          WHEN NEW.page_number=2 BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        with self.assertRaises(ServiceError) as caught:
            store.ingest(report_docx(), 'report.docx')
        self.assertEqual(caught.exception.code, 'PERSIST_FAILED')
        ident = caught.exception.document_id
        self.assertIsNotNone(ident)
        with store.connection() as db:
            row = db.execute('SELECT status, page_count, metadata_json, text FROM documents WHERE document_id=?',
                             (ident,)).fetchone()
            self.assertEqual(tuple(row), ('failed', None, None, None))
            for table in ('pages', 'source_units', 'document_evidence', 'chunks'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table} WHERE document_id=?',
                                            (ident,)).fetchone()[0], 0, table)
        self.assertEqual(list(store.originals.iterdir()), [])

    def test_lost_word_commit_ack_preserves_original_even_if_confirmation_is_unavailable(self):
        content = report_docx()
        for can_confirm in (True, False):
            with self.subTest(can_confirm=can_confirm), TemporaryDirectory() as directory:
                store = Store(Path(directory))
                store.initialize()
                connection = store.connection
                sqlite_connect = sqlite3.connect
                injected = False

                @contextmanager
                def lose_parse_ack():
                    nonlocal injected
                    with connection() as active:
                        yield active
                        parsed = active.in_transaction and active.execute(
                            "SELECT 1 FROM documents WHERE status='parsed'").fetchone()
                    if parsed and not injected:
                        injected = True
                        raise sqlite3.OperationalError('simulated lost commit acknowledgement')

                def connect(*args, **kwargs):
                    if injected and not can_confirm:
                        raise sqlite3.OperationalError('simulated unavailable confirmation')
                    return sqlite_connect(*args, **kwargs)

                with patch.object(store, 'connection', lose_parse_ack), patch('sqlite3.connect', side_effect=connect):
                    if can_confirm:
                        result = store.ingest(content, 'report.docx')
                        self.assertEqual(result['status'], 'parsed')
                        ident = result['document_id']
                    else:
                        with self.assertRaises(ServiceError) as caught:
                            store.ingest(content, 'report.docx')
                        self.assertEqual((caught.exception.http_status, caught.exception.code),
                                         (503, 'UPLOAD_COMMIT_UNCERTAIN'))
                        ident = caught.exception.document_id
                self.assertTrue(injected)
                self.assertEqual((store.originals / (ident + '.docx')).read_bytes(), content)
                self.assertEqual(store.get(ident)['provenance']['source_sha256'], sha256(content).hexdigest())
                self.assertEqual(store.page(ident, 2)['source_unit']['kind'], 'table_row')

    def test_recovery_audit_checks_correct_word_original_and_detects_same_size_version(self):
        fixture = audit_fixtures.RecoveryAuditTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        original = report_docx(east_fy25='21.4')
        revised = report_docx(east_fy25='21.9')
        self.assertEqual(len(original), len(revised))
        self.assertNotEqual(sha256(original).digest(), sha256(revised).digest())
        ident = fixture.store.ingest(original, 'report.docx')['document_id']
        roots = fixture.snapshot()
        clean = fixture.inspect(roots)
        self.assertEqual(clean['inspection_status'], 'complete')
        self.assertEqual(recovery_audit.exit_code(clean), 0, clean['findings'])
        self.assertFalse({'ORIGINAL_MISSING', 'ORIGINAL_ENTRY_UNSUPPORTED'} & fixture.codes(clean))
        folder = roots[0] / 'originals'
        self.assertEqual(clean['components']['originals']['bytes_hashed'],
                         sum(path.stat().st_size for path in folder.iterdir()))

        # Substitute a different valid DOCX with the same size in this disposable snapshot.
        (folder / (ident + '.docx')).write_bytes(revised)
        mismatch = fixture.inspect(roots)
        self.assertEqual(mismatch['inspection_status'], 'complete')
        self.assertEqual(recovery_audit.exit_code(mismatch), 1)
        self.assertIn('ORIGINAL_HASH_MISMATCH', fixture.codes(mismatch))
        self.assertNotIn('ORIGINAL_SIZE_MISMATCH', fixture.codes(mismatch))

    def test_recovery_audit_recognizes_long_markdown_suffix(self):
        fixture = audit_fixtures.RecoveryAuditTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        raw = b'# Compliance\n\nUse the signed record.'
        doc = fixture.store.ingest(raw, 'policy.MARKDOWN')
        self.assertEqual(doc['status'], 'parsed')
        clean = fixture.inspect(fixture.snapshot())
        self.assertEqual(clean['inspection_status'], 'complete')
        self.assertEqual(recovery_audit.exit_code(clean), 0, clean['findings'])
