"""Read a ruled numeric PDF row from its original glyph positions for offline review."""
import argparse
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median
from typing import NamedTuple

from pypdf import PdfReader
from pypdf.errors import PyPdfError


class Unavailable(ValueError):
    """The source geometry cannot establish a complete row under this profile."""


_NUMBER = re.compile(r"[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?", re.ASCII)
_EPS = 0.02
_MAX_BYTES = 10 * 1024 * 1024


def _bounds(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


@dataclass(frozen=True)
class Frame:
    """Convert default PDF coordinates to displayed points, from the top left."""
    box: tuple
    rotation: int

    def point(self, x, y):
        left, bottom, right, top = self.box
        if self.rotation == 0:
            return x - left, top - y
        if self.rotation == 90:
            return y - bottom, x - left
        if self.rotation == 180:
            return right - x, y - bottom
        return top - y, right - x

    def native(self, x, y):
        left, bottom, right, top = self.box
        if self.rotation == 0:
            return left + x, top - y
        if self.rotation == 90:
            return left + y, bottom + x
        if self.rotation == 180:
            return right - x, bottom + y
        return right - y, top - x

    def display_box(self, box):
        x0, y0, x1, y1 = box
        return _bounds([self.point(x0, y0), self.point(x1, y1)])


def _rules(page, frame):
    """Only independent, painted, axis-aligned rectangles count. Clip paths do not."""
    stream = page.get_contents()
    if stream is None:
        raise Unavailable("no_rules")
    if page.get("/Annots"):
        raise Unavailable("unsupported_annotation_overlay")
    paths, rules, states = [], [], []
    clipped, ink = False, True
    for args, op in stream.operations:
        if op == b"q":
            states.append((clipped, ink))
        elif op == b"Q":
            clipped, ink = states.pop()
        elif op == b"cm" and list(args) != [1, 0, 0, 1, 0, 0]:
            raise Unavailable("transformed_graphics")
        elif op in (b"Do", b"INLINE IMAGE", b"sh", b"BMC", b"BDC"):
            raise Unavailable("unsupported_page_graphics")
        elif op == b"gs":
            state = page.get_inherited("/Resources")["/ExtGState"][args[0]].get_object()
            if (float(state.get("/ca", 1)) != 1 or state.get("/SMask", "/None") != "/None"
                    or state.get("/BM", "/Normal") != "/Normal"):
                raise Unavailable("nonopaque_graphics")
        elif op in (b"g", b"rg"):
            ink = any(float(channel) < 1 for channel in args)
        elif op == b"k":
            ink = any(float(channel) > 0 for channel in args)
        elif op in (b"cs", b"sc", b"scn") or (op == b"Tr" and int(args[0]) != 0):
            raise Unavailable("unsupported_rendering")
        elif op in (b"Tj", b"TJ", b"'", b'"') and not ink:
            raise Unavailable("invisible_text")
        elif op == b"re":
            x, y, w, h = map(float, args)
            paths.append(frame.display_box((x, y, x + w, y + h)))
        elif op in (b"W", b"W*"):
            clipped = True
        elif op in (b"m", b"l", b"c", b"v", b"y", b"h"):
            paths.append(None)
        elif op == b"n":
            paths.clear()
        elif op in (b"f", b"f*", b"F", b"s", b"S", b"b", b"B", b"b*", b"B*"):
            if op not in (b"f", b"f*", b"F") or clipped or len(paths) != 1 or paths[0] is None:
                raise Unavailable("unsupported_painted_path")
            left, top, right, bottom = paths.pop()
            # Wide filled areas can cover printed glyphs; this inspector does
            # not attempt to composite or reconstruct their paint order.
            if min(right - left, bottom - top) > 3:
                raise Unavailable("possible_text_occlusion")
            if ink and 0 < right - left <= 3 and bottom - top >= 8 * (right - left):
                rules.append((left, top, right, bottom))
    return sorted(rules)


def _checked_bands(header_bands, row_band, unit_band, height):
    headers = list(header_bands)
    if not 1 <= len(headers) <= 4:
        raise Unavailable("invalid_header_count")
    ordered = ([unit_band] if unit_band is not None else []) + headers + [row_band]
    last = 0
    for top, bottom in ordered:
        if not all(isfinite(v) for v in (top, bottom)) or not last <= top < bottom <= height:
            raise Unavailable("invalid_display_bands")
        last = bottom
    return headers



class Glyph(NamedTuple):
    left: float
    top: float
    right: float
    bottom: float
    text: str
    index: int


class SourceText:
    def __init__(self, textpage, raw, frame):
        self.textpage, self.raw, self.frame = textpage, raw, frame
        if textpage.count_chars() > 100_000:
            raise Unavailable("page_too_large")
        self.glyphs = []
        for i in range(textpage.count_chars()):
            char = chr(raw.FPDFText_GetUnicode(textpage, i))
            if char.isspace():
                continue
            self.glyphs.append(Glyph(*frame.display_box(textpage.get_charbox(i)), char, i))

    def check_band(self, band, separators):
        """Reject partially selected glyphs and glyphs touching divider ink."""
        top, bottom = band
        for glyph in self.glyphs:
            if glyph.bottom <= top or bottom <= glyph.top:
                continue
            if glyph.top < top - _EPS or glyph.bottom > bottom + _EPS:
                raise Unavailable("band_cuts_glyph")
            if glyph.text in ("\x00", "\ufffd") or any(
                    glyph.left < edge[2] and glyph.right > edge[0] for edge in separators):
                raise Unavailable("uncertain_glyph")

    def check_row(self, band):
        # Every letter and digit must intersect one shared scan line. Full
        # stops, commas and minus signs sit at different heights in one font.
        marks = [g for g in self.glyphs if band[0] <= (g.top + g.bottom) / 2 <= band[1]
                 and g.text.isalnum()]
        if not marks or max(g.top for g in marks) + _EPS >= min(g.bottom for g in marks):
            raise Unavailable("multiple_or_missing_text_rows")

    def read(self, left, right, band, *, field=None):
        top, bottom = band
        if right <= left:
            return ""
        native = _bounds([self.frame.native(left, top), self.frame.native(right, bottom)])
        text = " ".join(self.textpage.get_text_bounded(*native).split())
        glyphs = [g for g in self.glyphs if left - _EPS <= g.left and g.right <= right + _EPS
                  and top - _EPS <= g.top and g.bottom <= bottom + _EPS]
        if field == "number":
            for glyph in glyphs:
                obj = self.raw.FPDFText_GetTextObject(self.textpage, glyph.index)
                clip_path = self.raw.FPDFPageObj_GetClipPath(obj) if obj else None
                if not obj or (clip_path and self.raw.FPDFClipPath_CountPaths(clip_path) > 0):
                    raise Unavailable("clipped_numeric_text")
        if field and glyphs:
            # PDFium may concatenate independent text objects across an empty
            # column with no whitespace. Require one continuous horizontal run.
            gap_limit = max(2.0, median(g.bottom - g.top for g in glyphs))
            rightmost = min(g.left for g in glyphs)
            for glyph in sorted(glyphs):
                if glyph.left - rightmost > gap_limit:
                    raise Unavailable("disconnected_glyph_groups")
                rightmost = max(rightmost, glyph.right)
        if "".join(text.split()) != "".join(g.text for g in glyphs):
            raise Unavailable("inconsistent_text_selection")
        return text


def _preview(page, pdfium_page, textpage, raw, row_band, header_bands, unit_band):
    frame = Frame(pdfium_page.get_bbox(), pdfium_page.get_rotation())
    if frame.rotation not in (0, 90, 180, 270) or page.rotation % 360 != frame.rotation or page.user_unit != 1:
        raise Unavailable("unsupported_page_coordinates")
    width, height = pdfium_page.get_size()
    headers = _checked_bands(header_bands, row_band, unit_band, height)
    all_rules = _rules(page, frame)
    edges = [rule for rule in all_rules if rule[1] <= row_band[0] and rule[3] >= row_band[1]]
    if not 3 <= len(edges) <= 65:
        raise Unavailable("no_bounded_columns")
    if any(rule[0] < 0 or rule[2] > width for rule in edges):
        raise Unavailable("rule_outside_page")
    if any(a[2] >= b[0] for a, b in zip(edges, edges[1:])):
        raise Unavailable("overlapping_rules")
    if any(edge[1] < row_band[1] and edge[3] > row_band[0] and edge not in edges
           for edge in all_rules):
        raise Unavailable("partial_row_rule")
    source = SourceText(textpage, raw, frame)
    source.check_band(row_band, edges)
    source.check_row(row_band)
    if source.read(edges[-1][2], width, row_band):
        raise Unavailable("unbounded_trailing_text")
    spans = [(a[2], b[0]) for a, b in zip(edges, edges[1:])]
    first = source.read(*spans[0], row_band)
    # A table may have one ruled stub column. Some documents place its row
    # number outside the first vertical line. Both are part of the source label.
    start = 0
    if not _NUMBER.fullmatch(first):
        prefix = source.read(0, edges[0][0], row_band)
        stub = first
        if (prefix and not re.fullmatch(r"[0-9]+", prefix)) or not any(c.isalpha() for c in stub):
            raise Unavailable("ambiguous_stub_or_first_value")
        if stub.casefold().strip(". ") in {"na", "n/a", "n.a", "null", "nil", "none"}:
            raise Unavailable("ambiguous_stub_or_first_value")
        # A labelled header over an inferred stub is ambiguous. The separately
        # ruled row number plus a printed dot leader establishes a ledger stub.
        if any(source.read(*spans[0], band) for band in headers):
            if not prefix.isascii() or not prefix.isdigit() or not re.search(r"\.{3,}$", stub):
                raise Unavailable("labelled_first_cell")
        start = 1
    values = [source.read(left, right, row_band, field="number") for left, right in spans[start:]]
    if len(values) < 2 or not all(_NUMBER.fullmatch(value) for value in values):
        raise Unavailable("non_numeric_or_empty_cell")
    label = source.read(0, spans[start][0], row_band)
    if not any(char.isalpha() for char in label):
        raise Unavailable("missing_row_label")
    columns = [dict(x_range=list(span), headers=[], value=value)
               for span, value in zip(spans[start:], values, strict=True)]
    previous = set()
    for level, band in enumerate(headers):
        top, bottom = band
        if any(edge not in edges and edge[0] < edges[-1][2] and edge[2] > edges[start][0]
               and edge[1] < bottom and edge[3] > top for edge in all_rules):
            raise Unavailable("header_divider_without_row_divider")
        visible = [i for i, edge in enumerate(edges) if edge[1] <= top and edge[3] >= bottom]
        if any(top < edge[1] < bottom or top < edge[3] < bottom for edge in edges):
            raise Unavailable("rule_ends_in_header")
        if not previous.issubset(visible) or start not in visible or len(edges) - 1 not in visible:
            raise Unavailable("open_or_non_nested_header")
        previous = set(visible)
        if level == len(headers) - 1 and not set(range(start, len(edges))).issubset(visible):
            raise Unavailable("unbounded_leaf_header")
        source.check_band(band, [edges[i] for i in visible])
        for a, b in zip(visible, visible[1:]):
            if a < start:
                continue
            title = source.read(edges[a][2], edges[b][0], band, field="header")
            if not title and level == len(headers) - 1:
                raise Unavailable("missing_leaf_header")
            if title:
                for col in columns[a-start:b-start]:
                    col["headers"].append(title)
    if len({tuple(col["headers"]) for col in columns}) != len(columns):
        raise Unavailable("duplicate_column_headers")
    unit = None
    if unit_band is not None:
        source.check_band(unit_band, [])
        unit = source.read(0, width, unit_band)
        if not unit:
            raise Unavailable("missing_unit_text")
    return {"row_label": label, "unit_text": unit, "columns": columns}


def preview_table_row(path: Path, *, page_number: int, row_band, header_bands, unit_band=None) -> dict:
    """Read one human-selected row in displayed PDF points; no state or index writes."""
    result = {"status": "unavailable", "page_number": page_number, "columns": []}
    try:
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw
    except ImportError:
        return result | {"reason": "pdfium_unavailable"}
    try:
        header_bands = tuple(header_bands)
        with Path(path).open("rb") as source:
            data = source.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise Unavailable("document_too_large")
        reader = PdfReader(BytesIO(data))
        with pdfium.PdfDocument(data) as document:
            if type(page_number) is not int or not 1 <= page_number <= len(document):
                raise Unavailable("invalid_physical_page")
            with closing(document[page_number - 1]) as page, closing(page.get_textpage()) as text:
                row = _preview(reader.pages[page_number - 1], page, text, raw,
                               row_band, header_bands, unit_band)
    except Unavailable as exc:
        return result | {"reason": str(exc)}
    except (PyPdfError, pdfium.PdfiumError, OSError, IndexError, KeyError, ValueError, TypeError):
        return result | {"reason": "unreadable_source_or_request"}
    return result | {"status": "preview_only", "source_sha256": sha256(data).hexdigest(),
                     "display_bands": {"row": list(row_band), "headers": list(map(list, header_bands)),
                                       "unit": list(unit_band) if unit_band is not None else None}, **row}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--page", type=int, required=True, dest="page_number")
    parser.add_argument("--row-band", type=float, nargs=2, required=True, metavar=("TOP", "BOTTOM"))
    parser.add_argument("--header-band", type=float, nargs=2, action="append", required=True,
                        dest="header_bands", metavar=("TOP", "BOTTOM"))
    parser.add_argument("--unit-band", type=float, nargs=2, metavar=("TOP", "BOTTOM"))
    args = vars(parser.parse_args())
    result = preview_table_row(args.pop("pdf"), **args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "preview_only" else 1


if __name__ == "__main__":
    raise SystemExit(main())
