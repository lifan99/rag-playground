"""Synthetic Store contract tests; the deterministic cache below is not Redis.

These tests establish cache-aside correctness without a client package, socket,
server, model, or external data. A live Redis experiment is a separate check.
"""
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from evaluation.redis_cache_experiment import (
    CacheAsideRetrieval, CacheRejected, CacheUnavailable, RedisCache,
    MAX_DOCUMENTS, MAX_QUERY_BYTES, MAX_TOUCHED_KEYS, MAX_VALUE_BYTES,
    _redis_client, main,
)
from rag_app.documents.records import Store
from rag_app.errors import ServiceError
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search
from tests.fixtures import pdf_bytes


class ContractTTLCache:
    """Controllable cache protocol double; makes no Redis or latency claims."""

    def __init__(self):
        self.now = 0
        self.entries = {}
        self.events = []
        self.fail_get = False
        self.fail_set = False
        self.fail_delete = False
        self.fail_delete_keys = set()
        self.write_then_fail = False
        self.on_get = None
        self.before_set = None

    def get(self, key):
        self.events.append(('get', key))
        if self.fail_get:
            raise CacheUnavailable('synthetic read failure')
        if self.on_get is not None:
            callback, self.on_get = self.on_get, None
            callback(key)
        item = self.entries.get(key)
        if item is None:
            return None
        value, expires = item
        if self.now >= expires:
            self.entries.pop(key, None)
            return None
        return value

    def set(self, key, value, ttl):
        self.events.append(('set', key))
        if self.before_set is not None:
            self.before_set(key)
        if self.fail_set:
            raise CacheUnavailable('synthetic write failure')
        if type(ttl) is not int or ttl <= 0:
            raise ValueError('positive integer TTL required')
        self.entries[key] = (value, self.now + ttl)
        if self.write_then_fail:
            raise CacheUnavailable('synthetic timeout after committed write')

    def delete(self, key):
        self.events.append(('delete', key))
        if self.fail_delete or key in self.fail_delete_keys:
            raise CacheUnavailable('synthetic delete failure')
        self.entries.pop(key, None)

    def advance(self, seconds):
        self.now += seconds

    def replace_value(self, key, value):
        _, expires = self.entries[key]
        self.entries[key] = (value, expires)


