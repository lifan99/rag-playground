"""Provider preparation uses synthetic credentials and in-memory MockTransport only."""
import asyncio
import json
import time
import unittest

import httpx
from pydantic import ValidationError

from rag_app.answering import _generate_answer
from rag_app.errors import ServiceError
from rag_app.model_session import ModelSessionStore, ModelSettings, validated_config
from rag_app.retrieval.model_call import ModelClient


KEY = 'synthetic-provider-prep-key'
REASONING = 'synthetic-private-reasoning-canary'
MODES = {'qwen': {'enable_thinking': False}, 'kimi': {'reasoning_effort': 'low'},
         'deepseek': {'thinking': 'disabled'}}


def settings(provider='openai_compatible_a', **changes):
    result = dict(provider_id=provider, protocol='openai', model='synthetic-model',
                  endpoint='https://synthetic.invalid/v1', api_key=KEY, context_window=8192)
    result.update(changes)
    return ModelSettings(**result)


def response(usage=None, *, content='public answer', finish_reason='stop'):
    return {'choices': [{'message': {'content': content, 'reasoning_content': REASONING},
                         'finish_reason': finish_reason}], 'usage': usage}


class ProviderConfigurationTests(unittest.TestCase):
    def test_named_modes_are_explicit_typed_and_visible_without_credentials(self):
        modes = {'qwen': ('enable_thinking', (False, True)),
                 'kimi': ('reasoning_effort', ('low', 'high', 'max')),
                 'deepseek': ('thinking', ('enabled', 'disabled'))}
        for provider, (field, values) in modes.items():
            for value in values:
                with self.subTest(provider=provider, value=value):
                    store = ModelSessionStore()
                    sid, summary = store.save(None, 'none', settings(provider, **{field: value}))
                    self.assertEqual(summary[field], value)
                    self.assertEqual(summary['state'], 'configured_unverified')
                    self.assertTrue(summary['credential_present'])
                    self.assertNotIn(KEY, json.dumps(summary))
                    self.assertNotIn(KEY, repr(store._records[sid].config))
                    for other in ('enable_thinking', 'thinking', 'reasoning_effort'):
                        if other != field:
                            self.assertIsNone(summary[other])

    def test_named_missing_modes_and_cross_provider_fields_are_rejected(self):
        for provider, own_mode in MODES.items():
            own_field = next(iter(own_mode))
            for missing in ({}, {own_field: None}):
                with self.subTest(provider=provider, missing=missing):
                    with self.assertRaises(ServiceError) as caught:
                        validated_config(settings(provider, **missing), None)
                    self.assertEqual(caught.exception.http_status, 422)
            for other_provider, other_mode in MODES.items():
                if other_provider != provider:
                    with self.subTest(provider=provider, other=other_provider):
                        with self.assertRaises(ServiceError):
                            validated_config(settings(provider, **own_mode, **other_mode), None)
            with self.assertRaises(ServiceError):
                validated_config(settings(provider, protocol='ollama', **own_mode), None)

    def test_strict_fields_reject_coercion_and_arbitrary_extra_body(self):
        for field, invalid in (
            ('enable_thinking', (0, 1, 'false', 'true', [], {})),
            ('thinking', (False, 'off', 'DISABLED', {}, {'type': 'disabled'})),
            ('reasoning_effort', (False, 'none', 'medium', 'xhigh', 1)),
        ):
            for value in invalid:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ValidationError):
                        settings(**{field: value})
        with self.assertRaises(ValidationError):
            settings(extra_body={'arbitrary': 'unsupported'})

    def test_legacy_providers_accept_no_modes_and_reject_named_parameters(self):
        for provider in ('openai_compatible_a', 'openai_compatible_b', 'ollama'):
            legacy = dict(protocol='ollama', api_key=None, endpoint='http://127.0.0.1:11434') if provider == 'ollama' else {}
            for optional in ({}, dict(enable_thinking=None, thinking=None, reasoning_effort=None)):
                config = validated_config(settings(provider, **legacy, **optional), None)
                self.assertIsNone(config.enable_thinking)
                self.assertIsNone(config.thinking)
                self.assertIsNone(config.reasoning_effort)
            for mode in MODES.values():
                with self.assertRaises(ServiceError):
                    validated_config(settings(provider, **legacy, **mode), None)

    def test_failed_switch_preserves_revision_and_key_reuse_requires_same_destination(self):
        store = ModelSessionStore()
        sid, first = store.save(None, 'none', settings('qwen', enable_thinking=False))
        revision = first['config_revision']
        for changes in (
            dict(provider_id='kimi', reasoning_effort='low', api_key=None),
            dict(provider_id='qwen', enable_thinking=False, endpoint='https://other.invalid/v1', api_key=None),
            dict(provider_id='qwen', enable_thinking=False, thinking='disabled'),
        ):
            with self.assertRaises(ServiceError):
                store.save(sid, revision, settings(**changes))
            self.assertEqual(store.get(sid)['config_revision'], revision)
            self.assertEqual(store._records[sid].config.api_key, KEY)
        _, updated = store.save(sid, revision, settings('qwen', enable_thinking=True, api_key=None,
                                                     endpoint='https://synthetic.invalid/v1/'))
        self.assertNotEqual(updated['config_revision'], revision)
        self.assertEqual(store._records[sid].config.api_key, KEY)
        self.assertEqual(updated['timeout_seconds'], 60)
        with self.assertRaises(ServiceError) as caught:
            store.acquire(sid, revision)
        self.assertEqual(caught.exception.code, 'MODEL_CONFIG_CHANGED')


