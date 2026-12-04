"""PDF upload, review-only projections, original-page links and durable receipt replay."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import NameObject

from rag_app.api import create_app
from tests.fixtures import pdf_bytes
from tests.test_multiformat_ingestion import scan_pdf
from tests.test_pdf_page_quality import drawing


TABLE = (
    "Balances for 2024 and 2025",
    "Transfers.............. -20,555 -20,476 +79",
    "Capital account........ -2 -8 -6",
)


def lines_pdf(lines):
    """Draw distinct text lines so extraction exercises physical line boundaries."""
    writer = PdfWriter(clone_from=BytesIO(pdf_bytes([""])))
    operations = ["BT /F1 11 Tf 14 TL 30 720 Td"]
    for line in lines:
        operations.extend([f"({line}) Tj", "T*"])
    operations.append("ET")
    writer.pages[0][NameObject("/Contents")] = writer._add_object(
        drawing("\n".join(operations).encode("ascii"))
    )
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def combine(*documents):
    writer = PdfWriter()
    for document in documents:
        writer.append(BytesIO(document))
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


class PdfTableImportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.app = create_app(root, generation_enabled=False, background_jobs=True, durable_imports=True)
        self.client = self.enterContext(TestClient(self.app))

    def upload(self, raw, *, request_id=None):
        files = {"file": ("report.pdf", raw, "application/pdf")}
        if request_id is not None:
            return self.client.post("/document-imports", files=files, data={"request_id": request_id})
        return self.client.post("/documents", files=files)

    def citations(self, ident, question):
        reply = self.client.post("/search", json={"document_ids": [ident], "question": question})
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()["citations"]

    def test_mixed_upload_keeps_original_pages_and_indexes_only_eligible_text(self):
        prose = ("Model 1 2 3 starts at noon.", "Schedule.... 11", "Noonmarker stops at four.")
        content = combine(lines_pdf(TABLE), scan_pdf(include_text=False), lines_pdf(prose),
                          scan_pdf(include_text=False, with_caption=True))
        response = self.upload(content)
        self.assertEqual(response.status_code, 201, response.text)
        doc = response.json()
        self.assertEqual((doc["status"], doc["summary"]["page_count"]), ("parsed", 4))
        path = "/documents/" + doc["document_id"]
        pages = [self.client.get(f"{path}/pages/{n}").json() for n in range(1, 5)]
        first = pages[0]["source_unit"]
        self.assertEqual((first["quality"], first.get("reason")), ("review", "unbound_table_columns"))
        self.assertEqual(first["locator"]["page"], 1)
        self.assertEqual(first["preview_text"], "\n".join(TABLE))
        self.assertEqual([p["text"] for p in pages], ["", "", "\n".join(prose), "Digital caption"])
        self.assertEqual(pages[1]["source_unit"]["quality"], "needs_ocr")
        self.assertEqual(self.client.get(path + "/file").content, content)
        indexed = self.client.post(path + "/index", json={})
        self.assertEqual(indexed.status_code, 200, indexed.text)
        self.assertTrue(indexed.json()["queryable"])
        for query, page in [("Noonmarker", 3), ("Digital caption", 4)]:
            with self.subTest(query=query):
                hits = self.citations(doc["document_id"], query)
                self.assertTrue(hits)
                self.assertEqual(hits[0]["page_number"], page)
                self.assertIn(hits[0]["quote"], pages[page - 1]["text"])
        with self.app.state.store.connection() as db:
            indexed_pages = db.execute("SELECT DISTINCT page_number FROM chunks WHERE document_id=? "
                                       "ORDER BY page_number", (doc["document_id"],))
            self.assertEqual([row[0] for row in indexed_pages], [3, 4])

    def test_single_row_needs_an_independent_table_caption(self):
        row = "Settlement.... -1,024.50 +2.5% 79"
        without_caption = ("End of calculations", row)
        with_caption = ("Table 2. Settlement by quarter", row)
        toc = ("Table 5. Contents", "Part one........ 23", "Part two........ 94")
        caption_as_a_row = ("Table 5..... 1 2 3",)
        reply = self.upload(combine(*(lines_pdf(lines) for lines in [without_caption, with_caption, toc, caption_as_a_row])))
        self.assertEqual(reply.status_code, 201, reply.text)
        url = "/documents/" + reply.json()["document_id"]
        pages = [self.client.get(f"{url}/pages/{n}").json() for n in (1, 2, 3, 4)]
        self.assertEqual(pages[1]["text"], "")
        self.assertEqual(pages[1]["source_unit"]["preview_text"], "\n".join(with_caption))
        self.assertEqual(pages[0]["text"], "\n".join(without_caption))
        self.assertEqual(pages[2]["text"], "\n".join(toc))
        self.assertEqual(pages[3]["text"], caption_as_a_row[0])

    def test_financial_parentheses_and_missing_cells_stay_with_the_original(self):
        financial = ("Transfers........ (2) (8) (6)", "Capital........ -2 N/A -6")
        prose = ("Table 2 lists the footnotes in the appendix.", "Support lines.... 101 102 103")
        reply = self.upload(combine(lines_pdf(financial), lines_pdf(prose)))
        self.assertEqual(reply.status_code, 201, reply.text)
        url = "/documents/" + reply.json()["document_id"]
        table_page = self.client.get(url + "/pages/1").json()
        self.assertEqual(table_page["text"], "")
        self.assertEqual(table_page["source_unit"]["preview_text"], "\n".join(financial))
        self.assertEqual(self.client.get(url + "/pages/2").json()["text"], "\n".join(prose))

    def test_unreadable_glyph_is_viewable_with_the_original_and_never_indexed(self):
        writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["A19"])))
        cmap = b"begincmap\n1 begincodespacerange\n<00> <FF>\nendcodespacerange\n" \
               b"1 beginbfchar\n<41> <FFFD>\nendbfchar\nendcmap"
        font = writer.pages[0]["/Resources"]["/Font"]["/F1"]
        font[NameObject("/ToUnicode")] = writer._add_object(drawing(cmap))
        out = BytesIO()
        writer.write(out)
        reply = self.upload(out.getvalue())
        self.assertEqual(reply.status_code, 201, reply.text)
        doc = reply.json()
        self.assertEqual(doc["status"], "needs_review")
        path = "/documents/" + doc["document_id"]
        page = self.client.get(path + "/pages/1").json()
        self.assertEqual(page["text"], "")
        self.assertEqual(page["source_unit"]["reason"], "replacement_character")
        self.assertEqual(page["source_unit"]["preview_text"], "\ufffd19")
        self.assertEqual(self.client.get(path + "/file").content, out.getvalue())
        self.assertEqual(self.client.post(path + "/index", json={}).status_code, 409)

    def test_review_and_failed_import_replay_preserve_the_active_index(self):
        base = self.upload(pdf_bytes(["Oldanchor remains on page one."]))
        self.assertEqual(base.status_code, 201, base.text)
        active = base.json()["document_id"]
        indexed = self.client.post(f"/documents/{active}/index", json={})
        self.assertEqual(indexed.status_code, 200, indexed.text)
        index_id = self.client.get("/retrieval/status").json()["index_id"]
        self.assertIsNotNone(index_id)
        citations = self.citations(active, "Oldanchor")
        self.assertTrue(citations)

        for raw, state, label, status in [
            (b"not a PDF", "parse_failed", "failed", 422),
            (combine(lines_pdf(TABLE), scan_pdf(include_text=False)), "needs_review", "needs_review", 202),
        ]:
            with self.subTest(state=state):
                request_id = str(uuid4())
                first = self.upload(raw, request_id=request_id)
                self.assertEqual(first.status_code, status, first.text)
                receipt_url = "/upload-requests/" + request_id
                receipt = self.client.get(receipt_url).json()
                self.assertEqual((receipt["state"], receipt["upload_state"], receipt["dispatch_state"]),
                                 (state, label, "not_ready"))
                self.assertIsNone(receipt["job"])
                ident = receipt["document_id"]
                document = self.client.get(f"/documents/{ident}")
                self.assertEqual(document.status_code, 200, document.text)
                detail = document.json()
                self.assertEqual((detail["status"], detail["queryable"]), (label, False))
                replay = self.upload(raw, request_id=request_id)
                self.assertEqual(replay.status_code, 202, replay.text)
                self.assertEqual(replay.json(), receipt)
                if state == "needs_review":
                    denied = self.client.post(receipt_url + "/dispatch", json={"confirm_uncertain": True})
                    self.assertEqual((denied.status_code, denied.json()["error"]["code"]),
                                     (409, "DOCUMENT_NEEDS_REVIEW"))
                self.assertEqual(self.client.get("/jobs").json()["items"], [])
                with self.app.state.store.connection() as db:
                    count = db.execute("SELECT count(*) FROM chunks WHERE document_id=?", (ident,)).fetchone()[0]
                    self.assertEqual(count, 0)
                self.assertEqual(self.client.get("/retrieval/status").json()["index_id"], index_id)
                self.assertEqual(self.citations(active, "Oldanchor"), citations)
