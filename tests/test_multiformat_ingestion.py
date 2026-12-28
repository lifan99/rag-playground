"""Gold cases through local HTTP handlers, a real SQLite index and immutable originals."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZipInfo

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from rag_app.api import create_app
from tests.fixtures import pdf_bytes


WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
HEADER = ("地区", "FY24（万元）", "FY25（万元）")


def report_docx(east_fy25="21.4", opening="年度汇总开始"):
    """Produce a small, deterministic Office Open XML document without an Office install."""
    def tag(name):
        return "{" + WORD + "}" + name

    def paragraph(parent, value):
        run = ET.SubElement(ET.SubElement(parent, tag("p")), tag("r"))
        ET.SubElement(run, tag("t")).text = value

    document = ET.Element(tag("document"))
    body = ET.SubElement(document, tag("body"))
    paragraph(body, opening)
    table = ET.SubElement(body, tag("tbl"))
    grid = ET.SubElement(table, tag("tblGrid"))
    for _ in HEADER:
        ET.SubElement(grid, tag("gridCol"), {tag("w"): "2000"})
    for row_index, values in enumerate([HEADER, ("华东", "12.4", east_fy25), ("华西", "21.4", "8.6")]):
        row = ET.SubElement(table, tag("tr"))
        if row_index == 0:
            ET.SubElement(ET.SubElement(row, tag("trPr")), tag("tblHeader"))
        for value in values:
            paragraph(ET.SubElement(row, tag("tc")), value)
    paragraph(body, "年度汇总结束")
    ET.SubElement(body, tag("sectPr"))
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>'
        ),
        "_rels/.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
        ),
        "word/document.xml": ET.tostring(document, encoding="utf-8", xml_declaration=True),
    }
    stream = BytesIO()
    with ZipFile(stream, "w") as package:
        for name, content in parts.items():
            package.writestr(ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)
    return stream.getvalue()


def scan_pdf(*, include_text, with_caption=False):
    """The second/only page paints a digit 7 as pixels, optionally beside a digital caption."""
    writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["Verify Atlas coverage."]))) if include_text else PdfWriter()
    page = writer.add_blank_page(width=300, height=400)
    raster = DecodedStreamObject()
    pixels = ("11111", "00001", "00010", "00100", "00100", "00100", "00100")
    raster.set_data(bytes(0 if bit == "1" else 255 for line in pixels for bit in line))
    raster.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(5), NameObject("/Height"): NumberObject(7),
        NameObject("/ColorSpace"): NameObject("/DeviceGray"),
        NameObject("/BitsPerComponent"): NumberObject(8),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): writer._add_object(raster)})
    })
    stream = DecodedStreamObject()
    commands = b"q 150 0 0 210 75 95 cm /Im0 Do Q"
    if with_caption:
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): writer._add_object(font)})
        commands += b" BT /F1 12 Tf 20 370 Td (Digital caption) Tj ET"
    stream.set_data(commands)
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class MultiFormatIngestionTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.client = self.enterContext(TestClient(create_app(Path(root), generation_enabled=False)))

    def upload(self, filename, content, mime, **provenance):
        reply = self.client.post("/documents", files={"file": (filename, content, mime)}, data=provenance)
        self.assertEqual(reply.status_code, 201, reply.text)
        return reply.json()

    def page(self, ident, number):
        reply = self.client.get(f"/documents/{ident}/pages/{number}")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def original(self, ident, expected, mime):
        reply = self.client.get(f"/documents/{ident}/file")
        self.assertEqual(reply.status_code, 200, reply.text[:100] if reply.status_code != 200 else "")
        self.assertEqual(reply.headers["Content-Type"].split(";")[0], mime)
        if mime == DOCX_MIME:
            self.assertTrue(reply.headers["Content-Disposition"].startswith("attachment"))
        self.assertEqual(sha256(reply.content).digest(), sha256(expected).digest())
        return reply.content

    def index(self, ident):
        reply = self.client.post(f"/documents/{ident}/index", json={})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertTrue(reply.json()["queryable"])

    def first_citation(self, ident, question):
        reply = self.client.post("/search", json={"question": question, "document_ids": [ident]})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["outcome"], "evidence_found", reply.text)
        first = reply.json()["citations"][0]
        self.assertEqual(first["document_id"], ident)
        return first

    def assert_original_cell(self, citation, source_bytes, district, row_number, expected):
        page = self.page(citation["document_id"], citation["page_number"])
        self.assertIn(citation["quote"], page["text"])
        self.assertIn(district, citation["quote"])
        self.assertIn("FY25（万元）", citation["quote"])
        self.assertIn(expected, citation["quote"])
        unit = page["source_unit"]
        self.assertTrue(unit["label"])
        self.assertEqual(citation["section"], unit["label"])
        self.assertEqual((unit["kind"], unit["quality"]), ("table_row", "ready"))
        locator = unit["locator"]
        self.assertEqual((locator["table"], locator["row"]), (1, row_number))
        target = next(cell for cell in unit["cells"] if cell["header"] == "FY25（万元）")
        self.assertEqual((target["column"], target["value"]), (3, expected))
        # Independently navigate the downloaded source part using the returned coordinates.
        with ZipFile(BytesIO(source_bytes)) as package:
            word = ET.fromstring(package.read(locator["part"]))
        ns = {"w": WORD}
        table = word.findall("w:body/w:tbl", ns)[locator["table"] - 1]
        row = table.findall("w:tr", ns)[locator["row"] - 1]
        cells = row.findall("w:tc", ns)
        self.assertEqual(cells[0].find(".//w:t", ns).text, district)
        self.assertEqual(cells[target["column"] - 1].find(".//w:t", ns).text, expected)

    def test_word_order_and_duplicate_values_have_distinct_cell_addresses(self):
        content = report_docx()
        doc = self.upload("report.docx", content, DOCX_MIME, document_version="v1")
        ident = doc["document_id"]
        self.assertEqual(doc["summary"]["page_count"], 5)
        pages = [self.page(ident, n) for n in range(1, 6)]
        self.assertEqual([p["source_unit"]["kind"] for p in pages],
                         ["paragraph", "table_row", "table_row", "table_row", "paragraph"])
        self.assertEqual((pages[0]["text"], pages[-1]["text"]), ("年度汇总开始", "年度汇总结束"))
        self.assertEqual([[c["value"] for c in p["source_unit"]["cells"]] for p in pages[1:4]],
                         [list(HEADER), ["华东", "12.4", "21.4"], ["华西", "21.4", "8.6"]])
        self.index(ident)
        source = self.original(ident, content, DOCX_MIME)
        east = self.first_citation(ident, "华东 FY25")
        west = self.first_citation(ident, "华西 FY25")
        self.assert_original_cell(east, source, "华东", 2, "21.4")
        self.assert_original_cell(west, source, "华西", 3, "8.6")

    def test_long_word_row_quotes_the_verified_whole_row_for_an_end_match(self):
        raw = report_docx(east_fy25="说明" * 515 + " CK491")
        ident = self.upload("long.docx", raw, DOCX_MIME)["document_id"]
        self.index(ident)
        first = self.first_citation(ident, "CK491")
        self.assertEqual(first["quote"], self.page(ident, first["page_number"])["text"])
        self.assertIn("华东", first["quote"])
        self.assertIn("FY25", first["quote"])
        self.assertNotIn("华西", first["quote"])

    def test_same_bytes_report_other_copies_without_merging_sources(self):
        content = report_docx()
        original = self.upload("atlas.docx", content, DOCX_MIME, document_version="v1")
        self.assertEqual(original["provenance"]["same_bytes_other_documents"], 0)
        copy = self.upload("finance-copy.docx", content, DOCX_MIME, document_version="v1")
        revised_content = report_docx(east_fy25="21.9")
        revised = self.upload("atlas.docx", revised_content, DOCX_MIME, document_version="v2")
        self.assertEqual(len({doc["document_id"] for doc in (original, copy, revised)}), 3)

        def provenance(doc):
            detail = self.client.get("/documents/" + doc["document_id"])
            self.assertEqual(detail.status_code, 200, detail.text)
            return detail.json()["provenance"]

        first_profile, copy_profile, revised_profile = [provenance(doc) for doc in (original, copy, revised)]
        self.assertEqual([profile["same_bytes_other_documents"] for profile in
                          (first_profile, copy_profile, revised_profile)], [1, 1, 0])
        self.assertEqual(first_profile["source_sha256"], sha256(content).hexdigest())
        self.assertEqual(copy_profile["source_sha256"], first_profile["source_sha256"])
        self.assertEqual(revised_profile["source_sha256"], sha256(revised_content).hexdigest())
        self.assertTrue(first_profile["revision_id"])
        self.assertTrue(copy_profile["revision_id"])
        self.assertNotEqual(first_profile["revision_id"], copy_profile["revision_id"])
        deleted = self.client.request("DELETE", "/documents/" + copy["document_id"], json={})
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(provenance(original)["same_bytes_other_documents"], 0)
        self.assertEqual(provenance(revised)["same_bytes_other_documents"], 0)
        self.original(original["document_id"], content, DOCX_MIME)

    def test_saved_citation_keeps_original_revision_after_other_uploads(self):
        v1 = report_docx()
        v2 = report_docx(east_fy25="21.9")
        related = report_docx(opening="另一个组织的汇总开始")
        provenance = {"source_url": "https://example.org/reports/a"}
        old = self.upload("report.docx", v1, DOCX_MIME, document_version="v1", **provenance)["document_id"]
        self.index(old)
        saved = self.first_citation(old, "华东 FY25")
        new = self.upload("report.docx", v2, DOCX_MIME, document_version="v2", **provenance)["document_id"]
        other = self.upload("report.docx", related, DOCX_MIME, document_version="v1",
                            source_url="https://example.org/reports/b")["document_id"]
        self.assertEqual(len({old, new, other}), 3)
        self.index(new)
        self.index(other)
        latest = self.first_citation(new, "华东 FY25")
        separate = self.first_citation(other, "华东 FY25")
        for citation, version, source in ((saved, "v1", "a"), (latest, "v2", "a"), (separate, "v1", "b")):
            self.assertEqual((citation["document_version"], citation["source_url"]),
                             (version, f"https://example.org/reports/{source}"))
        self.assert_original_cell(saved, self.original(old, v1, DOCX_MIME), "华东", 2, "21.4")
        self.assert_original_cell(latest, self.original(new, v2, DOCX_MIME), "华东", 2, "21.9")
        self.assert_original_cell(separate, self.original(other, related, DOCX_MIME), "华东", 2, "21.4")

    @unittest.expectedFailure
    def test_two_column_pdf_reads_each_column_before_the_next(self):
        # Identical vertical positions on left/right, but the author paints in row-major order.
        writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["Template"])))
        drawing_order = [(40, 730, "LEFT-1"), (300, 730, "RIGHT-1"),
                         (40, 600, "LEFT-2"), (300, 600, "RIGHT-2")]
        content = DecodedStreamObject()
        content.set_data("\n".join(f"BT /F1 11 Tf {x} {y} Td ({label}) Tj ET"
                                   for x, y, label in drawing_order).encode("ascii"))
        writer.pages[0][NameObject("/Contents")] = writer._add_object(content)
        original = BytesIO()
        writer.write(original)
        doc = self.upload("two-columns.pdf", original.getvalue(), "application/pdf")
        text = self.page(doc["document_id"], 1)["text"]
        gold = ["LEFT-1", "LEFT-2", "RIGHT-1", "RIGHT-2"]
        for label in gold:
            self.assertEqual(text.count(label), 1)
        self.assertEqual(sorted(gold, key=text.index), gold)

    def test_mixed_pdf_preserves_scan_page_and_indexes_digital_page(self):
        content = scan_pdf(include_text=True)
        doc = self.upload("mixed.pdf", content, "application/pdf")
        ident = doc["document_id"]
        self.assertEqual(doc["summary"]["page_count"], 2)
        self.index(ident)
        cite = self.first_citation(ident, "Atlas coverage")
        self.assertEqual(cite["page_number"], 1)
        self.assertIn("Atlas coverage", cite["quote"])
        second = self.page(ident, 2)
        self.assertEqual(second["text"], "")
        self.assertEqual(second.get("source_unit", {}).get("quality"), "needs_ocr")
        self.original(ident, content, "application/pdf")

    def test_digital_caption_does_not_hide_raster_content_on_the_same_page(self):
        content = scan_pdf(include_text=False, with_caption=True)
        doc = self.upload("captioned-scan.pdf", content, "application/pdf")
        ident = doc["document_id"]
        self.index(ident)
        cite = self.first_citation(ident, "Digital caption")
        self.assertEqual(cite["page_number"], 1)
        self.assertIn("Digital caption", cite["quote"])
        self.assertEqual(self.page(ident, 1).get("source_unit", {}).get("quality"), "review")
        self.original(ident, content, "application/pdf")

    def test_scan_only_retains_downloadable_original_and_requires_ocr(self):
        content = scan_pdf(include_text=False)
        doc = self.upload("scan.pdf", content, "application/pdf")
        ident = doc["document_id"]
        self.assertEqual(doc["status"], "needs_review")
        self.assertFalse(doc["queryable"])
        attempted = self.client.post(f"/documents/{ident}/index", json={})
        self.assertEqual(attempted.status_code, 409, attempted.text)
        self.assertEqual(self.client.get("/library").json()["total"], 0)
        page = self.page(ident, 1)
        self.assertEqual(page["text"], "")
        self.assertEqual(page["source_unit"]["quality"], "needs_ocr")
        self.original(ident, content, "application/pdf")
