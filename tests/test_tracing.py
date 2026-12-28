from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
"""Synthetic PDFs and temporary archives only; no live model/network calls."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import logging
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4
import httpx
from fastapi.testclient import TestClient
from rag_app.api import create_app
from rag_app.documents.records import Store
from rag_app.tracing import QueryTrace, TraceArchive, fingerprint
from rag_app.documents.evidence import candidate_record
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model, model_reply

class QueryTracingTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rag-trace-tests-')
        self.root = Path(self.tmp.name)
        self.model_handler = lambda request: self.fail('Unexpected model request')
        self.app = create_app(self.root, generation_enabled=False, detailed_traces=True,
                              model_transport=httpx.MockTransport(lambda request: self.model_handler(request)))
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.store = self.app.state.store

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def ready(self, pages=None):
        ident = self.store.ingest(pdf_bytes(pages), 'synthetic-support.pdf')['document_id']
        rebuild(self.store, [ident])
        return ident

    def traced(self, question='ZX768 proxy timeout', endpoint='/search', **extra):
        response = self.client.post(endpoint, json={'question': question, **extra})
        ident = response.headers['X-Trace-ID']
        UUID(ident)
        self.assertEqual(response.headers['X-Trace-Status'], 'stored')
        saved = self.client.get(f'/query-traces/{ident}')
        self.assertEqual(saved.status_code, 200, saved.text)
        return (response, saved.json())

    def test_search_body_unchanged_single_execution_and_verified_spans(self):
        ident = self.ready()
        expected = search_index(self.store, 'ZX768 proxy timeout', [ident])
        with patch('rag_app.answering.search_documents', wraps=search_index) as search:
            response, record = self.traced(document_ids=[ident])
        self.assertEqual(search.call_count, 1)
        self.assertEqual(response.json(), expected)
        self.assertEqual(record['business_response'], expected)
        self.assertEqual(record['retrieval']['result'], expected)
        self.assertEqual(record['query'], 'ZX768 proxy timeout')
        self.assertEqual(record['document_ids'], [ident])
        retrieval = record['retrieval']
        self.assertEqual(retrieval['config_sha256'], fingerprint(retrieval['config']))
        self.assertRegex(retrieval['index_id'], '^[0-9a-f]{32}$')
        self.assertEqual(retrieval['snapshot_scope'], 'single_active_index_sql_read_transaction')
        self.assertEqual(retrieval['config']['max_candidates'], 30)
        self.assertEqual(retrieval['config']['max_citations'], 5)
        self.assertEqual((retrieval['config']['active_build_chunking']['size'], retrieval['config']['active_build_chunking']['overlap']), (900, 120))
        for rank, candidate in enumerate(retrieval['candidates'], 1):
            self.assertEqual(candidate['candidate_rank'], rank)
            self.assertIsInstance(candidate['bm25_score'], float)
            page = self.store.page(candidate['document_id'], candidate['page_number'])['text']
            self.assertEqual(page[candidate['start_offset']:candidate['end_offset']], candidate['chunk_text'])
            self.assertEqual(candidate['span_status'], 'verified_stored_offsets')
        snapshot = [{key: value for key, value in candidate.items() if key not in {'decision', 'citation_id', 'overlap_terms'}} for candidate in retrieval['candidates']]
        self.assertEqual(retrieval['candidate_snapshot_sha256'], fingerprint(snapshot))
        self.assertIsNone(record['evaluation']['generated_answer'])
        self.assertFalse(record['evaluation']['eligible_for_live_answer_evaluation'])

    def test_empty_candidates_and_stopword_clarification(self):
        for question, outcome in [('ZX999 volcano', 'insufficient_evidence'), ('help', 'needs_clarification')]:
            with self.subTest(question=question):
                response, record = self.traced(question, '/ask')
                self.assertEqual(response.json()['outcome'], outcome)
                self.assertEqual(record['retrieval']['candidates'], [])
                self.assertEqual(record['retrieval']['status'], 'completed')
                self.assertEqual(record['generation']['status'], 'not_run_no_evidence')
                self.assertIsNone(record['evaluation']['generated_answer'])

    def test_filter_reason_duplicate_page_and_repeated_text_offsets(self):
        ident = self.ready(['ZX768 proxy ' * 200])
        response, record = self.traced('ZX768 proxy', document_ids=[ident])
        candidates = record['retrieval']['candidates']
        self.assertGreater(len(candidates), 1)
        self.assertEqual(len(response.json()['citations']), 1)
        self.assertIn('duplicate_document_page', {item['decision'] for item in candidates})
        self.assertTrue(any((item['start_offset'] > 0 for item in candidates)))
        for item in candidates:
            self.assertEqual(item['span_status'], 'verified_stored_offsets')
        self.assertNotEqual(candidates[0]['chunk_id'], candidates[1]['chunk_id'])

    def test_invalid_stored_span_does_not_guess_duplicate_location(self):
        ident = self.ready(['ZX768 proxy ' * 200])
        with self.store.connection() as conn:
            conn.execute('UPDATE chunks SET start_offset=-1 WHERE document_id=?', (ident,))
        response, record = self.traced('ZX768 proxy', document_ids=[ident])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(record['error_code'], 'SOURCE_IDENTITY_INVALID')
        self.assertIsNone(record['business_response'])

    def test_overlap_filter_and_final_limit_do_not_change_selection(self):
        self.ready(['alpha alpha', 'alpha beta', *['alpha beta ' * n for n in range(2, 10)]])
        expected = search_index(self.store, 'alpha beta')
        response, record = self.traced('alpha beta')
        self.assertEqual(response.json(), expected)
        self.assertEqual(len(response.json()['citations']), 5)
        decisions = {item['decision'] for item in record['retrieval']['candidates']}
        self.assertIn('not_evaluated_after_limit', decisions)
        response, record = self.traced('alpha gamma')
        self.assertEqual(response.json()['outcome'], 'insufficient_evidence')
        self.assertEqual({item['decision'] for item in record['retrieval']['candidates']}, {'insufficient_term_overlap'})

    def test_generation_unconfigured_is_failed_not_fake_answer(self):
        self.ready()
        response, record = self.traced(endpoint='/ask')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(record['error_code'], 'GENERATION_NOT_CONFIGURED')
        self.assertEqual(record['retrieval']['status'], 'completed')
        self.assertEqual(record['generation']['status'], 'not_configured')
        self.assertEqual(record['generation']['execution_kind'], 'not_called')
        self.assertIsNone(record['business_response'])
        self.assertIsNone(record['evaluation']['generated_answer'])

    def test_mock_answers_on_both_protocols_never_count_as_live(self):
        self.ready()
        payload = {'outcome': 'answered', **{field: [{'text': 'Synthetic check', 'citation_ids': [1]}] for field in ['possible_causes', 'steps', 'verification']}}
        self.app.state.generation_enabled = True
        for protocol in ('ollama', 'openai'):
            with self.subTest(protocol=protocol):
                self.model_handler = lambda request: httpx.Response(200, json=model_reply(payload, protocol))
                configure_model(self.client, protocol)
                response, record = self.traced(endpoint='/ask')
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(record['generation']['execution_kind'], 'mock_or_custom_transport')
                self.assertTrue(record['generation']['attempted'])
                self.assertEqual(record['evaluation']['generated_answer'], response.json()['answer'])
                self.assertFalse(record['evaluation']['eligible_for_live_answer_evaluation'])
                self.assertIsNone(record['evaluation']['official_scores'])

    def test_invalid_model_response_and_retrieval_error_are_recorded(self):
        self.ready()
        self.app.state.generation_enabled = True
        self.model_handler = lambda request: httpx.Response(200, json=model_reply({'outcome': 'invented'}))
        configure_model(self.client)
        response, record = self.traced(endpoint='/ask')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(record['error_code'], 'GENERATION_INVALID_OUTPUT')
        self.assertEqual(record['generation']['status'], 'failed')
        self.assertIsNone(record['evaluation']['generated_answer'])
        response, record = self.traced(document_ids=[str(uuid4())])
        self.assertEqual(response.status_code, 404)
        self.assertEqual(record['retrieval']['status'], 'failed')
        self.assertEqual(record['error_code'], 'DOCUMENT_NOT_FOUND')

    def test_validation_and_protection_failures_have_id_without_raw_body(self):
        marker = 'secret-invalid-input'
        response = self.client.post('/search', json={'question': [marker]})
        record = self.client.get('/query-traces/' + response.headers['X-Trace-ID']).json()
        self.assertEqual((response.status_code, record['validation']), (422, 'rejected'))
        self.assertIsNone(record['query'])
        self.assertNotIn(marker, json.dumps(record))
        response = self.client.post('/ask', json={'question': marker}, headers={'origin': 'https://untrusted.invalid'})
        self.assertEqual(response.status_code, 403)
        self.assertIn('X-Trace-ID', response.headers)

    def test_export_jsonl_versioned_and_delete(self):
        self.ready()
        response, record = self.traced()
        ident = response.headers['X-Trace-ID']
        exported = self.client.get(f'/query-traces/{ident}/export')
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.headers['content-type'], 'application/x-ndjson')
        self.assertEqual(len(exported.text.splitlines()), 1)
        self.assertEqual(json.loads(exported.text), record)
        self.assertEqual(record['schema_version'], 'rag-query-trace/1')
        self.assertEqual(exported.headers['cache-control'], 'no-store')
        self.assertIn(ident, exported.headers['content-disposition'])
        deleted = self.client.request('DELETE', f'/query-traces/{ident}', json={})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get(f'/query-traces/{ident}/export').status_code, 404)

    def test_no_file_path_or_cross_origin_export(self):
        self.assertEqual(self.client.get('/query-traces/not-a-uuid/export').status_code, 422)
        self.assertEqual(self.client.get(f'/query-traces/{uuid4()}/export').status_code, 404)
        self.assertEqual(self.client.get(f'/query-traces/{uuid4()}/export', headers={'origin': 'https://untrusted.invalid'}).status_code, 403)

    def test_trace_failure_preserves_business_and_logs_no_sensitive_text(self):
        marker = 'ZX768 sensitive_query_marker'
        self.ready()
        expected = search_index(self.store, marker)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger('rag_app.tracing')
        logger.addHandler(handler)
        try:
            with patch.object(self.app.state.traces, 'save', side_effect=OSError(marker + ' private document body secret-token')):
                response = self.client.post('/search', json={'question': marker})
        finally:
            logger.removeHandler(handler)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)
        self.assertEqual(response.headers['X-Trace-Status'], 'unconfirmed')
        self.assertNotIn(marker, stream.getvalue())
        self.assertNotIn('private document body', stream.getvalue())
        self.assertNotIn('secret-token', stream.getvalue())
        self.assertIn('OSError', stream.getvalue())
        self.assertEqual(self.client.get('/query-traces/' + response.headers['X-Trace-ID']).status_code, 404)

    def test_slow_trace_write_has_bounded_response_wait(self):
        entered, release, completed = (threading.Event(), threading.Event(), threading.Event())

        def delayed(record):
            entered.set()
            release.wait(3)
            completed.set()
        started = time.monotonic()
        try:
            with patch.object(self.app.state.traces, 'save', side_effect=delayed):
                with patch('rag_app.api.SAVE_TIMEOUT_SECONDS', 0.03):
                    response = self.client.post('/search', json={'question': 'ZX999'})
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['X-Trace-Status'], 'unconfirmed')
        finally:
            release.set()
            completed.wait(2)

    def test_failed_query_stays_failed_when_archive_also_fails(self):
        self.ready()
        with patch.object(self.app.state.traces, 'save', side_effect=OSError('synthetic')):
            response = self.client.post('/ask', json={'question': 'ZX768 proxy timeout'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error']['code'], 'GENERATION_NOT_CONFIGURED')
        self.assertEqual(response.headers['X-Trace-Status'], 'unconfirmed')

    def test_database_failure_has_failed_retrieval_and_no_answer(self):
        with patch.object(self.store, 'connection', side_effect=sqlite3.OperationalError('synthetic private data')):
            response, record = self.traced()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(record['retrieval']['status'], 'failed')
        self.assertEqual(record['error_code'], 'PERSIST_FAILED')
        self.assertIsNone(record['business_response'])
        self.assertNotIn('synthetic private data', json.dumps(record))

    def test_general_error_is_recorded_without_exception_message(self):
        with patch('rag_app.answering.search_documents', side_effect=RuntimeError('private query text')):
            response, record = self.traced()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(record['error_code'], 'INTERNAL_ERROR')
        self.assertNotIn('private query text', json.dumps(record))

class DefaultTracePrivacyTests(unittest.TestCase):
    markers = ('questioncanary', 'answercanary', 'sourcecanary', 'titlecanary', 'versioncanary')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entered = threading.Event()

        async def model(request):
            self.entered.set()
            if self.behaviour == 'cancel':
                await asyncio.sleep(30)
            answer = {'outcome': 'answered', 'short_answer': {
                'text': 'answercanary', 'citation_ids': [1 if self.behaviour == 'success' else 99]}}
            return httpx.Response(200, json=model_reply(answer, 'openai'))

        self.app = create_app(self.root, generation_enabled=True, model_transport=httpx.MockTransport(model))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.client.get('/conversations').raise_for_status()
        self.doc = self.app.state.store.ingest(b'Orbit transit sourcecanary', 'titlecanary.txt',
                                               version='versioncanary')['document_id']
        rebuild(self.app.state.store)

    def assert_private(self, response):
        self.assertEqual(response.headers['X-Trace-Status'], 'stored')
        url = '/query-traces/' + response.headers['X-Trace-ID']
        detail, export = self.client.get(url), self.client.get(url + '/export')
        self.assertEqual((detail.status_code, export.status_code), (200, 200))
        self.assertEqual(detail.json(), json.loads(export.text))
        trace = detail.json()
        self.assertEqual(trace['http_status'], response.status_code)
        self.assertEqual(trace['retrieval']['status'], 'completed')
        for marker in self.markers:
            self.assertNotIn(marker, detail.text.casefold())
            self.assertNotIn(marker, export.text.casefold())
            for file in self.app.state.traces.root.iterdir():
                self.assertNotIn(marker.encode(), file.read_bytes().lower())
        self.assertIsNone(trace['query'])
        self.assertIsNone(trace['business_response'])
        self.assertIsNone(trace['evaluation']['generated_answer'])
        return trace

    def check_turn(self, behaviour, status):
        self.behaviour = behaviour
        for strategy in ('fixed', 'agent'):
            self.entered.clear()
            configure_model(self.client, 'openai', context_window=16384, max_output_tokens=512)
            settings = {'generation_strategy': strategy}
            ident = self.client.post('/conversations', json=settings).json()['id']
            path = '/conversations/' + ident
            body = dict(settings, question='Orbit transit questioncanary', conversation_id=ident)
            with ThreadPoolExecutor(1) as pool:
                pending = pool.submit(self.client.post, '/ask', json=body)
                self.assertTrue(self.entered.wait(4))
                if behaviour == 'cancel':
                    self.client.request('DELETE', '/model-session', json={}).raise_for_status()
                response = pending.result(4)
            self.assertEqual(response.status_code, status, response.text)
            self.assertIn('questioncanary', self.client.get(path).text)
            if status == 200:
                self.assertIn('answercanary', response.text)
            self.client.request('DELETE', path, json={}).raise_for_status()
            self.assertEqual(self.client.get(path).status_code, 404)
            self.assertNotIn('questioncanary', self.client.get('/conversations').text)
            trace = self.assert_private(response)
            self.assertTrue(trace['generation']['attempted'])
            if status != 200:
                self.assertEqual(trace['error_code'], response.json()['error']['code'])

    def test_success(self):
        self.check_turn('success', 200)

    def test_failure(self):
        self.check_turn('failure', 502)

    def test_cancellation_after_dispatch(self):
        self.check_turn('cancel', 409)

    def test_search_is_private_and_keeps_implicit_document_references_for_deletion(self):
        response = self.client.post('/search', json={'question': 'Orbit transit questioncanary'})
        self.assertIn('sourcecanary', response.text)
        self.assert_private(response)
        self.client.request('DELETE', '/documents/' + self.doc, json={}).raise_for_status()
        self.assertEqual(self.client.get('/query-traces/' + response.headers['X-Trace-ID']).status_code, 404)

    def test_legacy_full_record_is_filtered_without_overwriting_it(self):
        trace = QueryTrace('/ask')
        trace.bind('questioncanary', None)
        record = trace.finish(200)
        record['generation']['unknown_nested'] = [{'text': 'answercanary'}]
        archive = self.app.state.traces
        archive.save(QueryTrace('/ask').finish(200))
        full = json.dumps(record)
        with archive._connection() as connection:
            connection.execute('INSERT INTO query_traces VALUES(?,?,?)', (trace.ident, record['created_at'], full))
        for suffix in ('', '/export'):
            result = self.client.get('/query-traces/' + trace.ident + suffix)
            self.assertEqual(result.status_code, 200)
            self.assertNotIn('questioncanary', result.text)
            self.assertNotIn('answercanary', result.text)
        with archive._connection(readonly=True) as connection:
            row = connection.execute('SELECT record FROM query_traces WHERE trace_id=?', (trace.ident,)).fetchone()
        self.assertEqual(row[0], full)


class TraceArchiveTests(unittest.TestCase):

    def test_unicode_spans_and_unavailable_page_are_explicit(self):
        row = {'page_text': '代理超时代理超时', 'start_offset': 4, 'end_offset': 8, 'text': '代理超时', 'rank': -0.5, 'document_id': str(uuid4()), 'page_number': 1, 'chunk_id': 9}
        self.assertEqual(candidate_record(row, 1)['span_status'], 'verified_stored_offsets')
        row['page_text'] = None
        self.assertEqual(candidate_record(row, 1)['span_status'], 'stored_offsets_unverified')

    def test_record_limit_retention_age_size_and_writer_gate(self):
        with tempfile.TemporaryDirectory(prefix='rag-trace-archive-') as directory:
            archive = TraceArchive(Path(directory), detailed=True)
            ids = []
            with patch('rag_app.tracing.MAX_RECORDS', 2):
                for _ in range(3):
                    record = QueryTrace('/search').finish(200)
                    archive.save(record)
                    ids.append(record['trace_id'])
                self.assertIsNone(archive.read(ids[0]))
                self.assertIsNotNone(archive.read(ids[1]))
                with archive._connection() as conn:
                    conn.execute("UPDATE query_traces SET created_at='2000-01-01' WHERE trace_id=?", (ids[1],))
                self.assertIsNone(archive.read(ids[1]))
                archive.save(QueryTrace('/search').finish(200))
                with archive._connection(readonly=True) as conn:
                    self.assertLessEqual(conn.execute('SELECT count(*) FROM query_traces').fetchone()[0], 2)
                    self.assertEqual(conn.execute('SELECT count(*) FROM query_traces WHERE trace_id=?', (ids[1],)).fetchone()[0], 0)
            oversized = QueryTrace('/search').finish(200)
            oversized['query'] = 'x' * (256 * 1024)
            with self.assertRaises(ValueError):
                archive.save(oversized)
            archive._writer.acquire()
            try:
                with self.assertRaises(TimeoutError):
                    archive.save(QueryTrace('/search').finish(200))
            finally:
                archive._writer.release()

    def test_read_failure_does_not_expose_storage_details(self):
        with tempfile.TemporaryDirectory() as directory:
            with TestClient(create_app(Path(directory), generation_enabled=False)) as client:
                response = client.post('/search', json={'question': 'ZX999'})
                with patch('rag_app.tracing.TraceArchive.read', side_effect=sqlite3.OperationalError('private path token')):
                    exported = client.get('/query-traces/' + response.headers['X-Trace-ID'] + '/export')
                self.assertEqual(exported.status_code, 503)
                self.assertNotIn('private path token', exported.text)
if __name__ == '__main__':
    unittest.main()
