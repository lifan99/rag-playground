"""Verify Word uploads through the synchronous and durable HTTP entry points."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from starlette.responses import FileResponse

from rag_app.api import create_app
from tests.test_durable_import_api import wait_for
from tests.test_multiformat_ingestion import DOCX_MIME, report_docx


class OriginalTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_word_attachment_holds_document_while_streaming(self):
        data = report_docx()
        filename = "年度报告.DOCX"
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Path(directory), generation_enabled=False)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver", trust_env=False
            ) as client:
                uploaded = await client.post("/documents", files={
                    "file": (filename, data, "application/octet-stream")})
                self.assertEqual(uploaded.status_code, 201, uploaded.text)
                ident = uploaded.json()["document_id"]
                doc = f"/documents/{ident}"
                original = app.state.store.originals / (ident + ".docx")
                entered, release = asyncio.Event(), asyncio.Event()
                serve = FileResponse.__call__

                async def pause_after_chunk(response, scope, receive, send):
                    async def send_chunk(message):
                        await send(message)
                        if message["type"] == "http.response.body" and message.get("more_body") and not entered.is_set():
                            entered.set()
                            await release.wait()

                    await serve(response, scope, receive, send_chunk)

                with (patch.object(FileResponse, "chunk_size", 256),
                      patch.object(FileResponse, "__call__", pause_after_chunk)):
                    download = asyncio.create_task(client.get(doc + "/file"))
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=5)
                        busy = await client.request("DELETE", doc, json={})
                        self.assertEqual(busy.status_code, 409)
                        self.assertEqual(busy.json()["error"]["code"], "DOCUMENT_BUSY")
                        self.assertTrue(original.is_file())
                    finally:
                        release.set()
                        result = await download
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.content, data)
                self.assertEqual(result.headers["content-type"], DOCX_MIME)
                self.assertEqual(result.headers["content-disposition"], "attachment; filename*=utf-8''" + quote(filename))
                self.assertEqual((await client.request("DELETE", doc, json={})).status_code, 200)
                self.assertFalse(original.exists())
                self.assertEqual((await client.get(doc + "/file")).status_code, 410)


class DurableWordTransportTests(unittest.TestCase):
    def test_replay_keeps_one_document_revision_and_one_job(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        app = create_app(Path(directory), generation_enabled=False, background_jobs=True, durable_imports=True)
        client = self.enterContext(TestClient(app))
        ident = uuid4().hex
        fields = {"request_id": ident, "document_version": "v1"}
        content = report_docx()
        files = {"file": ("report.docx", content, DOCX_MIME)}
        first = client.post("/document-imports", files=files, data=fields)
        self.assertEqual(first.status_code, 202, first.text)
        uploaded = first.json()
        self.assertEqual(uploaded["upload_state"], "parsed")

        def finished():
            current = client.get("/upload-requests/" + ident).json()
            job = current.get("job")
            return current if job and job["state"] in ("succeeded", "failed", "interrupted", "cancelled") else None

        receipt = wait_for(finished)
        self.assertEqual((receipt["job"]["state"], receipt["job"]["attempts"]), ("succeeded", 1))
        replay = client.post("/document-imports", files=files, data=fields)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json(), receipt)
        changed = client.post("/document-imports", files=files, data={**fields, "document_version": "v2"})
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()["error"]["code"], "UPLOAD_REQUEST_CONFLICT")
        self.assertEqual(client.get("/documents").json()["total"], 1)
        self.assertEqual(len(client.get("/jobs").json()["items"]), 1)
        document = "/documents/" + uploaded["document_id"]
        self.assertTrue(client.get(document).json()["queryable"])
        self.assertEqual(client.get(document + "/file").content, content)
