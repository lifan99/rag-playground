"""Explicit model proxy wiring, with synthetic input and no network sockets.

The real HTTPX/httpcore stack reads HTTP bytes from an in-memory backend. Its
TLS context and SNI are observed; this does not perform a cryptographic handshake.
CLI tests replace only app construction and Uvicorn's server entry point.
"""
import asyncio
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import runpy
import ssl
import tempfile
import time
import unittest
from unittest.mock import patch, sentinel

import httpx

from rag_app.api import create_app
from rag_app.config import validate_model_proxy
from rag_app.model_session import ModelConfig


PROXY = 'http://127.0.0.1:17897'
KEY = 'synthetic-model-proxy-test-key'
CANARY = 'synthetic-proxy-url-canary'
MODEL_HOST = 'model-proxy-test.invalid'
LAUNCHER = Path(__file__).resolve().parents[1] / 'run_local.py'
PROXY_ERROR = ('Model proxy must be http://127.0.0.1:PORT or '
               'http://[::1]:PORT, without credentials or a path.')
ENV_PROXIES = {
    'HTTP_PROXY': 'http://environment-proxy.invalid:19001',
    'HTTPS_PROXY': 'http://environment-proxy.invalid:19002',
    'ALL_PROXY': 'http://environment-proxy.invalid:19003',
    'NO_PROXY': '',
    'http_proxy': 'http://environment-proxy.invalid:19001',
    'https_proxy': 'http://environment-proxy.invalid:19002',
    'all_proxy': 'http://environment-proxy.invalid:19003',
    'no_proxy': '',
}


