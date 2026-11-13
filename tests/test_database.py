from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Database-design checks use temporary files only, never the user's data directory."""
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
from rag_app.documents.records import Store, now
from tests.fixtures import pdf_bytes

class DatabaseDesignTests(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='rag-schema-test-')
        self.root = Path(self.temporary.name)
        self.store = Store(self.root / 'runtime')
        self.store.initialize()

    def tearDown(self):
        self.temporary.cleanup()

    def insert_record(self, conn, ident=None):
        ident = ident or str(uuid4())
        conn.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,?,'received',?,?)", (ident, 'synthetic.pdf', 100, now(), now()))
        return ident

    def test_documented_sql_matches_runtime_schema(self):
        source = (Path(__file__).resolve().parents[1] / 'docs/database.md').read_text()
        ddl = re.findall('```sql\\s*\\n(.*?)\\n```', source, re.S)[0]
        design = sqlite3.connect(self.root / 'documented.sqlite3')
        try:
            design.executescript(ddl)
            with self.store.connection() as runtime:
                for table in ('documents', 'pages'):
                    self.assertEqual(design.execute(f'PRAGMA table_info({table})').fetchall(), [tuple(row) for row in runtime.execute(f'PRAGMA table_info({table})')])
                    self.assertEqual(design.execute(f'PRAGMA foreign_key_list({table})').fetchall(), [tuple(row) for row in runtime.execute(f'PRAGMA foreign_key_list({table})')])
                for index in ('idx_documents_created', 'idx_documents_status_created', 'idx_chunks_document_page'):
                    self.assertEqual(design.execute(f'PRAGMA index_xinfo({index})').fetchall(), [tuple(row) for row in runtime.execute(f'PRAGMA index_xinfo({index})')])
            self.assertEqual(design.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(design.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        finally:
            design.close()

    def test_primary_foreign_and_not_null_constraints(self):
        with self.store.connection() as conn:
            ident = self.insert_record(conn)
            conn.execute('INSERT INTO pages VALUES(?,1,?)', (ident, 'Page one'))
        for sql, values in [("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,?,100,'received',?,?)", (ident, 'again.pdf', now(), now())), ('INSERT INTO pages VALUES(?,1,?)', (ident, 'Duplicate page')), ('INSERT INTO pages VALUES(?,1,?)', (str(uuid4()), 'Missing parent')), ('INSERT INTO chunks(document_id,page_number,start_offset,end_offset,text) VALUES(?,1,0,1,?)', (str(uuid4()), 'x')), ("INSERT INTO documents(document_id,original_filename,byte_size,status,created_at,updated_at) VALUES(?,NULL,100,'received',?,?)", (str(uuid4()), now(), now()))]:
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                with self.store.connection() as conn:
                    conn.execute(sql, values)
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_page_offsets_fts_join_and_query_indexes(self):
        ident = self.store.ingest(pdf_bytes(), 'synthetic.pdf')['document_id']
        rebuild(self.store, [ident])
        with self.store.connection() as conn:
            row = conn.execute("SELECT ch.document_id,ch.page_number,ch.text,bm25(chunks_fts) AS rank FROM chunks_fts JOIN chunks ch ON ch.chunk_id=chunks_fts.rowid JOIN documents d ON d.document_id=ch.document_id WHERE chunks_fts MATCH ? AND d.status='parsed' AND d.index_status='ready' ORDER BY rank,ch.chunk_id LIMIT 30", ('"zx768"',)).fetchone()
            self.assertEqual((row['document_id'], row['page_number']), (ident, 2))
            for chunk in conn.execute('SELECT * FROM chunks'):
                page = conn.execute('SELECT text FROM pages WHERE document_id=? AND page_number=?', (ident, chunk['page_number'])).fetchone()[0]
                self.assertEqual(chunk['text'], page[chunk['start_offset']:chunk['end_offset']])
            plan = '\n'.join((str(tuple(row)) for row in conn.execute("EXPLAIN QUERY PLAN SELECT * FROM documents WHERE status='parsed' ORDER BY created_at DESC,document_id ASC LIMIT 20")))
            self.assertIn('idx_documents_status_created', plan)
            plan = '\n'.join((str(tuple(row)) for row in conn.execute('EXPLAIN QUERY PLAN SELECT * FROM chunks WHERE document_id=?', (ident,))))
            self.assertIn('idx_chunks_document_page', plan)
            self.assertEqual(conn.execute('SELECT text FROM pages WHERE document_id=? AND page_number=3', (ident,)).fetchone()[0], '')
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_chunk_and_fts_changes_rollback_together(self):
        ident = self.store.ingest(pdf_bytes(), 'synthetic.pdf')['document_id']
        rebuild(self.store, [ident])
        with self.store.connection() as conn:
            before = conn.execute('SELECT count(*) FROM chunks').fetchone()[0]
        with self.assertRaises(RuntimeError):
            with self.store.connection() as conn:
                rowid = conn.execute('INSERT INTO chunks(document_id,page_number,start_offset,end_offset,text) VALUES(?,1,0,1,?)', (ident, 'x')).lastrowid
                conn.execute('INSERT INTO chunks_fts(rowid,search_terms) VALUES(?,?)', (rowid, 'synthetic'))
                raise RuntimeError('Force isolated rollback')
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM chunks').fetchone()[0], before)
            self.assertEqual(conn.execute('SELECT count(*) FROM chunks_fts').fetchone()[0], before)
            self.assertEqual(conn.execute('SELECT count(*) FROM chunks_fts LEFT JOIN chunks ch ON ch.chunk_id=chunks_fts.rowid WHERE ch.chunk_id IS NULL').fetchone()[0], 0)

    def test_documented_service_only_constraint_boundaries(self):
        with self.store.connection() as conn:
            conn.execute("INSERT INTO documents(document_id,original_filename,byte_size,status,metadata_json,created_at,updated_at) VALUES(NULL,'only-in-isolated-test.pdf',-1,'not-a-valid-state','not-json',?,?)", (now(), now()))
            self.assertEqual(conn.execute('SELECT count(*) FROM documents WHERE document_id IS NULL').fetchone()[0], 1)
        self.assertRegex(now(), '\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}\\.\\d{6}Z$')
if __name__ == '__main__':
    unittest.main()
