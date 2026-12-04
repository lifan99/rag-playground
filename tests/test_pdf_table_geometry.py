"""Offline review of original PDF table geometry and evidence boundaries."""
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from rag_app.api import create_app
from tests.fixtures import pdf_bytes
from tests.test_multiformat_ingestion import scan_pdf


def ruled_pdf(x=36, y=44, widths=(125, 70, 61, 78), *, variant="complete"):
    """Draw an untagged table using display points from the top-left of the page."""
    writer = PdfWriter(clone_from=BytesIO(pdf_bytes([""])))
    page = writer.pages[0]
    height = float(page.mediabox.height)
    edges = [x]
    for width in widths:
        edges.append(edges[-1] + width)
    left, q2, q3, change, right = edges

    # Q2 and Q3 share FY27: their divider starts below the parent header.
    row_bottom = y + (90 if variant == "two_rows" else 70)
    rule_ends = {edge: (y, row_bottom + 5) for edge in edges}
    rule_ends[q3] = (y + 25, row_bottom + 5)
    text = {
        "unit": (x + 3, y - 6, "USD millions"),
        "year": (q2 + 8, y + 15, "FY27"), "next_year": (change + 8, y + 15, "FY28"),
        "q2": (q2 + 7, y + 40, "Q2"), "q3": (q3 + 7, y + 40, "Q3"),
        "change": (change + 7, y + 40, "Change"),
        "label": (left + 3, y + 65, "Net balance"),
        "first": (q2 + 7, y + 65, "-20,555"), "second": (q3 + 7, y + 65, "+79"),
        "last": (change + 7, y + 65, "-6"),
    }
    if variant == "open_right":
        del rule_ends[right]
    elif variant == "crossing_plus":
        text["second"] = (q3 - 2, y + 65, "+79")
    elif variant == "missing_leaf":
        del text["change"]
    elif variant in ("first_empty", "first_na"):
        text.update(label=(10, y + 65, "Net balance"), year0=(left + 7, y + 15, "FY26"),
                    q1=(left + 7, y + 40, "Q1"))
        if variant == "first_na":
            text["unavailable_amount"] = (left + 7, y + 65, "n.a.")
    elif variant == "short_divider":
        rule_ends[q3] = (y + 25, y + 47)
        del text["second"]
    elif variant == "two_rows":
        text.update(second_label=(left + 3, y + 84, "Reserves"), second=(q3 + 7, y + 84, "+79"))
    elif variant == "missing_divider":
        del rule_ends[q3]
        text.update(first=(q2 + 7, y + 65, "20"), second=(q3 + 7, y + 65, "79"))
    elif variant not in ("complete", "white_text", "occluded", "clipped_sign"):
        raise ValueError(f"Unknown fixture variant {variant}")

    ops = [f"{edge} {height - bottom} 0.6 {bottom - top} re f"
           for edge, (top, bottom) in rule_ends.items()]
    for name, (at, baseline, value) in text.items():
        draw = f"BT /F1 10 Tf 1 0 0 1 {at} {height - baseline} Tm ({value}) Tj ET"
        if variant == "clipped_sign" and name == "second":
            # Keep the digits visible while clipping the preceding plus.
            draw = f"q {at + 6} {height - baseline - 3} 18 14 re W n {draw} Q"
        if variant == "white_text" and name == "second":
            draw = f"q 1 g {draw} Q"
        ops.append(draw)
    if variant == "occluded":
        # The original glyphs still occur in the PDF text layer.
        ops.append(f"q 1 g {q3 + 2} {height - y - 68} 28 16 re f Q")
    content = DecodedStreamObject()
    content.set_data("\n".join(ops).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    raw = BytesIO()
    writer.write(raw)
    bands = {"page_number": 1, "row_band": (y + 50, row_bottom),
             "header_bands": [(y + 2, y + 20), (y + 27, y + 46)],
             "unit_band": (y - 19, y - 2)}
    return raw.getvalue(), bands, edges


class MissingGeometryDependencyTests(unittest.TestCase):
    def test_missing_pdfium_returns_an_explicit_unavailable_preview(self):
        from evaluation.pdf_table_geometry import preview_table_row

        with TemporaryDirectory() as root:
            raw, bands, _ = ruled_pdf()
            source = Path(root) / "table.pdf"
            source.write_bytes(raw)
            with patch.dict(sys.modules, {"pypdfium2": None}):
                result = preview_table_row(source, **bands)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "pdfium_unavailable")
        self.assertEqual(result["columns"], [])