class ProviderModelCallTests(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, body, *, config=None, attempt=None):
        config = config or validated_config(settings('deepseek', thinking='disabled'), None)
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=body)), trust_env=False) as client:
            return await ModelClient(client).call(
                [{'role': 'user', 'content': 'public synthetic input'}], 'text', config,
                time.monotonic() + 2, attempt=attempt)

    async def test_named_request_shapes_and_legacy_omission(self):
        for provider, mode in {**MODES, 'openai_compatible_a': {}, 'ollama': {}}.items():
            extra = dict(protocol='ollama', api_key=None, endpoint='http://127.0.0.1:11434') if provider == 'ollama' else {}
            config = validated_config(settings(provider, **extra, **mode), None)
            captured = []
            def handler(request):
                captured.append(request)
                body = {'message': {'content': 'public answer'}, 'done': True, 'done_reason': 'stop'} if provider == 'ollama' else response()
                return httpx.Response(200, json=body)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
                for output_mode in ('json', 'text'):
                    await ModelClient(client).call([{'role': 'user', 'content': 'public'}], output_mode,
                                                  config, time.monotonic() + 2)
            for request in captured:
                sent = json.loads(request.content)
                self.assertIs(sent['stream'], False)
                self.assertNotIn('extra_body', sent)
                expected = {'thinking': {'type': 'disabled'}} if provider == 'deepseek' else mode
                actual = {key: sent[key] for key in ('enable_thinking', 'thinking', 'reasoning_effort') if key in sent}
                self.assertEqual(actual, expected)
                self.assertFalse(request.headers.get('cookie'))
                if provider != 'ollama':
                    self.assertEqual(request.headers['authorization'], 'Bearer ' + KEY)
                    self.assertEqual(sent['max_tokens'], 1024)
            self.assertNotIn('response_format', json.loads(captured[1].content))

    async def test_details_are_additive_deduplicated_and_reasoning_text_is_private(self):
        usage = {'prompt_tokens': 100, 'completion_tokens': 40,
                 'prompt_tokens_details': {'cached_tokens': 20, 'cache_write_tokens': 30}, 'cached_tokens': 20,
                 'prompt_cache_hit_tokens': 20, 'prompt_cache_miss_tokens': 80,
                 'cache_read_input_tokens': 20, 'cache_creation_input_tokens': 30,
                 'completion_tokens_details': {'reasoning_tokens': 5}, 'private': REASONING}
        attempt = {}
        result = await self.invoke(response(usage), attempt=attempt)
        self.assertEqual(result.metadata['usage'], {'input_tokens': 100, 'output_tokens': 40})
        self.assertEqual(result.metadata['usage_details'], {
            'cache_read_input_tokens': 20, 'cache_write_input_tokens': 30,
            'cache_miss_input_tokens': 80, 'reasoning_output_tokens': 5})
        self.assertEqual(attempt['usage_details'], result.metadata['usage_details'])
        for item in (attempt, result.metadata):
            self.assertEqual(item['cost_status'], 'unknown')
            self.assertIsNone(item['cost'])
            self.assertNotIn(REASONING, json.dumps(item))
            self.assertNotIn('reasoning_content', json.dumps(item))
        self.assertEqual(result.content, 'public answer')

    async def test_unknown_invalid_counts_are_not_zero_and_actual_zero_is_preserved(self):
        for raw in (None, {}, [], {'prompt_tokens': True, 'completion_tokens': 1},
                    {'prompt_tokens': 1, 'completion_tokens': -1}):
            result = await self.invoke(response(raw))
            self.assertIsNone(result.metadata['usage'])
            self.assertIsNone(result.metadata['usage_details'])
            self.assertEqual(result.metadata['usage_status'], 'unknown')
        result = await self.invoke(response({'prompt_tokens': 0, 'completion_tokens': 0,
                                            'prompt_cache_hit_tokens': 0,
                                            'completion_tokens_details': {'reasoning_tokens': 0}}))
        self.assertEqual(result.metadata['usage'], {'input_tokens': 0, 'output_tokens': 0})
        self.assertEqual(result.metadata['usage_details'], {'cache_read_input_tokens': 0, 'reasoning_output_tokens': 0})
        result = await self.invoke(response({'prompt_tokens_details': {'cached_tokens': 20}}))
        self.assertIsNone(result.metadata['usage'])
        self.assertEqual(result.metadata['usage_details'], {'cache_read_input_tokens': 20})

    async def test_malformed_conflicting_or_out_of_range_details_are_unknown(self):
        cases = [
            {'prompt_tokens_details': {'cached_tokens': True}},
            {'prompt_cache_hit_tokens': -1},
            {'cached_tokens': '20'},
            {'cache_creation_input_tokens': 101},
            {'cache_creation_input_tokens': 20, 'prompt_tokens_details': {'cache_write_tokens': 21}},
            {'prompt_tokens_details': {'cached_tokens': 90, 'cache_write_tokens': 20}},
            {'completion_tokens_details': {'reasoning_tokens': 41}},
            {'prompt_cache_hit_tokens': 20, 'cached_tokens': 21},
            {'prompt_cache_hit_tokens': 20, 'prompt_cache_miss_tokens': 90},
            {'prompt_tokens_details': REASONING, 'completion_tokens_details': [REASONING]},
        ]
        for details in cases:
            with self.subTest(details=details):
                result = await self.invoke(response({'prompt_tokens': 100, 'completion_tokens': 40, **details}))
                self.assertEqual(result.metadata['usage'], {'input_tokens': 100, 'output_tokens': 40})
                self.assertIsNone(result.metadata['usage_details'])
                self.assertNotIn(REASONING, json.dumps(result.metadata))

    async def test_failed_envelopes_keep_safe_usage_without_raw_content(self):
        usage = {'prompt_tokens': 100, 'completion_tokens': 40, 'prompt_cache_hit_tokens': 20}
        cases = [
            (response(usage, finish_reason='length'), 'GENERATION_TRUNCATED'),
            (response(usage, finish_reason='content_filter'), 'GENERATION_REFUSED'),
            (response(usage, content='   '), 'GENERATION_INVALID_OUTPUT'),
            (response(usage, content=KEY), 'GENERATION_INVALID_OUTPUT'),
            ({'choices': [], 'usage': usage, 'private': REASONING}, 'GENERATION_INVALID_OUTPUT'),
        ]
        for body, code in cases:
            attempt = {}
            with self.subTest(code=code), self.assertRaises(ServiceError) as caught:
                await self.invoke(body, attempt=attempt)
            self.assertEqual(caught.exception.code, code)
            self.assertTrue(attempt['attempted'])
            self.assertEqual(attempt['usage'], {'input_tokens': 100, 'output_tokens': 40})
            self.assertEqual(attempt['usage_details'], {'cache_read_input_tokens': 20})
            self.assertNotIn(REASONING, json.dumps(attempt))
            self.assertNotIn(KEY, json.dumps(attempt))

    async def test_later_product_citation_rejection_preserves_usage(self):
        config = validated_config(settings('kimi', reasoning_effort='low'), None)
        content = json.dumps({'outcome': 'answered', **{
            field: [{'text': 'synthetic claim', 'citation_ids': [99]}]
            for field in ('possible_causes', 'steps', 'verification')}})
        body = response({'prompt_tokens': 100, 'completion_tokens': 40,
                         'cached_tokens': 20, 'completion_tokens_details': {'reasoning_tokens': 5}}, content=content)
        trace = {}
        citation = {'citation_id': 1, 'document_id': 'synthetic', 'document_title': 'public',
                    'document_version': None, 'page_number': 1, 'quote': 'public evidence',
                    'section': None, 'source_url': None}
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=body)), trust_env=False) as client:
            with self.assertRaises(ServiceError) as caught:
                await _generate_answer('public question', [citation], config=config,
                    cancel_event=asyncio.Event(), model_client=ModelClient(client), generation_trace=trace,
                    started=time.monotonic(), deadline=time.monotonic() + 2,
                    retrieval_ms=0, is_disconnected=None)
        self.assertEqual(caught.exception.code, 'GENERATION_INVALID_OUTPUT')
        self.assertEqual(trace['usage'], {'input_tokens': 100, 'output_tokens': 40})
        self.assertEqual(trace['usage_details'], {'cache_read_input_tokens': 20, 'reasoning_output_tokens': 5})
        self.assertNotIn(REASONING, json.dumps(trace))
        self.assertNotIn('synthetic claim', json.dumps(trace))


