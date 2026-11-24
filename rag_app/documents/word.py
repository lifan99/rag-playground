"""Read the conventional Transitional DOCX main part into source-addressed units."""
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zlib import error as DecompressionError

from .evidence import ParsedDocument

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
_MAIN = "word/document.xml"
_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_MAX_XML_BYTES = 8 * 1024 * 1024
_MAX_UNITS = 15000
_MAX_PROJECTION_CHARS = 4 * 1024 * 1024
_PARSER = {"library": "zhiyuan-wordprocessingml", "version": 2,
           "profile": "transitional-main-body", "projection": "paragraph-or-declared-header-row/2"}


class _BoundedTree(ET.TreeBuilder):
    """Limit parser work before constructing the full tree for the selected part."""

    def __init__(self):
        super().__init__()
        self.count = 0
        self.depth = 0

    def start(self, tag, attrs):
        self.count += 1
        self.depth += 1
        if self.count > 150000 or self.depth > 96:
            raise ValueError("DOCX XML exceeds the supported structural limits")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)

    def doctype(self, *unused):
        raise ValueError("DOCX XML must not declare a document type")


def _read_xml(archive, name):
    info = archive.getinfo(name)
    if info.file_size > _MAX_XML_BYTES:
        raise ValueError("DOCX XML part exceeds the supported size")
    with archive.open(info) as stream:
        return ET.parse(stream, parser=ET.XMLParser(target=_BoundedTree())).getroot()


def _property_issues(properties):
    issues = set()
    for node in properties.iter():
        if node.tag in (_W + "vanish", _W + "webHidden", _W + "specVanish"):
            if node.get(_W + "val", "true") not in ("false", "off", "0"):
                issues.add("hidden_text")
        elif node.tag == _W + "numPr":
            issues.add("automatic_numbering")
        elif node.tag.startswith(_W) and (node.tag.endswith("Change") or node.tag in
                (_W + "ins", _W + "del", _W + "cellIns", _W + "cellDel", _W + "cellMerge")):
            issues.add("tracked_change")
    return issues


def _field_paragraphs(body):
    """A cached complex field can begin and end in different paragraphs or cells."""
    affected = set()
    depth = 0

    def scan(node, paragraph):
        nonlocal depth
        if node.tag == _W + "p":
            paragraph = node
            if depth:
                affected.add(node)
        if node.tag == _W + "fldChar":
            if paragraph is not None:
                affected.add(paragraph)
            marker = node.get(_W + "fldCharType")
            if marker == "begin":
                depth += 1
            elif marker == "end":
                depth = max(depth - 1, 0)
        for child in node:
            scan(child, paragraph)

    scan(body, None)
    return affected


def _paragraph(element, field_paragraphs):
    pieces = []
    issues = {"field_content"} if element in field_paragraphs else set()

    def visit(node):
        if node.tag in (_W + "p", _W + "r", _W + "hyperlink"):
            for child in node:
                visit(child)
        elif node.tag == _W + "t":
            pieces.append(node.text or "")
        elif node.tag in (_W + "br", _W + "cr"):
            pieces.append("\n")
        elif node.tag == _W + "tab":
            pieces.append("\t")
        elif node.tag == _W + "noBreakHyphen":
            pieces.append("\u2011")
        elif node.tag == _W + "softHyphen":
            pieces.append("\u00ad")
        elif node.tag in (_W + "drawing", _W + "pict", _W + "object"):
            issues.add("embedded_object")
        elif node.tag in (_W + "pPr", _W + "rPr"):
            issues.update(_property_issues(node))
        elif node.tag not in (_W + "bookmarkStart",
                              _W + "bookmarkEnd", _W + "proofErr", _W + "lastRenderedPageBreak"):
            issues.add("unsupported_inline_content")

    visit(element)
    return "".join(pieces), issues