class CacheAsideRetrievalContractTests(unittest.TestCase):
    question = 'ZX768 proxy'
    original_text = 'ZX768 proxy timeout. Synthetic release one requires upstream reset.'
    replacement_text = 'ZX768 proxy timeout. Synthetic release two requires DNS repair.'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rag-cache-contract-')
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name))
        self.store.initialize()
        self.ident = self.ready(self.original_text)
        self.cache = ContractTTLCache()
        self.wrapper = CacheAsideRetrieval(
            self.store, self.cache, namespace='cache-test-' + uuid4().hex, ttl=30,
        )
        self.addCleanup(self.cleanup_cache)

    def cleanup_cache(self):
        self.cache.fail_delete = False
        self.cache.fail_delete_keys.clear()
        self.wrapper.cleanup()

    def ready(self, text, filename='synthetic.pdf'):
        ident = self.store.ingest(pdf_bytes([text]), filename)['document_id']
        rebuild(self.store, [ident])
        return ident

    @staticmethod
    def quotes(response):
        return '\n'.join(item['quote'] for item in response['result']['citations'])

    def warm(self, scope=None):
        first = self.wrapper.search(self.question, scope)
        self.assertEqual(first['cache'], 'miss')
        self.assertTrue(first['result']['citations'])
        return first

    def test_cold_then_warm_skips_ranking_and_reconstructs_ordinary_result(self):
        expected = search(self.store, self.question)
        cold = self.warm()
        warm = self.wrapper.search(self.question)
        self.assertEqual(warm['cache'], 'hit')
        self.assertEqual(cold['key'], warm['key'])
        self.assertEqual(cold['result'], expected)
        self.assertEqual(warm['result'], expected)
        self.assertEqual(self.wrapper.retrieval_calls, 1)
        self.assertEqual([kind for kind, _ in self.cache.events].count('set'), 1)
        self.assertGreater(self.cache.entries[cold['key']][1], self.cache.now)

    def test_cached_payload_contains_references_without_source_quote(self):
        cold = self.warm()
        raw = self.cache.entries[cold['key']][0]
        envelope = json.loads(raw)
        self.assertTrue(envelope['references'])
        self.assertTrue(envelope['state_fingerprint'])
        self.assertIn('revision_id', envelope['references'][0])
        serialized = raw.decode('utf-8') if isinstance(raw, bytes) else raw
        self.assertNotIn(self.original_text, serialized)
        self.assertNotIn('Synthetic release one', serialized)
        self.assertNotIn(self.question, cold['key'])

    def test_bytes_cache_value_is_supported(self):
        cold = self.warm()
        raw = self.cache.entries[cold['key']][0]
        if isinstance(raw, str):
            self.cache.replace_value(cold['key'], raw.encode('utf-8'))
        result = self.wrapper.search(self.question)
        self.assertEqual(result['cache'], 'hit')
        self.assertEqual(result['result'], cold['result'])
        self.assertEqual(self.wrapper.retrieval_calls, 1)

    def test_rebuild_changes_key_even_when_source_text_is_unchanged(self):
        before = self.warm()
        rebuild(self.store, [self.ident])
        after = self.wrapper.search(self.question)
        self.assertEqual(after['cache'], 'miss')
        self.assertNotEqual(after['key'], before['key'])
        self.assertEqual(after['result'], before['result'])
        self.assertEqual(self.wrapper.retrieval_calls, 2)
        self.assertIn(before['key'], self.cache.entries)

    def test_replacement_cannot_return_old_evidence_when_invalidation_fails(self):
        before = self.warm()
        self.cache.fail_delete = True
        self.assertIn(before['key'], self.wrapper.cleanup())
        replacement = self.ready(self.replacement_text, 'synthetic-v2.pdf')
        self.store.delete(self.ident, lambda _: None)
        after = self.wrapper.search(self.question)
        self.assertEqual(after['cache'], 'miss')
        self.assertNotEqual(after['key'], before['key'])
        self.assertIn('Synthetic release two', self.quotes(after))
        self.assertNotIn('Synthetic release one', self.quotes(after))
        self.assertEqual({item['document_id'] for item in after['result']['citations']}, {replacement})
        self.assertIn(before['key'], self.cache.entries)

    def test_completed_deletion_removes_evidence_despite_resident_cache_entry(self):
        before = self.warm()
        self.cache.fail_delete = True
        self.wrapper.cleanup()
        self.store.delete(self.ident, lambda _: None)
        result = self.wrapper.search(self.question)
        self.assertEqual(result['result']['outcome'], 'insufficient_evidence')
        self.assertEqual(result['result']['citations'], [])
        self.assertNotEqual(result['key'], before['key'])
        self.assertIn(before['key'], self.cache.entries)
        with self.assertRaises(ServiceError) as error:
            self.wrapper.search(self.question, [self.ident])
        self.assertEqual(error.exception.code, 'DOCUMENT_DELETED')

    def test_pending_deletion_is_already_unqueryable_with_resident_cache_entry(self):
        before = self.warm()
        with patch('rag_app.documents.records.unlink_originals', side_effect=OSError('synthetic cleanup failure')):
            with self.assertRaises(ServiceError) as error:
                self.store.delete(self.ident, lambda _: None)
        self.assertEqual(error.exception.code, 'DELETE_PENDING')
        self.assertEqual(self.store.deletion_status(self.ident)['state'], 'pending')
        result = self.wrapper.search(self.question)
        self.assertEqual(result['result']['citations'], [])
        self.assertIn(before['key'], self.cache.entries)
        with self.assertRaises(ServiceError) as error:
            self.wrapper.search(self.question, [self.ident])
        self.assertEqual(error.exception.code, 'DOCUMENT_DELETED')

    def test_scope_is_canonical_but_empty_and_unrestricted_are_distinct(self):
        other = self.ready('ZX768 proxy timeout. Independent synthetic scope.', 'other.pdf')
        full = self.wrapper.search(self.question)
        empty = self.wrapper.search(self.question, [])
        one = self.wrapper.search(self.question, [self.ident])
        both = self.wrapper.search(self.question, [self.ident, other])
        reordered = self.wrapper.search(self.question, [other, self.ident, other])
        self.assertEqual(empty['result']['citations'], [])
        self.assertNotEqual(full['key'], empty['key'])
        self.assertNotEqual(one['key'], both['key'])
        self.assertNotEqual(full['key'], both['key'])
        self.assertEqual(reordered['cache'], 'hit')
        self.assertEqual(reordered['key'], both['key'])
        self.assertEqual(reordered['result'], both['result'])
        self.assertEqual({item['document_id'] for item in one['result']['citations']}, {self.ident})

    def test_exact_question_is_part_of_key(self):
        first = self.warm()
        second = self.wrapper.search(self.question + ' ')
        self.assertNotEqual(first['key'], second['key'])
        self.assertEqual(second['cache'], 'miss')

    def test_expiry_uses_cache_clock_and_requires_new_retrieval(self):
        cold = self.warm()
        self.cache.advance(29)
        self.assertEqual(self.wrapper.search(self.question)['cache'], 'hit')
        self.cache.advance(1)
        expired = self.wrapper.search(self.question)
        self.assertEqual(expired['cache'], 'miss')
        self.assertEqual(expired['key'], cold['key'])
        self.assertEqual(expired['result'], cold['result'])
        self.assertEqual(self.wrapper.retrieval_calls, 2)

    def test_read_outage_uses_fresh_retrieval_and_does_not_attempt_fill(self):
        cold = self.warm()
        self.cache.events.clear()
        self.cache.fail_get = True
        result = self.wrapper.search(self.question)
        self.assertEqual(result['cache'], 'bypass')
        self.assertEqual(result['result'], cold['result'])
        self.assertEqual(self.wrapper.retrieval_calls, 2)
        self.assertFalse(any(kind == 'set' for kind, _ in self.cache.events))

    def test_write_outage_still_returns_current_evidence(self):
        self.cache.fail_set = True
        result = self.wrapper.search(self.question)
        self.assertEqual(result['cache'], 'bypass')
        self.assertIn('Synthetic release one', self.quotes(result))
        self.assertEqual(self.wrapper.retrieval_calls, 1)
        self.assertNotIn(result['key'], self.cache.entries)

    def test_malformed_json_is_rejected_then_retrieved(self):
        before = self.warm()
        self.cache.replace_value(before['key'], b'{not-valid-json')
        after = self.wrapper.search(self.question)
        self.assertEqual(after['cache'], 'rejected')
        self.assertEqual(after['result'], before['result'])
        self.assertEqual(self.wrapper.retrieval_calls, 2)
        self.assertEqual(self.wrapper.search(self.question)['cache'], 'hit')

    def test_tampered_revision_is_rejected_then_retrieved(self):
        before = self.warm()
        envelope = json.loads(self.cache.entries[before['key']][0])
        envelope['references'][0]['revision_id'] = 'rev1:' + '0' * 64
        self.cache.replace_value(before['key'], json.dumps(envelope))
        after = self.wrapper.search(self.question)
        self.assertEqual(after['cache'], 'rejected')
        self.assertEqual(after['result'], before['result'])
        self.assertEqual(self.wrapper.retrieval_calls, 2)

    def test_tampered_span_is_rejected_instead_of_guessing_quote_location(self):
        before = self.warm()
        envelope = json.loads(self.cache.entries[before['key']][0])
        envelope['references'][0]['start_offset'] += 1
        self.cache.replace_value(before['key'], json.dumps(envelope))
        after = self.wrapper.search(self.question)
        self.assertEqual(after['cache'], 'rejected')
        self.assertEqual(after['result'], before['result'])

    def test_corrupt_authoritative_page_is_not_hidden_by_warm_cache(self):
        self.warm()
        with self.store.connection() as connection:
            connection.execute('UPDATE pages SET text=text || ? WHERE document_id=?', (' changed', self.ident))
        with self.assertRaises(ServiceError) as error:
            self.wrapper.search(self.question)
        self.assertEqual(error.exception.code, 'SOURCE_IDENTITY_INVALID')

    def test_authoritative_read_failure_is_not_reported_as_cache_outage(self):
        self.warm()
        with patch.object(self.store, 'connection', side_effect=sqlite3.OperationalError('synthetic database failure')):
            with self.assertRaises(sqlite3.OperationalError):
                self.wrapper.search(self.question)

    def test_warm_lookup_holds_lifecycle_gate_against_same_process_delete(self):
        self.warm()
        observed = []

        def attempt_delete(_):
            try:
                self.store.delete(self.ident, lambda _: None)
            except ServiceError as error:
                observed.append(error.code)

        self.cache.on_get = attempt_delete
        result = self.wrapper.search(self.question)
        self.assertEqual(observed, ['DOCUMENT_BUSY'])
        self.assertEqual(result['cache'], 'hit')
        self.assertFalse(self.store.has_deleted_documents({self.ident}))

    def test_tombstone_after_lookup_snapshot_cannot_leak_cached_evidence(self):
        self.warm()

        def external_tombstone(_):
            # Synthetic fault injection bypasses the supported process-local gate.
            # It deliberately leaves index_id unchanged to exercise the recheck.
            with self.store.connection() as connection:
                connection.execute('INSERT INTO document_deletions VALUES(?,?,?,?)',
                                   (self.ident, 'pending', 'synthetic', 'synthetic'))

        self.cache.on_get = external_tombstone
        try:
            result = self.wrapper.search(self.question)
        except ServiceError as error:
            self.assertIn(error.code, {'SOURCE_REVOKED', 'SOURCE_CHANGED', 'DOCUMENT_DELETED'})
        else:
            self.assertNotEqual(result['cache'], 'hit')
            self.assertEqual(result['result']['citations'], [])

    def test_cleanup_deletes_only_owned_exact_keys_and_reports_failures(self):
        one = self.warm()
        two = self.wrapper.search(self.question + ' repair')
        unrelated = 'unrelated-sentinel-' + uuid4().hex
        self.cache.set(unrelated, b'keep', 30)
        self.cache.fail_delete_keys.add(one['key'])
        self.cache.events.clear()
        failures = self.wrapper.cleanup()
        self.assertEqual(failures, [one['key']])
        self.assertIn(one['key'], self.cache.entries)
        self.assertNotIn(two['key'], self.cache.entries)
        self.assertIn(unrelated, self.cache.entries)
        deleted = {key for kind, key in self.cache.events if kind == 'delete'}
        self.assertEqual(deleted, {one['key'], two['key']})
        self.cache.fail_delete_keys.clear()
        self.assertEqual(self.wrapper.cleanup(), [])
        self.assertNotIn(one['key'], self.cache.entries)
        self.assertIn(unrelated, self.cache.entries)

    def test_ambiguous_write_is_tracked_before_send_and_cleaned_up(self):
        self.cache.write_then_fail = True
        self.cache.before_set = lambda key: self.assertIn(key, self.wrapper.touched_keys)
        result = self.wrapper.search(self.question)
        self.assertEqual(result['cache'], 'bypass')
        self.assertIn(result['key'], self.cache.entries)
        self.assertIn(result['key'], self.wrapper.touched_keys)
        self.assertEqual(self.wrapper.cleanup(), [])
        self.assertNotIn(result['key'], self.cache.entries)

    def test_constructor_rejects_invalid_namespace_and_ttl_before_cache_access(self):
        for namespace in ('', False, 0, [], 'bad namespace', 'wildcard*', 'x' * 121, 'bad\n'):
            with self.subTest(namespace=namespace), self.assertRaises(ValueError):
                CacheAsideRetrieval(self.store, self.cache, namespace=namespace)
        for ttl in (True, False, 0, 61, 1.5, '2'):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                CacheAsideRetrieval(self.store, self.cache, ttl=ttl)
        self.assertEqual(self.cache.events, [])

    def test_query_limit_counts_utf8_bytes_before_cache_access(self):
        for question in (None, 123, b'bytes', 'x' * (MAX_QUERY_BYTES + 1),
                         '\u4e2d' * (MAX_QUERY_BYTES // 3 + 1)):
            with self.subTest(kind=type(question).__name__), self.assertRaises(ValueError):
                self.wrapper.search(question)
        self.assertEqual(self.cache.events, [])
        self.assertEqual(self.wrapper.retrieval_calls, 0)

    def test_invalid_scope_shape_and_size_are_rejected_before_cache_access(self):
        for scope in (self.ident, {self.ident}, {'id': self.ident}, [self.ident] * (MAX_DOCUMENTS + 1)):
            with self.subTest(scope_type=type(scope).__name__), self.assertRaises(ValueError):
                self.wrapper.search(self.question, scope)
        for scope in ([None], ['not-a-uuid']):
            with self.subTest(scope=scope), self.assertRaises(ServiceError) as error:
                self.wrapper.search(self.question, scope)
            self.assertEqual(error.exception.code, 'INVALID_REQUEST')
        self.assertEqual(self.cache.events, [])
        self.assertEqual(self.wrapper.retrieval_calls, 0)

    def test_unknown_and_unindexed_scope_fail_before_cache_access(self):
        unindexed = self.store.ingest(pdf_bytes(['ZX768 synthetic unindexed evidence.']),
                                      'unindexed.pdf')['document_id']
        for ident, expected in ((str(uuid4()), 'DOCUMENT_NOT_FOUND'),
                                (unindexed, 'DOCUMENT_NOT_QUERYABLE')):
            with self.subTest(expected=expected), self.assertRaises(ServiceError) as error:
                self.wrapper.search(self.question, [ident])
            self.assertEqual(error.exception.code, expected)
        self.assertEqual(self.cache.events, [])

    def test_touched_key_budget_prevents_more_cache_commands(self):
        self.wrapper.touched_keys.update('budget-sentinel-' + str(index)
                                         for index in range(MAX_TOUCHED_KEYS))
        with self.assertRaises(ValueError):
            self.wrapper.search(self.question)
        self.assertEqual(self.cache.events, [])
        self.assertEqual(self.wrapper.retrieval_calls, 0)

    def test_separate_namespaces_never_share_hits_or_cleanup(self):
        first = self.warm()
        other = CacheAsideRetrieval(self.store, self.cache,
                                    namespace='other-test-' + uuid4().hex)
        second = other.search(self.question)
        self.assertEqual(second['cache'], 'miss')
        self.assertNotEqual(first['key'], second['key'])
        self.assertEqual(first['result'], second['result'])
        self.assertEqual(other.cleanup(), [])
        self.assertIn(first['key'], self.cache.entries)
        self.assertNotIn(second['key'], self.cache.entries)

    def test_copying_valid_payload_between_questions_is_rejected(self):
        first = self.warm()
        unrelated_question = 'ABSENT7777 zeppelin'
        second = self.wrapper.search(unrelated_question)
        self.assertEqual(second['result']['citations'], [])
        self.cache.replace_value(second['key'], self.cache.entries[first['key']][0])
        result = self.wrapper.search(unrelated_question)
        self.assertEqual(result['cache'], 'rejected')
        self.assertEqual(result['result'], second['result'])
        self.assertEqual(self.wrapper.retrieval_calls, 3)

    def test_invalid_raw_values_are_rejected_without_breaking_retrieval(self):
        first = self.warm()
        values = (b'', b'\xff', b'x' * (MAX_VALUE_BYTES + 1), '\ud800', object(),
                  b'[]', b'null', b'"scalar"', b'{}')
        for raw in values:
            with self.subTest(kind=type(raw).__name__):
                self.cache.replace_value(first['key'], raw)
                result = self.wrapper.search(self.question)
                self.assertEqual(result['cache'], 'rejected')
                self.assertEqual(result['result'], first['result'])

    def test_invalid_envelope_shapes_are_rejected_without_breaking_retrieval(self):
        first = self.warm()
        original = json.loads(self.cache.entries[first['key']][0])
        changes = (
            {'schema': 'unknown/999'},
            {'state_fingerprint': 'wrong-state'},
            {'outcome': 'evidence_found', 'references': []},
            {'outcome': 'unsupported'},
            {'references': 'not-a-list'},
            {'references': [None]},
            {'references': original['references'] * 2},
            {'unexpected': 'not-part-of-contract'},
        )
        for change in changes:
            with self.subTest(change=list(change)):
                self.cache.replace_value(first['key'], json.dumps({**original, **change}))
                result = self.wrapper.search(self.question)
                self.assertEqual(result['cache'], 'rejected')
                self.assertEqual(result['result'], first['result'])

    def test_invalid_reference_coordinates_are_rejected_before_sql_binding(self):
        first = self.warm()
        original = json.loads(self.cache.entries[first['key']][0])
        for field, value in (('chunk_id', 2 ** 100), ('page_number', 2 ** 100),
                             ('start_offset', 2 ** 100), ('end_offset', 2 ** 100),
                             ('chunk_id', True), ('start_offset', -1), ('end_offset', 0)):
            with self.subTest(field=field, value=value):
                envelope = json.loads(json.dumps(original))
                envelope['references'][0][field] = value
                self.cache.replace_value(first['key'], json.dumps(envelope))
                result = self.wrapper.search(self.question)
                self.assertEqual(result['cache'], 'rejected')
                self.assertEqual(result['result'], first['result'])


class RedisAdapterContractTests(unittest.TestCase):
    """Transport protocol boundaries with a method double; no Redis connection."""

    class WireError(Exception):
        pass

    class ResponseError(Exception):
        pass

    def setUp(self):
        self.client = Mock(spec=['getrange', 'set', 'delete'])
        self.client.getrange.return_value = b'payload'
        self.client.set.return_value = True
        self.adapter = RedisCache(self.client, (self.WireError,), (self.ResponseError,))

    def test_read_fetches_at_most_limit_plus_one_bytes(self):
        self.assertEqual(self.adapter.get('owned:key'), b'payload')
        self.client.getrange.assert_called_once_with('owned:key', 0, MAX_VALUE_BYTES)
        self.client.getrange.return_value = b''
        self.assertIsNone(self.adapter.get('absent:key'))

    def test_wrong_redis_type_is_rejected_and_wire_failure_is_unavailable(self):
        self.client.getrange.side_effect = self.ResponseError('WRONGTYPE')
        with self.assertRaises(CacheRejected):
            self.adapter.get('owned:key')
        self.client.getrange.side_effect = self.WireError('unavailable')
        with self.assertRaises(CacheUnavailable):
            self.adapter.get('owned:key')
        self.client.getrange.side_effect = RuntimeError('unexpected programmer failure')
        with self.assertRaises(RuntimeError):
            self.adapter.get('owned:key')

    def test_write_uses_one_atomic_set_with_ttl(self):
        self.adapter.set('owned:key', b'x' * MAX_VALUE_BYTES, 60)
        self.client.set.assert_called_once_with('owned:key', b'x' * MAX_VALUE_BYTES, ex=60)

    def test_invalid_write_bounds_do_not_reach_client(self):
        for ttl in (True, False, 0, 61, 1.5, '2'):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.adapter.set('owned:key', b'payload', ttl)
        for payload in ('text', b'', b'x' * (MAX_VALUE_BYTES + 1), None):
            with self.subTest(payload_type=type(payload).__name__), self.assertRaises(ValueError):
                self.adapter.set('owned:key', payload, 2)
        self.client.set.assert_not_called()

    def test_write_requires_acknowledgement_and_classifies_transport_errors(self):
        for acknowledged in (False, None, 1):
            with self.subTest(acknowledged=acknowledged):
                self.client.set.return_value = acknowledged
                with self.assertRaises(CacheUnavailable):
                    self.adapter.set('owned:key', b'payload', 2)
        self.client.set.side_effect = self.ResponseError('rejected')
        with self.assertRaises(CacheUnavailable):
            self.adapter.set('owned:key', b'payload', 2)
        self.client.set.side_effect = self.WireError('unavailable')
        with self.assertRaises(CacheUnavailable):
            self.adapter.set('owned:key', b'payload', 2)

    def test_delete_passes_one_exact_key_and_reports_failure(self):
        self.adapter.delete('owned:key')
        self.client.delete.assert_called_once_with('owned:key')
        self.client.delete.side_effect = self.WireError('unavailable')
        with self.assertRaises(CacheUnavailable):
            self.adapter.delete('owned:key')
        self.client.delete.side_effect = self.ResponseError('rejected')
        with self.assertRaises(CacheUnavailable):
            self.adapter.delete('owned:key')


class RedisCliPreflightContractTests(unittest.TestCase):
    """Rejected invocations must not open a Redis client or require its package."""

    def test_run_flag_and_socket_are_both_required(self):
        for argv in ([], ['--run'], ['--unix-socket', '/unused/socket']):
            with self.subTest(argv=argv), patch('evaluation.redis_cache_experiment._redis_client') as client:
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                    main(argv)
                self.assertEqual(error.exception.code, 2)
                client.assert_not_called()

    def test_invalid_probe_ttl_is_rejected_before_client_creation(self):
        for ttl in ('0', '6'):
            with self.subTest(ttl=ttl), patch('evaluation.redis_cache_experiment._redis_client') as client:
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                    main(['--run', '--unix-socket', '/unused/socket', '--ttl', ttl])
                self.assertEqual(error.exception.code, 2)
                client.assert_not_called()

    def test_relative_additional_protected_root_fails_before_client_creation(self):
        with patch('evaluation.redis_cache_experiment._redis_client') as client:
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                main(['--run', '--unix-socket', '/unused/socket',
                      '--protect-data-root', 'relative-data'])
        self.assertEqual(error.exception.code, 2)
        client.assert_not_called()

    def test_socket_selector_refuses_urls_relative_paths_and_regular_files(self):
        for path in ('relative.sock', 'redis://localhost:6379', 'rediss://example.invalid:6379'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _redis_client(path)
        with tempfile.TemporaryDirectory(prefix='rag-cache-socket-preflight-') as directory:
            regular = Path(directory) / 'not-a-socket'
            regular.write_text('synthetic regular file', encoding='utf-8')
            with self.assertRaises(ValueError):
                _redis_client(str(regular))


if __name__ == '__main__':
    unittest.main()
