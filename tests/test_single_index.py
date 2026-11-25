"""Single-index transactions, retrieval and deletion on synthetic data only."""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.retrieval.index import rebuild, status
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes
from tests.test_retrieval_api import FakeEncoder


class SingleIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='rag-atomic-index-');self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name));self.store.initialize()
        self.one=self.store.ingest(pdf_bytes(['ZX768 '+('alpha '*200)+'ZX768 repair']),'one.pdf')['document_id']
        rebuild(self.store)

    def snapshot(self):
        with self.store.connection() as c:
            return {table:[tuple(row) for row in c.execute('SELECT * FROM '+table)] for table in
                    ('chunks','chunks_fts','index_metadata','documents','pages','document_evidence','document_deletions')}

    def test_partial_rebuild_keeps_unselected_persisted_terms(self):
        # Model a previous tokenizer release with an extra searchable term.
        with patch('rag_app.retrieval.index.lexical_tokens', return_value=['historical123']):
            rebuild(self.store)
        two = self.store.ingest(pdf_bytes(['A second document ZX999.']), 'two.pdf')['document_id']
        rebuild(self.store, [two])
        with self.store.connection() as c:
            retained = c.execute("""SELECT c.search_terms FROM chunks c JOIN chunks_fts f ON c.chunk_id=f.rowid
                                    WHERE c.document_id=? AND chunks_fts MATCH 'historical123'""", (self.one,)).fetchall()
        self.assertTrue(retained)
        self.assertTrue(all(row[0] == 'historical123' for row in retained))
        self.assertTrue(search(self.store, 'ZX999', [two])['citations'])

    def test_failure_rolls_back_rows_and_document_state_then_retries(self):
        two=self.store.ingest(pdf_bytes(['ZX999 beta verify']),'two.pdf')['document_id']
        before=self.snapshot()
        with self.store.connection() as c:c.execute("CREATE TRIGGER fail_rebuild BEFORE INSERT ON chunks BEGIN SELECT RAISE(FAIL,'synthetic'); END")
        with self.assertRaises(ServiceError) as failure:rebuild(self.store,[two])
        self.assertEqual(failure.exception.code,'INDEX_BUILD_FAILED')
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(self.store.get(two)['index_status'],'not_indexed')
        with self.store.connection() as c:c.execute('DROP TRIGGER fail_rebuild')
        rebuild(self.store,[two])
        self.assertEqual(search(self.store,'ZX768',[self.one])['outcome'],'evidence_found')
        self.assertEqual(search(self.store,'ZX999',[two])['outcome'],'evidence_found')

    def test_crash_inside_replacement_restores_committed_index(self):
        before=self.snapshot()
        process=subprocess.run([sys.executable,'-m','tests.index_crash_probe',str(self.store.root)],capture_output=True,text=True,timeout=20)
        self.assertEqual(process.returncode,87,process.stderr)
        reopened=Store(self.store.root);reopened.initialize()
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(search(reopened,'ZX768')['outcome'],'evidence_found')
        with reopened.connection() as c:c.execute('DROP TRIGGER crash_rebuild')
        rebuild(reopened)

    def test_splitter_failure_preserves_originals_and_index(self):
        before=self.snapshot();original=(self.store.originals/(self.one+'.pdf')).read_bytes()
        with patch('rag_app.retrieval.index.page_chunks',side_effect=MemoryError):
            with self.assertRaises(ServiceError):rebuild(self.store)
        self.assertEqual(self.snapshot(),before)
        self.assertEqual((self.store.originals/(self.one+'.pdf')).read_bytes(),original)

    def test_single_schema_and_complementary_same_page_quotes(self):
        with self.store.connection() as c:
            tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse(tables & {'index_generations','generation_chunks','vector_artifacts'})
            self.assertFalse(any(name.startswith('fts_generation_') for name in tables))
        answer=search(self.store,'ZX768');page=self.store.page(self.one,1)['text']
        self.assertGreaterEqual(len(answer['citations']),2)
        self.assertTrue(all(quote['quote'] in page for quote in answer['citations']))

    def test_deleted_source_cannot_be_rebuilt(self):
        self.store.delete(self.one,lambda _:None)
        with self.assertRaises(ServiceError):rebuild(self.store,[self.one])
        self.assertEqual(search(self.store,'ZX768')['citations'],[])

    def test_partial_rebuild_reports_mixed_chunking_truthfully(self):
        two=self.store.ingest(pdf_bytes(['ZX999 beta verify']),'two.pdf')['document_id']
        class Splitter:
            spec={'algorithm':'test-whole-page'}
            def split(self,text):return [(0,len(text),text)]
        rebuild(self.store,splitter=Splitter())
        rebuild(self.store,[self.one])
        self.assertEqual(status(self.store)['chunking']['algorithm'],'mixed-per-document')
        with self.store.connection() as c:
            self.assertIn('test-whole-page',c.execute('SELECT chunking_spec_json FROM chunks WHERE document_id=?',(two,)).fetchone()[0])


