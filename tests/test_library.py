import asyncio
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from starlette.responses import Response

from rag_app.api import create_app
from rag_app.lifecycle import DocumentBusy, DocumentOperationsMiddleware, LifecycleGate
from tests.fixtures import pdf_bytes


class LibraryResponseGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_exclusive_operations_are_blocked_until_library_response_finishes(self):
        gate = LifecycleGate()

        async def app(scope, receive, send):
            await Response(b"fixture")(scope, receive, send)

        middleware = DocumentOperationsMiddleware(app, gate)
        for path in ("/library", "/library/manual", "/library/manual/find"):
            for cancelled in (False, True):
                with self.subTest(path=path, cancelled=cancelled):
                    messages = []

                    async def send(message):
                        messages.append(message["type"])
                        if message["type"] == "http.response.body":
                            with self.assertRaises(DocumentBusy), gate.exclusive():
                                pass
                            if cancelled:
                                raise asyncio.CancelledError

                    scope = {"type": "http", "path": path, "method": "GET"}
                    if cancelled:
                        with self.assertRaises(asyncio.CancelledError):
                            await middleware(scope, None, send)
                    else:
                        await middleware(scope, None, send)
                    self.assertIn("http.response.body", messages)
                    with gate.exclusive():
                        pass


class VisitorLibraryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        app = create_app(Path(root.name), generation_enabled=False)
        self.client = self.enterContext(TestClient(app))
        self.store = app.state.store

    def upload(self, name, title, *, version=None, ready=True):
        writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["A synthetic page of instructions."])))
        writer.add_metadata({"/Title": title})
        content = BytesIO()
        writer.write(content)
        uploaded = self.client.post(
            "/documents", files={"file": (name, content.getvalue(), "application/pdf")},
            data={"document_version": version} if version else {},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        ident = uploaded.json()["document_id"]
        if ready:
            indexed = self.client.post(f"/documents/{ident}/index", json={})
            self.assertEqual(indexed.status_code, 200, indexed.text)
        return ident

    def test_browse_search_and_restore_exact_manual(self):
        older = self.upload("Atlas_90%.pdf", "泵站手册", version="v1")
        newer = self.upload("Atlas_90%.pdf", "泵站手册", version="v2")
        same = self.upload("Atlas_90%.pdf", "泵站手册", version="v2")
        other = self.upload("Atlas-10.pdf", "")

        response = self.client.get("/library", params={"q": " 泵站 ", "limit": 1, "offset": 1})
        self.assertEqual(response.status_code, 200, response.text)
        entry = response.json()["items"][0]
        self.assertEqual(response.json(), {
            "items": [{"title": "泵站手册", "document_id": min(newer, same),
                       "original_filename": "Atlas_90%.pdf", "source_format": "pdf", "document_version": "v2", "page_count": 1}],
            "total": 3, "limit": 1, "offset": 1,
        })
        self.assertEqual(self.client.get("/library/" + entry["document_id"]).json(), entry)
        fallback = self.client.get("/library/" + other).json()
        self.assertEqual(fallback["title"], "Atlas-10.pdf")
        self.assertIsNone(fallback["document_version"])
        for q in ("aTLas_90%", "%", "_"):
            with self.subTest(q=q):
                items = self.client.get("/library", params={"q": q}).json()["items"]
                self.assertEqual([item["document_id"] for item in items], [older, *sorted([newer, same])])
        beyond = self.client.get("/library", params={"q": "Atlas", "offset": 20}).json()
        self.assertEqual((beyond["total"], beyond["items"]), (4, []))
        self.assertEqual(self.client.get("/library", params={"q": "synthetic page"}).json()["total"], 0)

    def test_unindexed_and_withdrawn_manuals_leave_no_catalog_entry(self):
        self.assertEqual(self.client.get("/library").json(), {"items": [], "total": 0, "limit": 20, "offset": 0})
        unindexed = self.upload("pending.pdf", "Pending", ready=False)
        withdrawn = self.upload("withdrawn.pdf", "Withdrawn")
        # 即使主记录仍标为 ready，已登记的删除意图也必须优先。
        with self.store.connection() as db:
            db.execute("INSERT INTO document_deletions VALUES(?, 'pending', 'test', 'test')", (withdrawn,))
        self.assertEqual(self.client.get("/library").json()["items"], [])
        for ident in (unindexed, withdrawn):
            reply = self.client.get("/library/" + ident)
            self.assertEqual(reply.status_code, 404, reply.text)
            self.assertEqual(reply.json()["error"]["code"], "LIBRARY_DOCUMENT_UNAVAILABLE")
        for values in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"q": "a" * 201}):
            self.assertEqual(self.client.get("/library", params=values).status_code, 422)

    def test_find_literal_pages_in_one_manual_with_original_case_and_offsets(self):
        lead = "x" * 74 + " "
        pages = ["Cover.", lead + "READY lamp. Ready appears again.", "No label.",
                 "The second rEaDy lamp is on.", "Literal 10%_done."]
        manual = self.store.ingest(pdf_bytes(pages), "reader.pdf")["document_id"]
        other = self.store.ingest(pdf_bytes(["READY in the other book."]), "other.pdf")["document_id"]
        for ident in (manual, other):
            self.client.post(f"/documents/{ident}/index", json={}).raise_for_status()
        path = f"/library/{manual}/find"
        response = self.client.get(path, params={"q": "  ready  ", "limit": 1})
        self.assertEqual(response.status_code, 200, response.text)
        first = response.json()
        hit, = first["items"]
        self.assertEqual((hit["page_number"], hit["start_offset"], hit["match"]), (2, len(lead), "READY"))
        self.assertEqual(hit["before"], lead[-48:])
        self.assertEqual(hit["after"], " lamp. Ready appears again.")
        self.assertEqual(first["next_after_page"], 2)
        second = self.client.get(path, params={"q": "ready", "after_page": 2, "limit": 1}).json()
        self.assertEqual([(r["page_number"], r["match"]) for r in second["items"]], [(4, "rEaDy")])
        self.assertIsNone(second["next_after_page"])
        self.assertEqual(self.client.get(path, params={"q": "%_"}).json()["items"][0]["match"], "%_")
        self.assertEqual(self.client.get(path, params={"q": "other book"}).json()["items"], [])

    def test_find_requires_a_queryable_manual_and_nonempty_literal(self):
        manual = self.upload("offline.pdf", "Offline", ready=False)
        path = f"/library/{manual}/find"
        for params in ({"q": "  "}, {"q": "x" * 101}, {"q": "x", "after_page": -1}):
            self.assertEqual(self.client.get(path, params=params).status_code, 422)
        reply = self.client.get(path, params={"q": "page"})
        self.assertEqual(reply.status_code, 404)
        self.assertEqual(reply.json()["error"]["code"], "LIBRARY_DOCUMENT_UNAVAILABLE")
        self.client.post(f"/documents/{manual}/index", json={}).raise_for_status()
        self.client.request("DELETE", f"/documents/{manual}", json={}).raise_for_status()
        withdrawn = self.client.get(path, params={"q": "page"})
        self.assertEqual(withdrawn.status_code, 404)
        self.assertEqual(withdrawn.json()["error"]["code"], "LIBRARY_DOCUMENT_UNAVAILABLE")