def model_reply():
    return {'choices': [{'message': {'content': 'OK'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 7, 'completion_tokens': 1}}


def model_config():
    return ModelConfig(provider_id='deepseek', protocol='openai', model='synthetic',
                       endpoint=f'https://{MODEL_HOST}/v1', api_key=KEY,
                       context_window=8192, max_output_tokens=64, thinking='disabled')


class _MemoryStream:
    def __init__(self, *, proxy):
        body = json.dumps(model_reply()).encode('utf-8')
        response = (b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
                    + f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
        self.responses = ([b'HTTP/1.1 200 Connection established\r\n\r\n']
                          if proxy else []) + [response]
        self.writes = []
        self.tls_calls = []
        self.closed = False

    async def read(self, max_bytes, timeout=None):
        if not self.responses:
            return b''
        chunk = self.responses[0][:max_bytes]
        self.responses[0] = self.responses[0][max_bytes:]
        if not self.responses[0]:
            self.responses.pop(0)
        return chunk

    async def write(self, buffer, timeout=None):
        self.writes.append((bool(self.tls_calls), bytes(buffer)))

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls_calls.append((ssl_context, server_hostname))
        return self

    async def aclose(self):
        self.closed = True

    def get_extra_info(self, info):
        # No negotiated HTTP/2 and no unsolicited readability on an idle stream.
        return False if info == 'is_readable' else None


class _MemoryBackend:
    def __init__(self, *, proxy):
        self.stream = _MemoryStream(proxy=proxy)
        self.connections = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None,
                          socket_options=None):
        self.connections.append((host, port))
        if len(self.connections) != 1:
            raise AssertionError('Unexpected retry or second connection')
        return self.stream

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError('Unexpected Unix socket connection')

    async def sleep(self, seconds):
        raise AssertionError('Unexpected network retry')


class _FalsyTransport(httpx.MockTransport):
    def __bool__(self):
        return False


class _ClosingMockTransport(httpx.MockTransport):
    closed = False

    async def aclose(self):
        self.closed = True
        await super().aclose()


class ModelProxyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='model-proxy-test-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_proxy_urls_are_strict_and_errors_do_not_echo_input(self):
        self.assertIsNone(validate_model_proxy(None))
        for value, expected in ((PROXY, PROXY), (PROXY + '/', PROXY),
                                ('http://[::1]:17897/', 'http://[::1]:17897'),
                                ('http://127.0.0.1:1', 'http://127.0.0.1:1'),
                                ('http://127.0.0.1:65535', 'http://127.0.0.1:65535')):
            with self.subTest(valid=value):
                self.assertEqual(validate_model_proxy(value), expected)
        invalid = (
            '', True, 17897, [], {},
            'https://127.0.0.1:17897', 'socks5://127.0.0.1:17897',
            'http://localhost:17897', 'http://127.0.0.2:17897',
            f'http://{CANARY}.invalid:17897',
            f'http://user:{CANARY}@127.0.0.1:17897',
            f'{PROXY}/{CANARY}', f'{PROXY}?key={CANARY}', f'{PROXY}#{CANARY}',
            'http://127.0.0.1', 'http://127.0.0.1:0', 'http://127.0.0.1:65536',
            f'http://127.0.0.1:{CANARY}', 'http://[::1:17897',
            ' ' + PROXY, PROXY + '\t', PROXY + '\n', PROXY + '\x00', PROXY + '\x7f',
        )
        for value in invalid:
            with self.subTest(invalid_type=type(value).__name__, value=value):
                with self.assertRaises(ValueError) as caught:
                    validate_model_proxy(value)
                self.assertEqual(str(caught.exception), PROXY_ERROR)
                self.assertNotIn(CANARY, str(caught.exception))

    def test_proxy_rejection_precedes_store_construction_even_with_falsy_transport(self):
        destination = self.root / 'must-not-exist'
        transports = (httpx.MockTransport(lambda _: httpx.Response(200)),
                      _FalsyTransport(lambda _: httpx.Response(200)), False, 0, '')
        with patch('rag_app.api.Store') as store:
            for transport in transports:
                with self.subTest(transport_type=type(transport).__name__):
                    with self.assertRaises(ValueError) as caught:
                        create_app(destination, model_proxy=PROXY, model_transport=transport)
                    self.assertEqual(str(caught.exception),
                                     'Model proxy and custom model transport cannot be used together.')
                    store.assert_not_called()
            with self.assertRaises(ValueError) as caught:
                create_app(destination, model_proxy=f'http://user:{CANARY}@127.0.0.1:17897')
            self.assertEqual(str(caught.exception), PROXY_ERROR)
            store.assert_not_called()
        self.assertFalse(destination.exists())

    async def exercise_real_client(self, *, proxy):
        # Patch only synthetic environment proxy entries; never inspect real ones.
        with patch.dict(os.environ, ENV_PROXIES):
            app = create_app(self.root / 'proxy-store', model_proxy=proxy, generation_enabled=False)
            backend = _MemoryBackend(proxy=proxy is not None)
            async with app.router.lifespan_context(app):
                client = app.state.model_client.client
                self.assertIs(type(client), httpx.AsyncClient)
                self.assertFalse(client.trust_env)
                self.assertFalse(client.follow_redirects)
                self.assertFalse(client.is_closed)
                target = httpx.URL(f'https://{MODEL_HOST}/v1/chat/completions')
                # HTTPX 0.28.1 is pinned. Intercept below its actual proxy selection
                # and HTTP parsing, so no DNS, socket, or real TLS operation occurs.
                transport = client._transport_for_url(target)
                self.assertIs(type(transport), httpx.AsyncHTTPTransport)
                transport._pool._network_backend = backend
                result = await app.state.model_client.call(
                    [{'role': 'user', 'content': 'Reply with exactly OK.'}],
                    'text', model_config(), time.monotonic() + 5,
                )
                self.assertEqual(result.content, 'OK')
                self.assertEqual(result.metadata['usage']['input_tokens'], 7)
                self.assertEqual(len(backend.stream.tls_calls), 1)
                context, hostname = backend.stream.tls_calls[0]
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(context.check_hostname)
                self.assertEqual(hostname, MODEL_HOST)
                self.assertNotIn('authorization', client.headers)
            self.assertTrue(client.is_closed)
            self.assertTrue(backend.stream.closed)
        return backend

    def test_default_client_ignores_environment_proxy_and_closes(self):
        backend = asyncio.run(self.exercise_real_client(proxy=None))
        self.assertEqual(backend.connections, [(MODEL_HOST, 443)])
        cleartext = b''.join(data for encrypted, data in backend.stream.writes if not encrypted)
        self.assertEqual(cleartext, b'')
        request = b''.join(data for encrypted, data in backend.stream.writes if encrypted)
        self.assertTrue(request.startswith(b'POST /v1/chat/completions HTTP/1.1\r\n'))
        self.assertIn(KEY.encode(), request)

    def test_explicit_proxy_uses_connect_and_verified_tls_then_closes(self):
        backend = asyncio.run(self.exercise_real_client(proxy=PROXY + '/'))
        self.assertEqual(backend.connections, [('127.0.0.1', 17897)])
        cleartext = b''.join(data for encrypted, data in backend.stream.writes if not encrypted)
        self.assertTrue(cleartext.startswith(f'CONNECT {MODEL_HOST}:443 HTTP/1.1\r\n'.encode()))
        self.assertNotIn(KEY.encode(), cleartext)
        self.assertNotIn(b'proxy-authorization:', cleartext.lower())
        request = b''.join(data for encrypted, data in backend.stream.writes if encrypted)
        self.assertTrue(request.startswith(b'POST /v1/chat/completions HTTP/1.1\r\n'))
        self.assertIn(b'authorization: bearer ' + KEY.encode(), request.lower())

    def test_no_proxy_keeps_mock_transport_behavior_and_lifecycle(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json=model_reply())

        transport = _ClosingMockTransport(handle)

        async def scenario():
            with patch.dict(os.environ, ENV_PROXIES):
                app = create_app(self.root / 'proxy-store', generation_enabled=False,
                                 model_transport=transport)
                async with app.router.lifespan_context(app):
                    client = app.state.model_client.client
                    result = await app.state.model_client.call(
                        [{'role': 'user', 'content': 'Reply with exactly OK.'}],
                        'text', model_config(), time.monotonic() + 5,
                    )
                    self.assertEqual(result.content, 'OK')
                    self.assertEqual(result.metadata['execution_kind'], 'mock_or_custom_transport')
                    self.assertFalse(client.trust_env)
                    self.assertFalse(client.follow_redirects)
                self.assertTrue(client.is_closed)
                self.assertTrue(transport.closed)

        asyncio.run(scenario())
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), f'https://{MODEL_HOST}/v1/chat/completions')
        self.assertEqual(requests[0].headers['authorization'], 'Bearer ' + KEY)

    def test_launcher_passes_default_and_explicit_proxy_in_both_modes(self):
        for background in (False, True):
            for proxy in (None, PROXY + '/'):
                with self.subTest(background=background, explicit=proxy is not None):
                    destination = self.root / f'launch-{background}-{proxy is not None}'
                    argv = [str(LAUNCHER), '--data-dir', str(destination)]
                    if background:
                        argv.append('--background-jobs')
                    if proxy is not None:
                        argv += ['--model-proxy', proxy]
                    with patch('sys.argv', argv), \
                            patch('rag_app.api.create_app', return_value=sentinel.app) as build, \
                            patch('uvicorn.run') as serve:
                        if background:
                            with self.assertRaises(SystemExit) as caught:
                                runpy.run_path(str(LAUNCHER), run_name='__main__')
                            self.assertEqual(caught.exception.code, 0)
                        else:
                            runpy.run_path(str(LAUNCHER), run_name='__main__')
                        build.assert_called_once()
                        self.assertEqual(build.call_args.args, (destination,))
                        settings = build.call_args.kwargs
                        self.assertEqual(settings['model_proxy'], PROXY if proxy is not None else None)
                        if background:
                            self.assertTrue(settings['background_jobs'])
                            self.assertNotIn('write_lease_factory', settings)
                            self.assertFalse(destination.exists())
                        else:
                            self.assertTrue(callable(settings['write_lease_factory']))
                            self.assertFalse(settings.get('background_jobs', False))
                        serve.assert_called_once_with(sentinel.app, host='127.0.0.1',
                                                      port=8765, access_log=False)

    def test_launcher_rejects_invalid_proxy_before_data_creation_without_echo(self):
        for background in (False, True):
            with self.subTest(background=background):
                destination = self.root / f'invalid-{background}'
                argv = [str(LAUNCHER), '--data-dir', str(destination), '--model-proxy',
                        f'http://user:{CANARY}@127.0.0.1:17897']
                if background:
                    argv.append('--background-jobs')
                errors = io.StringIO()
                with patch('sys.argv', argv), redirect_stderr(errors), \
                        patch('rag_app.api.create_app') as build, patch('uvicorn.run') as serve:
                    with self.assertRaises(SystemExit) as caught:
                        runpy.run_path(str(LAUNCHER), run_name='__main__')
                    self.assertEqual(caught.exception.code, 2)
                    build.assert_not_called()
                    serve.assert_not_called()
                self.assertFalse(destination.exists())
                self.assertIn(PROXY_ERROR, errors.getvalue())
                self.assertNotIn(CANARY, errors.getvalue())


if __name__ == '__main__':
    unittest.main()