@unittest.skipUnless(find_spec("pypdfium2"), "optional PDFium table-geometry dependency")
class PdfTableGeometryTests(unittest.TestCase):
    def setUp(self):
        from evaluation.pdf_table_geometry import preview_table_row

        self.preview = preview_table_row
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "source.pdf"

    def assert_unavailable(self, raw, bands):
        self.path.write_bytes(raw)
        review = self.preview(self.path, **bands)
        self.assertEqual(review["status"], "unavailable", review)
        self.assertEqual(review["columns"], [])
        self.assertTrue(review["reason"])

    def test_binds_signed_numbers_to_headers_using_the_original_ruling_positions(self):
        variants = [(36, 44, (125, 70, 61, 78)), (115, 130, (100, 104, 85, 72))]
        for x, y, widths in variants:
            with self.subTest(x=x, y=y, widths=widths):
                raw, bands, edges = ruled_pdf(x, y, widths)
                self.path.write_bytes(raw)
                review = self.preview(self.path, **bands)
                self.assertEqual(review["status"], "preview_only", review)
                self.assertEqual(review["page_number"], 1)
                self.assertEqual(review["row_label"], "Net balance")
                self.assertEqual(review["unit_text"], "USD millions")
                self.assertEqual([(c["headers"], c["value"]) for c in review["columns"]], [
                    (["FY27", "Q2"], "-20,555"), (["FY27", "Q3"], "+79"), (["FY28", "Change"], "-6"),
                ])
                for col, left, right in zip(review["columns"], edges[1:-1], edges[2:], strict=True):
                    self.assertAlmostEqual(col["x_range"][0], left + 0.6, delta=0.1)
                    self.assertAlmostEqual(col["x_range"][1], right, delta=0.1)

    def test_missing_border_crossing_glyph_and_scan_do_not_produce_partial_cells(self):
        _, bands, _ = ruled_pdf()
        for reason, raw in [("open right edge", ruled_pdf(variant="open_right")[0]),
                            ("plus glyph on a rule", ruled_pdf(variant="crossing_plus")[0]),
                            ("missing leaf under a parent header", ruled_pdf(variant="missing_leaf")[0]),
                            ("pixels only", scan_pdf(include_text=False))]:
            with self.subTest(input=reason):
                self.assert_unavailable(raw, bands)

    def test_hidden_value_cannot_supply_a_visible_table_cell(self):
        for method in ("white_text", "occluded", "clipped_sign"):
            with self.subTest(method=method):
                raw, bands, _ = ruled_pdf(variant=method)
                self.assert_unavailable(raw, bands)

    def test_missing_first_measure_cannot_be_relabelled_as_a_stub_column(self):
        for case in ("first_empty", "first_na"):
            with self.subTest(variant=case):
                raw, bands, _ = ruled_pdf(x=130, variant=case)
                self.assert_unavailable(raw, bands)

    def test_divider_ending_after_headers_cannot_merge_a_blank_measure_into_its_neighbor(self):
        raw, bands, _ = ruled_pdf(variant="short_divider")
        self.assert_unavailable(raw, bands)

    def test_sparse_rows_in_one_display_band_cannot_share_values(self):
        raw, bands, _ = ruled_pdf(variant="two_rows")
        self.assert_unavailable(raw, bands)

    def test_two_separate_numeric_tokens_without_a_divider_cannot_become_one_number(self):
        raw, bands, _ = ruled_pdf(variant="missing_divider")
        self.assert_unavailable(raw, bands)

    def test_reading_uploaded_original_preserves_index_and_source_state(self):
        raw, bands, _ = ruled_pdf()
        app = create_app(self.root / "library", generation_enabled=False)
        with TestClient(app) as client:
            uploaded = client.post("/documents", files={"file": ("report.pdf", raw, "application/pdf")})
            self.assertEqual(uploaded.status_code, 201, uploaded.text)
            ident = uploaded.json()["document_id"]
            path = f"/documents/{ident}"
            indexed = client.post(path + "/index", json={})
            self.assertEqual(indexed.status_code, 200, indexed.text)
            original = app.state.store.originals / (ident + ".pdf")
            source = client.get(path + "/pages/1").json()
            index_id = client.get("/retrieval/status").json()["index_id"]
            self.assertTrue(index_id)
            with app.state.store.connection() as db:
                chunks_sql = "SELECT chunk_id, text FROM chunks WHERE document_id=? ORDER BY chunk_id"
                before = [tuple(r) for r in db.execute(chunks_sql, (ident,))]
                self.assertTrue(before)
                self.assertEqual(self.preview(original, **bands)["status"], "preview_only")
                self.assertEqual([tuple(r) for r in db.execute(chunks_sql, (ident,))], before)
            self.assertEqual(client.get("/retrieval/status").json()["index_id"], index_id)
            self.assertEqual(client.get(path + "/pages/1").json(), source)
            self.assertEqual(client.get(path + "/file").content, raw)
