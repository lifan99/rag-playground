"""Pure PDF/text processing; Store owns files, SQL, state and error conversion."""
from collections.abc import Iterator
from pathlib import Path
import re

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ContentStream
from ..config import CHUNK_SIZE, CHUNK_OVERLAP, STOP, ChunkingSpec
from .evidence import ParsedDocument as ParsedPDF, make_parser_spec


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


def _page_quality(page, reader: PdfReader, page_text: str) -> dict:
    if '\ufffd' in page_text:
        return {'quality': 'review', 'reason': 'replacement_character'}
    try:
        drawing = _drawing_kind(page, reader)
    except (PyPdfError, AttributeError, KeyError, IndexError, TypeError, ValueError):
        # A graphics inspection failure must not discard text that was extracted successfully.
        return {'quality': 'review', 'reason': 'graphics_inspection_failed'}
    if drawing == 'raster':
        return {'quality': 'review' if page_text else 'needs_ocr'}
    if drawing == 'vector' and not page_text:
        return {'quality': 'review', 'reason': 'vector_only'}
    return {'quality': 'ready' if page_text else 'no_text'}


def parse_pdf(path: Path) -> ParsedPDF:
    reader = PdfReader(path)
    # 空白页也保留物理页号，避免后续引文与 PDF 页码错位；扫描页不会在这里自动做 OCR。
    pages = []
    units = []
    for number, page in enumerate(reader.pages, 1):
        page_text = (page.extract_text() or "").strip()
        pages.append((number, page_text))
        units.append({
            'kind': 'page', 'label': f'第 {number} 页', 'locator': {'page': number},
            **_page_quality(page, reader, page_text),
        })
    text = "\n\n".join(page[1] for page in pages).strip()
    raw = reader.metadata
    return ParsedPDF(
        pages=pages, text=text,
        title=str(raw.title) if raw and isinstance(raw.title, str) else None,
        author=str(raw.author) if raw and isinstance(raw.author, str) else None,
        parser_spec=make_parser_spec(), units=units,
    )


def tokenize_document(text: str) -> list[str]:
    """ASCII words plus Chinese bigrams; explicit lexical retrieval, not embeddings."""
    text = text.lower()
    words = re.findall(r"[a-z0-9_]+", text)
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        words.extend(run[i:i + 2] for i in range(len(run) - 1))
    return [w for w in words if w not in STOP and (len(w) > 1 or w.isdigit())]


def terms(text: str) -> list[str]:
    """Compatibility query tokenizer: unique terms, never document frequencies."""
    return list(dict.fromkeys(tokenize_document(text)))


# A language name may touch Chinese prose, but cannot be a fragment of an
# ASCII identifier, qualified member, or longer symbolic suffix.
_LANGUAGE_NAME = re.compile(r'(?<![A-Za-z0-9_.*+#])[Cc](?:\+\+|#)(?![A-Za-z0-9_*+#]|\.[A-Za-z0-9_])')
_TECHNICAL_TERM = re.compile(_LANGUAGE_NAME.pattern + r'|(?i:(?<!\w)(?:\d+(?:\.\d+)+|--[a-z][\w-]*|(?:/[\w.-]+){2,})(?!\w))')


def technical_tokens(text: str, *, language_names_only=False) -> list[str]:
    # unicode61 会拆掉技术词的标点；转成十六进制后可作为完整 FTS 词项匹配。
    pattern = _LANGUAGE_NAME if language_names_only else _TECHNICAL_TERM
    return ['techx' + item.lower().encode('utf-8').hex() for item in pattern.findall(text)]


def lexical_tokens(text: str, mode: str, *, query=False) -> list[str]:
    # 文档 TF 保留重复词供 BM25 计频；查询始终去重，legacy_unique 仅用于旧基线对照。
    if mode not in ('legacy_unique', 'tf', 'tf_technical'):
        raise ValueError('Unknown lexical mode')
    values = tokenize_document(text)
    if mode != 'legacy_unique':
        values.extend(technical_tokens(text, language_names_only=mode == 'tf'))
    return list(dict.fromkeys(values)) if query or mode == 'legacy_unique' else values


def page_chunks(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> Iterator[tuple[int, int, str]]:
    spec = ChunkingSpec(size, overlap)
    for start in range(0, len(text), spec.size - spec.overlap):
        piece = text[start:start + size]
        if piece.strip():
            # 只用 strip 判断是否为空，不裁剪返回正文，保证块文本与页内字符区间一致。
            yield start, start + len(piece), piece
        if start + size >= len(text):
            break