def _grid_int(node, default, minimum):
    if node is None:
        return default
    value = int(node.get(_W + "val", ""))
    if not minimum <= value <= 10000:
        raise ValueError("Invalid DOCX table grid position")
    return value


def _table_row(row, field_paragraphs):
    cells, issues = [], set()
    before = _grid_int(row.find(f"{_W}trPr/{_W}gridBefore"), 0, 0)
    after = _grid_int(row.find(f"{_W}trPr/{_W}gridAfter"), 0, 0)
    if before or after:
        issues.add("omitted_cells")
    column = before + 1
    for tc in row:
        if tc.tag in (_W + "trPr", _W + "tblPrEx"):
            issues.update(_property_issues(tc))
            continue
        if tc.tag != _W + "tc":
            issues.add("unsupported_row_content")
            continue
        span = _grid_int(tc.find(f"{_W}tcPr/{_W}gridSpan"), 1, 1)
        cell = {"column": column, "column_span": span}
        for merge in ("vMerge", "hMerge"):
            node = tc.find(f"{_W}tcPr/{_W}{merge}")
            if node is not None:
                cell[merge] = node.get(_W + "val", "continue")
                issues.add("merged_cells")
        if span != 1:
            issues.add("merged_cells")
        paragraphs = []
        for child in tc:
            if child.tag == _W + "p":
                raw, problems = _paragraph(child, field_paragraphs)
                paragraphs.append(raw)
                issues.update(problems)
            elif child.tag == _W + "tbl":
                cell["nested_tables"] = cell.get("nested_tables", 0) + 1
                issues.add("nested_table")
            elif child.tag == _W + "tcPr":
                issues.update(_property_issues(child))
            else:
                issues.add("unsupported_cell_content")
        cell["value"] = "\n".join(paragraphs)
        cells.append(cell)
        column += span
    return cells, column - 1 + after, issues


def _table_units(table, locator, field_paragraphs):
    grid = table.find(_W + "tblGrid")
    width = len(grid.findall(_W + "gridCol")) if grid is not None else 0
    rows = table.findall(_W + "tr")
    if not rows:
        yield {"kind": "unsupported", "locator": locator, "label": f"表 {locator['table']}",
               "quality": "review", "issues": ["no_direct_rows"]}, ""
        return
    if len(rows) > _MAX_UNITS:
        raise ValueError("DOCX table exceeds the supported row count")

    data = [_table_row(row, field_paragraphs) for row in rows]
    headers = [c["value"].strip() for c in data[0][0]]
    expected = width or data[0][1]
    structure_issues = set()
    for child in table:
        if child.tag in (_W + "tblPr", _W + "tblGrid"):
            structure_issues.update(_property_issues(child))
    if any(child.tag not in (_W + "tblPr", _W + "tblGrid", _W + "tr") for child in table):
        structure_issues.add("unsupported_table_content")
    if any(size != expected for _, size, _ in data):
        structure_issues.add("inconsistent_grid")
    def marked(row):
        flag = row.find(f"{_W}trPr/{_W}tblHeader")
        return flag is not None and flag.get(_W + "val", "true") not in ("false", "off", "0")

    if any(marked(row) for row in rows[1:]):
        structure_issues.add("multiple_header_rows")
    declared = marked(rows[0])
    if (not declared or data[0][2] or not headers or not all(headers)
            or len({h.casefold() for h in headers}) != len(headers)):
        structure_issues.add("ambiguous_headers")
    # Bound repeated header expansion on a single row before emitting its projection.
    header_len = sum(map(len, headers))
    for i, (cells, _, problems) in enumerate(data, 1):
        issues = structure_issues | problems
        header_basis = "unavailable" if issues else "declared_first_row"
        unit = {"kind": "table_row", "locator": {**locator, "row": i},
                "label": f"表 {locator['table']}，第 {i} 行", "cells": cells,
                "header_basis": header_basis, "quality": "review" if issues else "ready"}
        if issues:
            unit["issues"] = sorted(issues)
            yield unit, ""
            continue
        if len(cells) != len(headers):
            raise ValueError("DOCX row does not match its column headers")
        if header_len + sum(len(c["value"]) for c in cells) > _MAX_PROJECTION_CHARS:
            raise ValueError("DOCX row exceeds the supported projection size")
        for cell, header in zip(cells, headers):
            cell.update(header=header, header_row=1)
        if i == 1:
            projection = " | ".join(headers)
        else:
            projection = " | ".join(f"{c['header']} = {c['value'].strip()}" for c in cells)
        yield unit, projection


