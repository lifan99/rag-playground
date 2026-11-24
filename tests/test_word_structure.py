"""Coverage for ordinary Word grid irregularities that must not acquire false headers."""
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from rag_app.documents.word import parse_docx


WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
TYPES = """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Override PartName="/word/document.xml"
 ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""


def paragraph(text):
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def cell(text, props=""):
    return "<w:tc>" + props + paragraph(text) + "</w:tc>"


def row(*cells, header=False):
    properties = "<w:trPr><w:tblHeader/></w:trPr>" if header else ""
    return "<w:tr>" + properties + "".join(cells) + "</w:tr>"


class WordSourceTests(unittest.TestCase):
    def parse(self, body):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review.docx"
            with ZipFile(path, "w") as archive:
                archive.writestr("[Content_Types].xml", TYPES)
                archive.writestr("_rels/.rels", """<Relationships
 xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rId1" Target="word/document.xml"
 Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>
 </Relationships>""")
                archive.writestr("word/document.xml",
                                 f'<w:document xmlns:w="{WORD}"><w:body>{body}</w:body></w:document>')
            return parse_docx(path)

    def test_rows_stay_between_their_source_paragraphs(self):
        header = row(cell("地区"), cell("预算（万元）"), header=True)
        values = row(cell("华东"), cell("21.4"))
        body = paragraph("起点") + "<w:tbl>" + header + values + "</w:tbl>" + paragraph("终点")
        result = self.parse(body)
        self.assertEqual(result.pages, [(1, "起点"), (2, "地区 | 预算（万元）"),
                                        (3, "地区 = 华东 | 预算（万元） = 21.4"), (4, "终点")])
        unit = result.units[2]
        self.assertEqual(unit["header_basis"], "declared_first_row")
        self.assertEqual(unit["locator"], {"part": "word/document.xml", "body_block": 2,
                                          "table": 1, "row": 2})
        self.assertEqual(unit["cells"][1], {"column": 2, "column_span": 1, "value": "21.4",
                                           "header": "预算（万元）", "header_row": 1})

    def test_complex_rows_retain_cells_and_are_withheld_from_search(self):
        header = row(cell("地区"), cell("预算（万元）"), cell("备注"), header=True)
        omitted = row('<w:trPr><w:gridBefore w:val="1"/></w:trPr>', cell("8.6"), cell("空"))
        merged = row(cell("合并", '<w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'), cell("附注"))
        nested_table = "<w:tbl>" + row(cell("附表数据")) + "</w:tbl>"
        nested = row(cell("西部"), cell("9.3"), "<w:tc>" + nested_table + paragraph("备注") + "</w:tc>")
        result = self.parse("<w:tbl>" + header + omitted + merged + nested + "</w:tbl>")
        self.assertEqual([text for _, text in result.pages[1:]], ["", "", ""])
        off, span, inner = result.units[1:]
        self.assertEqual(off["cells"][0], {"column": 2, "column_span": 1, "value": "8.6"})
        self.assertIn("omitted_cells", off["issues"])
        self.assertEqual(span["cells"][0]["column_span"], 2)
        self.assertIn("nested_table", inner["issues"])
        self.assertEqual(inner["cells"][2]["nested_tables"], 1)
        self.assertTrue(all(unit["quality"] == "review" for unit in result.units[1:]))

    def test_unlabelled_numbers_do_not_become_headers(self):
        body = "<w:tbl>" + row(cell("华东"), cell("21.4")) + row(cell("华西"), cell("8.6")) + "</w:tbl>"
        result = self.parse(body)
        self.assertEqual(result.text, "")
        self.assertEqual(result.units[1]["cells"][1]["value"], "8.6")
        self.assertIn("ambiguous_headers", result.units[1]["issues"])

    def test_first_row_of_names_and_amounts_cannot_label_columns(self):
        body = "<w:tbl>" + row(cell("华南"), cell("21万元")) + row(cell("华北"), cell("10万元")) + "</w:tbl>"
        result = self.parse(body)
        self.assertEqual(result.text, "")
        self.assertNotIn("header", result.units[1]["cells"][0])
        self.assertEqual(result.units[1]["cells"][1]["value"], "10万元")

    def test_hidden_text_automatic_numbers_and_table_revisions_require_review(self):
        hidden = '<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>旧金额</w:t></w:r></w:p>'
        numbering = '<w:p><w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>附件</w:t></w:r></w:p>'
        revised = row('<w:trPr><w:del w:id="1" w:author="test"/></w:trPr>', cell("过期产品"))
        body = hidden + numbering + "<w:tbl>" + row(cell("产品"), header=True) + revised + "</w:tbl>"
        result = self.parse(body)
        self.assertEqual(result.text, "产品")
        self.assertIn("hidden_text", result.units[0]["issues"])
        self.assertIn("automatic_numbering", result.units[1]["issues"])
        self.assertIn("tracked_change", result.units[3]["issues"])

    def test_cross_paragraph_field_results_do_not_enter_search(self):
        def field(marker):
            return f'<w:p><w:r><w:fldChar w:fldCharType="{marker}"/></w:r></w:p>'

        body = field("begin") + field("separate") + paragraph("字段缓存") + field("end") + paragraph("正式正文")
        result = self.parse(body)
        self.assertEqual(result.text, "正式正文")
        self.assertIn("field_content", result.units[2]["issues"])
        self.assertEqual(result.units[2]["value"], "字段缓存")

    def test_same_text_and_missing_header(self):
        header = row(cell("金额"), cell("金额"), header=True)
        result = self.parse("<w:tbl>" + header + row(cell("20"), cell("30")) + "</w:tbl>")
        self.assertEqual(result.text, "")
        self.assertEqual(result.units[1]["header_basis"], "unavailable")
        self.assertEqual([c["value"] for c in result.units[1]["cells"]], ["20", "30"])


if __name__ == "__main__":
    unittest.main()
