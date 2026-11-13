"""Probe HTTP privacy at the real ASGI/Uvicorn boundary, without a listening socket."""
import asyncio
import io
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import httpx
from uvicorn.protocols.http.h11_impl import RequestResponseCycle

from rag_app.api import create_app
from tests.model_fixture import model_settings


CANARY = 'synthetic-v15-private-authorization-marker'


async def save_session(client):
    response = await client.post(
        '/model-session', json=model_settings('openai', api_key=CANARY),
        headers={'X-Model-Revision': 'none'},
    )
    assert response.status_code == 200, response.text
    return response.json()['config_revision']


async def uvicorn_probe_report():
    """Run Uvicorn's actual exception/logging boundary with in-memory ASGI I/O."""
    async def fail_with_sensitive_context(request):
        raise ValueError('Authorization: ' + request.headers['authorization'])

    logs = io.StringIO()
    log_handler = logging.StreamHandler(logs)
    root_logger = logging.getLogger()
    root_logger.addHandler(log_handler)
    try:
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(directory, generation_enabled=True,
                             model_transport=httpx.MockTransport(fail_with_sensitive_context))
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
                    base_url='http://testserver', trust_env=False,
                ) as client:
                    revision = await save_session(client)
                    headers = {
                        'host': 'testserver', 'content-type': 'application/json',
                        'content-length': '2', 'x-model-revision': revision,
                        'cookie': '; '.join(f'{k}={v}' for k, v in client.cookies.items()),
                    }
                    scope = {
                        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
                        'http_version': '1.1', 'method': 'POST', 'scheme': 'http',
                        'path': '/model-session/check', 'raw_path': b'/model-session/check',
                        'root_path': '', 'query_string': b'',
                        'headers': [(k.encode(), v.encode()) for k, v in headers.items()],
                        'server': ('testserver', 80), 'client': ('127.0.0.1', 12345),
                    }
                    sent_body = False
                    response_finished = asyncio.Event()
                    messages = []

                    async def receive():
                        nonlocal sent_body
                        if not sent_body:
                            sent_body = True
                            return {'type': 'http.request', 'body': b'{}', 'more_body': False}
                        await response_finished.wait()
                        return {'type': 'http.disconnect'}

                    async def send(message):
                        messages.append(message)
                        if message['type'] == 'http.response.start':
                            cycle.response_started = True
                        if message['type'] == 'http.response.body' and not message.get('more_body', False):
                            cycle.response_complete = True
                            response_finished.set()

                    cycle = SimpleNamespace(
                        scope=scope, receive=receive, send=send,
                        logger=logging.getLogger('uvicorn.error'), transport=Mock(),
                        response_started=False, response_complete=False, disconnected=False,
                        on_response=lambda: None,
                    )
                    # No protocol/server is started. Only the real run_asgi boundary is invoked.
                    await asyncio.wait_for(RequestResponseCycle.run_asgi(cycle, app), 3)
                    status = next(m['status'] for m in messages if m['type'] == 'http.response.start')
                    body = b''.join(m.get('body', b'') for m in messages if m['type'] == 'http.response.body')
                    response = json.loads(body)
                    session = (await client.get('/model-session')).json()
                    saved_again = await client.post(
                        '/model-session', json=model_settings('openai', api_key=CANARY),
                        headers={'X-Model-Revision': revision},
                    )
                    persisted_secret = any(
                        CANARY.encode() in p.read_bytes() for p in Path(directory).rglob('*') if p.is_file()
                    )
                    return {
                        'http_status': status, 'error_code': response['error']['code'],
                        'response_contains_canary': CANARY.encode() in body,
                        'server_exception_logged': 'Exception in ASGI application' in logs.getvalue(),
                        'log_contains_canary': CANARY in logs.getvalue(),
                        'safe_probe_diagnostic': 'operation=model_probe error_code=INTERNAL_ERROR exception_type=ValueError' in logs.getvalue(),
                        'persisted_files_contain_canary': persisted_secret,
                        'session_verified': session['last_verified_at'] is not None,
                        'resave_status': saved_again.status_code,
                        'server_closed_transport': cycle.transport.close.called,
                    }
    finally:
        root_logger.removeHandler(log_handler)


class ProbePrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_uvicorn_boundary_does_not_log_the_original_exception(self):
        report = await uvicorn_probe_report()
        self.assertEqual(report['http_status'], 500)
        self.assertEqual(report['error_code'], 'INTERNAL_ERROR')
        self.assertFalse(report['response_contains_canary'])
        self.assertFalse(report['server_exception_logged'])
        self.assertFalse(report['log_contains_canary'])
        self.assertTrue(report['safe_probe_diagnostic'])
        self.assertFalse(report['persisted_files_contain_canary'])
        self.assertFalse(report['session_verified'])
        self.assertEqual(report['resave_status'], 200)
        self.assertFalse(report['server_closed_transport'])

    async def test_direct_asgi_errors_are_safe_and_next_probe_can_succeed(self):
        next_error = None
        async def respond(request):
            if next_error is not None:
                raise next_error
            return httpx.Response(200, json={'choices': [{'message': {'content': 'OK'}, 'finish_reason': 'stop'}]})

        logs = io.StringIO()
        handler = logging.StreamHandler(logs)
        logging.getLogger().addHandler(handler)
        try:
            with tempfile.TemporaryDirectory() as directory:
                app = create_app(directory, generation_enabled=True, model_transport=httpx.MockTransport(respond))
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
                                                 base_url='http://testserver', trust_env=False) as client:
                        revision = await save_session(client)
                        for error_type in (ValueError, KeyError, TypeError):
                            next_error = error_type('Authorization: Bearer ' + CANARY)
                            response = await client.post('/model-session/check', json={}, headers={'X-Model-Revision': revision})
                            self.assertEqual(response.status_code, 500)
                            self.assertEqual(response.json()['error']['code'], 'INTERNAL_ERROR')
                            self.assertNotIn(CANARY, response.text)
                            self.assertEqual(response.headers['cache-control'], 'no-store')
                            self.assertNotIn('X-Trace-ID', response.headers)
                        next_error = None
                        response = await client.post('/model-session/check', json={}, headers={'X-Model-Revision': revision})
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json()['state'], 'verified')
            self.assertNotIn(CANARY, logs.getvalue())
            self.assertNotIn('Traceback', logs.getvalue())
        finally:
            logging.getLogger().removeHandler(handler)

    async def test_probe_business_errors_keep_their_codes_and_release_session(self):
        status, content = 401, 'ignored'
        async def respond(request):
            return httpx.Response(status, json={'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]})

        with tempfile.TemporaryDirectory() as directory:
            app = create_app(directory, generation_enabled=True, model_transport=httpx.MockTransport(respond))
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
                                             base_url='http://testserver', trust_env=False) as client:
                    revision = await save_session(client)
                    for status, content, expected_status, code in (
                        (401, 'ignored', 503, 'UPSTREAM_AUTH_FAILED'),
                        (200, 'not the required probe reply', 502, 'GENERATION_INVALID_OUTPUT'),
                    ):
                        response = await client.post('/model-session/check', json={}, headers={'X-Model-Revision': revision})
                        self.assertEqual(response.status_code, expected_status)
                        self.assertEqual(response.json()['error']['code'], code)
                        self.assertIsNone((await client.get('/model-session')).json()['last_verified_at'])
                    status, content = 200, 'OK'
                    response = await client.post('/model-session/check', json={}, headers={'X-Model-Revision': revision})
                    self.assertEqual(response.status_code, 200, response.text)

    async def test_external_cancellation_propagates_and_releases_probe_resources(self):
        entered = asyncio.Event()
        stopped = asyncio.Event()
        block = True
        async def respond(request):
            if block:
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            return httpx.Response(200, json={'choices': [{'message': {'content': 'OK'}, 'finish_reason': 'stop'}]})

        with tempfile.TemporaryDirectory() as directory:
            app = create_app(directory, generation_enabled=True, model_transport=httpx.MockTransport(respond))
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
                                             base_url='http://testserver', trust_env=False) as client:
                    revision = await save_session(client)
                    task = asyncio.create_task(client.post('/model-session/check', json={}, headers={'X-Model-Revision': revision}))
                    await asyncio.wait_for(entered.wait(), 2)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertTrue(stopped.is_set())
                    self.assertIsNone((await client.get('/model-session')).json()['last_verified_at'])
                    block = False
                    response = await client.post('/model-session/check', json={}, headers={'X-Model-Revision': revision})
                    self.assertEqual(response.status_code, 200, response.text)


if __name__ == '__main__':
    unittest.main()