if __name__ == '__main__':
    unittest.main()


class ConfigurationBoundaryRegressionTests(unittest.TestCase):
    def test_surrounding_whitespace_is_rejected_without_echo_or_mutation(self):
        for value in (' synthetic-boundary-marker', 'synthetic-boundary-marker ', '  '):
            original = settings('deepseek', thinking='disabled', api_key=value)
            with self.assertRaises(ServiceError) as caught:
                validated_config(original, None)
            self.assertEqual(caught.exception.http_status, 422)
            self.assertNotIn('synthetic-boundary-marker', json.dumps(caught.exception.body()))
            self.assertEqual(original.api_key.get_secret_value(), value)

    def test_operation_urls_rejected_but_roots_versions_and_custom_bases_work(self):
        cases = [('deepseek', 'openai', 'https://api.deepseek.com', '/chat/completions', {'thinking':'disabled'}),
                 ('ollama', 'ollama', 'http://127.0.0.1:11434', '/api/chat', {})]
        for provider, protocol, base, suffix, extra in cases:
            for path in (suffix, suffix+'/', '/custom'+suffix):
                with self.subTest(provider=provider,path=path):
                    with self.assertRaises(ServiceError) as caught:
                        validated_config(settings(provider, protocol=protocol, endpoint=base+path,
                            api_key=None if protocol=='ollama' else KEY, **extra), None)
                    self.assertEqual(caught.exception.code,'MODEL_ENDPOINT_NOT_ALLOWED')
                    self.assertNotIn(base,json.dumps(caught.exception.body()))
            for path in ('', '/', '/v1/', '/custom/base'):
                config=validated_config(settings(provider, protocol=protocol, endpoint=base+path,
                    api_key=None if protocol=='ollama' else KEY, **extra),None)
                self.assertEqual(config.endpoint,(base+path).rstrip('/'))

    def test_valid_credential_and_destination_reuse_unchanged(self):
        first=validated_config(settings('deepseek',thinking='disabled'),None)
        same=validated_config(settings('deepseek',thinking='disabled',api_key=None),first)
        self.assertEqual(same.api_key,first.api_key)
        with self.assertRaises(ServiceError):
            validated_config(settings('deepseek',thinking='disabled',api_key=None,endpoint='https://other.invalid/v1'),first)


    def test_empty_query_fragment_delimiters_rejected_without_rejecting_escaped_paths(self):
        for provider,protocol,base,extra in [('deepseek','openai','https://api.deepseek.com',{'thinking':'disabled'}),
                ('ollama','ollama','http://127.0.0.1:11434',{})]:
            for tail in ('?','#','?q=1','#part'):
                with self.subTest(provider=provider,tail=tail):
                    with self.assertRaises(ServiceError):
                        validated_config(settings(provider,protocol=protocol,endpoint=base+'/v1'+tail,
                            api_key=None if protocol=='ollama' else KEY,**extra),None)
            for tail in ('','/','/v1','/custom/base','/custom%3Fbase%23part'):
                config=validated_config(settings(provider,protocol=protocol,endpoint=base+tail,
                    api_key=None if protocol=='ollama' else KEY,**extra),None)
                self.assertEqual(config.endpoint,(base+tail).rstrip('/'))
