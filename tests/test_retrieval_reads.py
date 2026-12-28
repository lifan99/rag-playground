"""Track what real SQLite reads return to Python during retrieval."""
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes
from tests.test_multiformat_ingestion import report_docx
from tests.test_retrieval_api import FakeEncoder


@contextmanager
def observe_payloads(store, *, parameter_limit=None):
    connection = store.connection
    reads = {'evidence': [], 'whole_documents': [], 'vector_rows': [], 'legacy_quotes': []}

    @contextmanager
    def observed_connection():
        with connection() as db:
            if parameter_limit is not None:
                db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, parameter_limit)

            def observe(cursor, fields):
                row = sqlite3.Row(cursor, fields)
                keys = row.keys()
                if 'page_text' in keys:
                    reads['evidence'].append((row['document_id'], row['page_number']))
                if 'text' in keys and 'status' in keys:
                    reads['whole_documents'].append(row['document_id'])
                if 'vector' in keys:
                    reads['vector_rows'].append(True)
                if 'search_terms' in keys and 'text' in keys:
                    reads['legacy_quotes'].append(row['text'])
                return row

            db.row_factory = observe
            yield db

    with patch.object(store, 'connection', observed_connection):
        yield reads


class RetrievalReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='rag-retrieval-reads-')
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name))
        self.store.initialize()
        self.target = self.store.ingest(pdf_bytes(['alpha ZX768'] + ['ordinary'] * 35),
                                       'selected.pdf')['document_id']
        self.other = self.store.ingest(pdf_bytes(['ZX768 elsewhere'] * 36), 'other.pdf')['document_id']

    def test_lexical_only_materializes_hit_evidence_even_when_filter_is_absent(self):
        rebuild(self.store)
        for scope, question, expected in (([self.target], 'ZX768', [(self.target, 1)]),
                                           ([self.target], 'missing999', []),
                                           (None, 'alpha', [(self.target, 1)]),
                                           ([], 'alpha', [])):
            with self.subTest(scope=scope, question=question), observe_payloads(self.store) as reads:
                trace, snapshot = {}, {}
                result = search(self.store, question, scope, trace=trace, snapshot=snapshot)
                self.assertEqual([(r['document_id'], r['page_number']) for r in result['citations']], expected)
                self.assertEqual(trace['ready_document_count'], 2)
                self.assertEqual(snapshot['document_ids'], sorted(scope if scope is not None else
                                                                  [self.target, self.other]))
                self.assertEqual(reads['evidence'], expected)
                self.assertEqual(reads['whole_documents'], [])
                self.assertEqual(reads['vector_rows'], [])

    def test_scope_larger_than_sqlite_bind_limit_still_ranks_eligible_matches(self):
        ids = [self.target]
        for n in range(9):
            ids.append(self.store.ingest(pdf_bytes([f'other handbook {n}']), f'guide-{n}.pdf')['document_id'])
        rebuild(self.store)
        with observe_payloads(self.store, parameter_limit=5) as reads:
            trace, snapshot = {}, {}
            result = search(self.store, '"ZX768"', ids, trace=trace, snapshot=snapshot)
            self.assertEqual([(r['document_id'], r['page_number']) for r in result['citations']], [(self.target, 1)])
            self.assertEqual(snapshot['document_ids'], sorted(ids))
            self.assertEqual(trace['ready_document_count'], 11)
            self.assertEqual(reads['whole_documents'], [])
            self.assertEqual(reads['evidence'], [(self.target, 1)])

    def test_legacy_language_completion_reads_only_scoped_text_and_hydrates_the_match(self):
        selected = self.store.ingest(pdf_bytes(['ordinary page', 'C# old manual']), 'old.pdf')['document_id']
        self.store.ingest(pdf_bytes(['C# outside manual']), 'outside.pdf')
        rebuild(self.store)
        # Older lexical indexes kept the original quote but lacked the symbolic token.
        with self.store.connection() as db:
            db.execute("UPDATE chunks SET search_terms='manual' WHERE instr(text, 'C#') > 0")
            db.execute("""UPDATE chunks_fts SET search_terms='manual' WHERE rowid IN
                       (SELECT chunk_id FROM chunks WHERE instr(text, 'C#') > 0)""")
        with observe_payloads(self.store) as reads:
            trace = {}
            result = search(self.store, 'C#', [selected], trace=trace)
            self.assertEqual([r['quote'] for r in result['citations']], ['C# old manual'])
            self.assertEqual(trace['candidates'][0]['candidate_source'], 'unindexed_exact_literal')
            self.assertEqual(reads['legacy_quotes'], ['C# old manual'])
            self.assertEqual(reads['evidence'], [(selected, 2)])
            self.assertEqual(reads['vector_rows'], [])

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'Synthetic vector retrieval requires NumPy')
    def test_table_rows_are_selected_and_charged_whole_even_for_split_indexes(self):
        encoder = FakeEncoder()
        doc = self.store.ingest(report_docx(east_fy25='value ' * 205 + 'ZX768'), 'row.docx')['document_id']
        oversized = self.store.ingest(report_docx(east_fy25='value ' * 1600 + 'ZX768'), 'large.docx')['document_id']
        rebuild(self.store, encoder=encoder)
        page = self.store.page(doc, 3)['text']
        for mode in ('hybrid', 'dense'):
            trace = {}
            result = search(self.store, 'ZX768', [doc], mode=mode, encoder=encoder, trace=trace)
            self.assertEqual([r['quote'] for r in result['citations'] if r['page_number'] == 3], [page])
            rows = [r for r in trace['candidates'] if r['page_number'] == 3]
            self.assertTrue(all(r['quote_range'] == [0, len(page)] and r['chunk_text'] != page for r in rows))
            self.assertGreaterEqual(trace['evidence_tokens'], encoder.token_count(page))
            limited = search(self.store, 'ZX768', [oversized], mode=mode, encoder=encoder)
            self.assertNotIn(3, [r['page_number'] for r in limited['citations']])

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'Synthetic vector retrieval requires NumPy')
    def test_dense_and_hybrid_fetch_evidence_only_for_the_scoped_ranked_union(self):
        encoder = FakeEncoder()
        rebuild(self.store, encoder=encoder)
        for mode in ('dense', 'hybrid'):
            with self.subTest(mode=mode), observe_payloads(self.store) as reads:
                trace = {}
                search(self.store, 'ZX768', [self.target], mode=mode, encoder=encoder, trace=trace)
                expected = [(self.target, n) for n in range(1, 31)]
                self.assertCountEqual([(c['document_id'], c['page_number']) for c in trace['candidates']], expected)
                self.assertCountEqual(reads['evidence'], expected)
                self.assertEqual(reads['whole_documents'], [])

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'Synthetic vector retrieval requires NumPy')
    def test_outside_corruption_still_invalidates_dense_and_hybrid(self):
        encoder = FakeEncoder()
        rebuild(self.store, encoder=encoder)
        with self.store.connection() as db:
            db.execute("UPDATE chunks SET vector=x'00' WHERE document_id=? AND page_number=36", (self.other,))
        for mode in ('dense', 'hybrid'):
            with self.subTest(mode=mode), self.assertRaises(ServiceError) as error:
                search(self.store, 'ZX768', [self.target], mode=mode, encoder=encoder)
            self.assertEqual(error.exception.code, 'VECTOR_DATA_INVALID')