def _body_units(body):
    field_paragraphs = _field_paragraphs(body)
    paragraph = table = 0
    for block, child in enumerate(body, 1):
        locator = {"part": _MAIN, "body_block": block}
        if child.tag == _W + "p":
            paragraph += 1
            raw, issues = _paragraph(child, field_paragraphs)
            unit = {"kind": "paragraph", "locator": {**locator, "paragraph": paragraph},
                    "label": f"正文第 {paragraph} 段", "value": raw, "quality": "review" if issues else "ready"}
            if issues:
                unit["issues"] = sorted(issues)
            # Text in a drawing or revision markup is never spliced into adjacent body text.
            yield unit, "" if issues else raw.strip()
        elif child.tag == _W + "tbl":
            table += 1
            yield from _table_units(child, {**locator, "table": table}, field_paragraphs)
        elif child.tag != _W + "sectPr":
            yield {"kind": "unsupported", "locator": locator, "label": f"正文块 {block}",
                   "quality": "review", "issues": ["unsupported_body_block"]}, ""


def parse_docx(path: Path) -> ParsedDocument:
    """One source unit per top-level paragraph or table row, in body order."""
    try:
        with ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) > 4096 or len(set(names)) != len(names):
                raise ValueError("Unsupported DOCX package directory")
            rels = _read_xml(archive, "_rels/.rels")
            main = [r for r in rels.findall(_PKG_REL + "Relationship") if r.get("Type") == _OFFICE_REL]
            if (len(main) != 1 or main[0].get("Target") not in (_MAIN, "/" + _MAIN)
                    or main[0].get("TargetMode", "Internal") != "Internal"):
                raise ValueError("Unsupported DOCX main document location")
            types = _read_xml(archive, "[Content_Types].xml")
            if not any(item.get("PartName") == "/" + _MAIN and item.get("ContentType") == _MAIN_TYPE
                       for item in types.findall(_CT + "Override")):
                raise ValueError("DOCX main part has an unsupported type")
            root = _read_xml(archive, _MAIN)
            body = root.find(_W + "body")
            if root.tag != _W + "document" or body is None:
                raise ValueError("Unsupported DOCX main body")
            title = author = None
            if "docProps/core.xml" in names:
                core = _read_xml(archive, "docProps/core.xml")
                dc = "{http://purl.org/dc/elements/1.1/}"
                title, author = core.findtext(dc + "title"), core.findtext(dc + "creator")
    except (BadZipFile, DecompressionError, EOFError, LookupError, ET.ParseError, RuntimeError) as exc:
        raise ValueError("Cannot read the DOCX package") from exc

    pages, units = [], []
    total = 0
    for index, (unit, projection) in enumerate(_body_units(body), 1):
        total += len(projection)
        if index > _MAX_UNITS or total > _MAX_PROJECTION_CHARS:
            raise ValueError("DOCX exceeds the supported projection limits")
        units.append(unit)
        pages.append((index, projection))
    if not units:
        units.append({"kind": "unsupported", "locator": {"part": _MAIN},
                      "label": "文档正文", "quality": "review", "issues": ["empty_body"]})
        pages.append((1, ""))
    return ParsedDocument(pages, "\n\n".join(text for _, text in pages if text),
                      title, author, dict(_PARSER), units)
