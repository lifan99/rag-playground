"""Separate a PDF page's searchable text from material that needs the original."""
import re

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ContentStream


_PATH_SEGMENTS = {b'l', b'c', b'v', b'y', b're'}
_PATH_PAINT = {b'S', b's', b'f', b'F', b'f*', b'B', b'B*', b'b', b'b*'}


def _drawing_kind(page, reader: PdfReader) -> str:
    """Inspect painting instructions, including invoked forms, without rendering pixels."""
    contents = page.get_contents()
    if contents is None:
        return 'none'
    pending = [(contents, page.get_inherited('/Resources'))]
    visited = set()
    has_vector = False
    while pending:
        stream, resources = pending.pop()
        key = (id(stream), id(resources))
        if key in visited:
            continue
        visited.add(key)
        content = stream if isinstance(stream, ContentStream) else ContentStream(stream, reader)
        path_has_segments = False
        for operands, operator in content.operations:
            if operator == b'INLINE IMAGE':
                return 'raster'
            if operator == b'Do':
                target = resources['/XObject'][operands[0]]
                subtype = target['/Subtype']
                if subtype == '/Image':
                    return 'raster'
                if subtype == '/Form':
                    local = target['/Resources'] if '/Resources' in target else resources
                    pending.append((target, local))
            elif operator in _PATH_SEGMENTS:
                path_has_segments = True
            elif operator in _PATH_PAINT:
                has_vector = has_vector or path_has_segments
                path_has_segments = False
            elif operator == b'n':
                # End a path without painting, including a completed clipping path.
                path_has_segments = False
            elif operator == b'sh':
                has_vector = True
    return 'vector' if has_vector else 'none'


_LEADER = re.compile(r"\.{4,}|…{2,}")
_TABLE_CAPTION = re.compile(r"^(?:table\s+[0-9]+|表\s*[0-9一二三四五六七八九十百]+)(?:\s*[.．:：、]|\s*$)", re.I)
_NUMBER = re.compile(r"[+\-−]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?%?")


def _numeric_row(line: str) -> bool:
    # pypdf can leave additional leaders separated by whitespace inside one row.
    fields = _LEADER.split(line)
    if len(fields) == 1 or not any(char.isalpha() for char in fields[0]):
        return False
    values = fields[-1].split()
    if len(values) < 3:
        return False
    numbers = 0
    for value in values:
        if value.casefold() in {"n/a", "na", "—", "–", "-", "…"}:
            continue
        if value.startswith("(") and value.endswith(")"):
            value = value[1:-1]
        if not _NUMBER.fullmatch(value):
            return False
        numbers += 1
    return numbers >= 2


def _unbound_table_columns(text: str) -> bool:
    """Recognize repeated dot-leader numeric rows or one row with a separate table caption."""
    if "...." not in text and "……" not in text:
        return False
    rows = 0
    caption = False
    for line in text.splitlines():
        if _numeric_row(line):
            rows += 1
        elif _TABLE_CAPTION.match(line.lstrip()):
            caption = True
        if rows >= 2 or (rows == 1 and caption):
            return True
    return False


def _graphics_quality(page, reader: PdfReader, text: str) -> dict:
    try:
        drawing = _drawing_kind(page, reader)
    except (PyPdfError, AttributeError, KeyError, IndexError, TypeError, ValueError):
        # A graphics inspection failure must not discard text that was extracted successfully.
        return {'quality': 'review', 'reason': 'graphics_inspection_failed'}
    if drawing == 'raster':
        return {'quality': 'review' if text else 'needs_ocr'}
    if drawing == 'vector' and not text:
        return {'quality': 'review', 'reason': 'vector_only'}
    return {'quality': 'ready' if text else 'no_text'}


def page_projection(page, reader: PdfReader) -> tuple[str, dict]:
    """Retain review text on its physical page, outside the chunk projection."""
    text = (page.extract_text() or "").strip()
    if "\ufffd" in text:
        reason = "replacement_character"
    elif _unbound_table_columns(text):
        reason = "unbound_table_columns"
    else:
        return text, _graphics_quality(page, reader, text)
    return "", {"quality": "review", "reason": reason, "preview_text": text}