@unittest.skipUnless(importlib.util.find_spec('numpy'), 'Optional vector tests require the installed vector environment')
class SQLiteVectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='rag-vector-synthetic-');self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name));self.store.initialize();self.encoder=FakeEncoder()
        self.one=self.store.ingest(pdf_bytes(['ZX768 alpha repair']),'one.pdf')['document_id']
        self.two=self.store.ingest(pdf_bytes(['ZX999 beta verify']),'two.pdf')['document_id']
        rebuild(self.store,encoder=self.encoder)

    def test_modes_scope_before_topk_citations_and_reopen(self):
        reopened=Store(self.store.root);reopened.initialize()
        for mode in ('lexical','dense','hybrid'):
            answer=search(reopened,'ZX768',[self.one],mode=mode,encoder=self.encoder)
            self.assertEqual(answer['outcome'],'evidence_found')
            for quote in answer['citations']:
                self.assertEqual(quote['document_id'],self.one)
                self.assertIn(quote['quote'],reopened.page(self.one,quote['page_number'])['text'])
        self.assertEqual(status(reopened,self.encoder)['vector']['state'],'ready')
        self.assertEqual(search(reopened,'volcano unrelated')['citations'],[])

    def test_encoding_failure_keeps_old_vectors_and_retry(self):
        before=status(self.store,self.encoder);expected=search(self.store,'ZX768',mode='hybrid',encoder=self.encoder)
        with patch.object(self.encoder,'encode',side_effect=ServiceError(422,'EMBEDDING_INPUT_TOO_LONG','synthetic')):
            with self.assertRaises(ServiceError):rebuild(self.store,encoder=self.encoder)
        self.assertEqual(status(self.store,self.encoder),before)
        self.assertEqual(search(self.store,'ZX768',mode='hybrid',encoder=self.encoder),expected)
        self.assertNotEqual(rebuild(self.store,encoder=self.encoder)['index_id'],before['index_id'])

    def test_persisted_vector_corruption_is_explicit_tf_still_works(self):
        with self.store.connection() as c:c.execute("UPDATE chunks SET vector=x'00' WHERE document_id=?",(self.one,))
        self.assertEqual(status(self.store,self.encoder)['vector']['error_code'],'VECTOR_DATA_INVALID')
        with self.assertRaises(ServiceError) as failure:search(self.store,'ZX768',mode='dense',encoder=self.encoder)
        self.assertEqual(failure.exception.code,'VECTOR_DATA_INVALID')
        self.assertEqual(search(self.store,'ZX768')['outcome'],'evidence_found')

    def test_delete_and_restart_never_restore_vector_rows(self):
        self.store.delete(self.one,lambda _:None)
        reopened=Store(self.store.root);reopened.initialize()
        for mode in ('lexical','dense','hybrid'):
            answer=search(reopened,'ZX999',[self.two],mode=mode,encoder=self.encoder)
            self.assertTrue(answer['citations']);self.assertTrue(all(x['document_id']==self.two for x in answer['citations']))
        rebuild(reopened,encoder=self.encoder)
        self.assertFalse(any(x['document_id']==self.one for x in search(reopened,'ZX768',mode='dense',encoder=self.encoder)['citations']))
        reopened.delete(self.two,lambda _:None)
        self.assertEqual(status(reopened,self.encoder)['vector']['state'],'index_missing')
        with self.assertRaises(ServiceError) as failure:search(reopened,'ZX999',mode='dense',encoder=self.encoder)
        self.assertEqual(failure.exception.code,'VECTOR_INDEX_UNAVAILABLE')

    def test_fingerprint_mismatch_does_not_fallback(self):
        with patch.object(self.encoder,'fingerprint','different'):
            with self.assertRaises(ServiceError) as failure:search(self.store,'ZX768',mode='dense',encoder=self.encoder)
        self.assertEqual(failure.exception.code,'EMBEDDING_SPEC_MISMATCH')

    def test_optional_vector_metadata_corruption_does_not_disable_tf(self):
        with self.store.connection() as c:c.execute("UPDATE index_metadata SET embedding_spec_json='broken-json'")
        self.assertEqual(status(self.store,self.encoder)['vector']['error_code'],'VECTOR_METADATA_INVALID')
        self.assertEqual(search(self.store,'ZX768')['outcome'],'evidence_found')
        with self.assertRaises(ServiceError) as failure:search(self.store,'ZX768',mode='dense',encoder=self.encoder)
        self.assertEqual(failure.exception.code,'VECTOR_METADATA_INVALID')

    def test_lexical_partial_update_preserves_other_document_and_clears_vectors(self):
        expected=search(self.store,'ZX999',[self.two]);rebuild(self.store,[self.one])
        self.assertEqual(search(self.store,'ZX999',[self.two]),expected)
        self.assertEqual(status(self.store,self.encoder)['vector']['state'],'index_missing')
