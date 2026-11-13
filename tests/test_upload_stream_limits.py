"""Actual multipart parser, temporary spools and in-memory ASGI; no listening socket."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import starlette.formparsers as formparsers
from starlette.requests import ClientDisconnect, Request

from rag_app.api import create_app, MULTIPART_OVERHEAD_BYTES
from tests.fixtures import pdf_bytes


BOUNDARY = 'synthetic-upload-limit-boundary'
CHUNK = 65536


def framing(request_id=None):
    opening = b''
    if request_id is not None:
        opening += (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="request_id"\r\n\r\n'
                    f'{request_id}\r\n').encode()
    opening += (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="synthetic.pdf"\r\n'
                'Content-Type: application/pdf\r\n\r\n').encode()
    return opening, f'\r\n--{BOUNDARY}--\r\n'.encode()


class MultipartStream:
    def __init__(self, content, *, request_id=None, ending=None, pause=False):
        self.content = content
        self.opening, normal_end = framing(request_id)
        self.ending = normal_end if ending is None else ending
        self.consumed = 0
        self.pause = pause
        self.entered = asyncio.Event()

    @property
    def size(self):
        return len(self.opening) + len(self.content) + len(self.ending)

    async def __aiter__(self):
        self.consumed += len(self.opening)
        yield self.opening
        for offset in range(0, len(self.content), CHUNK):
            data = self.content[offset:offset + CHUNK]
            self.consumed += len(data)
            yield data
        if self.pause:
            # The parser has awaited every spool write before requesting this next chunk.
            self.entered.set()
            await asyncio.Event().wait()
        self.consumed += len(self.ending)
        yield self.ending


class UploadStreamLimitTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def harness(self, *, limit=2 * 1024 * 1024, durable=False):
        spools = []
        original_spool = formparsers.SpooledTemporaryFile

        def observe_spool(*args, **kwargs):
            file = original_spool(*args, **kwargs)
            entry = {'file': file, 'written': 0, 'rolled': False}
            spools.append(entry)
            write = file.write
            def counted_write(data):
                count = write(data)
                entry['written'] += count
                entry['rolled'] = bool(file._rolled)
                return count
            file.write = counted_write
            return file

        with tempfile.TemporaryDirectory(prefix='rag-upload-stream-') as directory:
            app = create_app(Path(directory), max_file_bytes=limit,
                             background_jobs=durable, durable_imports=durable)
            try:
                with patch.object(formparsers, 'SpooledTemporaryFile', observe_spool):
                    async with app.router.lifespan_context(app):
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                     base_url='http://testserver', trust_env=False) as client:
                            yield app, client, spools
            finally:
                # All request tasks are awaited by their tests before this scope exits.
                for entry in spools:
                    entry['file'].close()

    def headers(self, **extra):
        return {'content-type': f'multipart/form-data; boundary={BOUNDARY}', **extra}

    async def oversize(self, *, declared=None):
        limit = 1152 * 1024  # Cross the parser's real 1 MiB disk-rollover threshold first.
        for route in ('/documents', '/document-imports'):
            with self.subTest(route=route, declared=declared):
                async with self.harness(limit=limit) as (app, client, spools):
                    stream = MultipartStream(b'x' * (1536 * 1024),
                                             request_id=uuid4().hex if route == '/document-imports' else None)
                    extra = {} if declared is None else {'content-length': declared}
                    request = client.build_request('POST', route, content=stream, headers=self.headers(**extra))
                    if declared is None:
                        self.assertNotIn('content-length', request.headers)
                    parse_errors = []
                    original_parse = formparsers.MultiPartParser.parse
                    async def observed_parse(parser):
                        try:
                            return await original_parse(parser)
                        except formparsers.MultiPartException:
                            parse_errors.append('MultiPartException')
                            raise
                    with patch.object(formparsers.MultiPartParser, 'parse', observed_parse):
                        response = await client.send(request)
                    self.assertEqual(response.status_code, 413)
                    self.assertEqual(response.json()['error']['code'], 'FILE_TOO_LARGE')
                    self.assertEqual(parse_errors, ['MultiPartException'])
                    self.assertLess(stream.consumed, stream.size)
                    self.assertLessEqual(stream.consumed, limit + MULTIPART_OVERHEAD_BYTES + CHUNK)
                    self.assertEqual(len(spools), 1)
                    self.assertTrue(spools[0]['rolled'])
                    self.assertLessEqual(spools[0]['written'], limit + MULTIPART_OVERHEAD_BYTES)
                    self.assertLess(spools[0]['written'] + len(stream.opening), stream.consumed)
                    self.assertTrue(spools[0]['file'].closed)
                    self.assertEqual(app.state.store.list()['total'], 0)
                    self.assertEqual(list(app.state.store.originals.iterdir()), [])
                    self.assertFalse((app.state.store.root / 'jobs.sqlite3').exists())

    async def test_no_content_length_stops_actual_stream_and_closes_rolled_spool(self):
        await self.oversize()

    async def test_understated_length_does_not_bypass_actual_asgi_body_limit(self):
        # Direct ASGI verifies the application boundary, independent of HTTP framing enforcement.
        await self.oversize(declared='1')

    async def test_declared_oversize_is_rejected_without_reading_or_spooling(self):
        async with self.harness(limit=1024) as (app, client, spools):
            stream = MultipartStream(b'x')
            response = await client.post('/documents', content=stream,
                headers=self.headers(**{'content-length': str(1024 + MULTIPART_OVERHEAD_BYTES + 1)}))
            self.assertEqual(response.status_code, 413)
            self.assertEqual(stream.consumed, 0)
            self.assertEqual(spools, [])
            self.assertEqual(app.state.store.list()['total'], 0)

    async def test_file_limit_still_applies_inside_total_multipart_budget(self):
        async with self.harness(limit=1024) as (app, client, spools):
            stream = MultipartStream(b'x' * 1025)
            response = await client.post('/documents', content=stream, headers=self.headers())
            self.assertEqual(response.status_code, 413)
            self.assertEqual(stream.consumed, stream.size)
            self.assertTrue(spools[0]['file'].closed)
            self.assertEqual(app.state.store.list()['total'], 0)

    async def test_exact_file_limit_and_multipart_overhead_allow_both_normal_uploads(self):
        content = pdf_bytes()
        for durable in (False, True):
            with self.subTest(durable=durable):
                async with self.harness(limit=len(content), durable=durable) as (app, client, spools):
                    request_id = uuid4().hex if durable else None
                    stream = MultipartStream(content, request_id=request_id)
                    route = '/document-imports' if durable else '/documents'
                    response = await client.post(route, content=stream, headers=self.headers())
                    self.assertEqual(response.status_code, 202 if durable else 201, response.text)
                    result = response.json()
                    self.assertEqual(result['upload_state'] if durable else result['status'], 'parsed')
                    self.assertGreater(stream.size, len(content))
                    self.assertEqual(stream.consumed, stream.size)
                    self.assertTrue(spools[0]['file'].closed)
                    self.assertEqual((app.state.store.originals / (result['document_id'] + '.pdf')).read_bytes(), content)
                    if durable:
                        replay = await client.post(route, content=MultipartStream(content, request_id=request_id),
                                                   headers=self.headers())
                        self.assertEqual(replay.status_code, 202, replay.text)
                        self.assertEqual(replay.json()['document_id'], result['document_id'])

    async def test_cancelled_request_propagates_and_closes_partial_rolled_spool(self):
        async with self.harness() as (app, client, spools):
            stream = MultipartStream(b'x' * (1152 * 1024), pause=True)
            task = asyncio.create_task(client.post('/documents', content=stream, headers=self.headers()))
            ready = asyncio.create_task(stream.entered.wait())
            started = time.monotonic()
            try:
                done, _ = await asyncio.wait((ready, task), timeout=10, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    result = await task
                    self.fail(f'Request ended before cancellation checkpoint: HTTP {result.status_code}')
                self.assertIn(ready, done, f'Preparation timed out after consuming {stream.consumed} bytes')
                print('UPLOAD_CANCEL_READY', {'seconds': round(time.monotonic() - started, 3),
                    'consumed': stream.consumed, 'written': spools[0]['written'], 'request_pending': not task.done()})
                self.assertTrue(spools[0]['rolled'])
                self.assertFalse(spools[0]['file'].closed)
                self.assertEqual(spools[0]['written'], len(stream.content))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
                self.assertTrue(spools[0]['file'].closed)
                self.assertEqual(app.state.store.list()['total'], 0)
            finally:
                if not task.done():
                    task.cancel()
                if not ready.done():
                    ready.cancel()
                await asyncio.gather(task, ready, return_exceptions=True)

    async def test_real_disconnect_message_closes_partial_rolled_spool(self):
        async with self.harness() as (app, client, spools):
            opening, _ = framing()
            messages = iter([{'type': 'http.request', 'body': opening, 'more_body': True},
                             *({'type': 'http.request', 'body': b'x' * CHUNK, 'more_body': True}
                               for _ in range(1152 * 1024 // CHUNK)),
                             {'type': 'http.disconnect'}])
            async def receive():
                return next(messages)
            scope = {'type': 'http', 'method': 'POST', 'path': '/documents', 'app': app,
                     'headers': [(key.encode(), value.encode()) for key, value in self.headers().items()]}
            endpoint = next(route.endpoint for route in app.routes if route.path == '/documents' and 'POST' in route.methods)
            with self.assertRaises(ClientDisconnect):
                await endpoint(Request(scope, receive=receive))
            self.assertTrue(spools[0]['rolled'])
            self.assertTrue(spools[0]['file'].closed)
            self.assertEqual(app.state.store.list()['total'], 0)

    async def test_malformed_following_part_closes_prior_rolled_spool(self):
        async with self.harness() as (app, client, spools):
            ending = (f'\r\n--{BOUNDARY}\r\nContent-Disposition: form-data\r\n\r\n'
                      f'invalid missing field name\r\n--{BOUNDARY}--\r\n').encode()
            stream = MultipartStream(b'x' * (1152 * 1024), ending=ending)
            response = await client.post('/documents', content=stream, headers=self.headers())
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()['error']['code'], 'INVALID_REQUEST')
            self.assertTrue(spools[0]['rolled'])
            self.assertTrue(spools[0]['file'].closed)
            self.assertEqual(app.state.store.list()['total'], 0)


if __name__ == '__main__':
    unittest.main()
