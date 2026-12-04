"""Pure PDF/text processing; Store owns files, SQL, state and error conversion."""
from collections.abc import Iterator
from pathlib import Path
import re

from pypdf import PdfReader
from ..config import CHUNK_SIZE, CHUNK_OVERLAP, STOP, ChunkingSpec
from .pdf_quality import page_projection
from .evidence import ParsedDocument as ParsedPDF, make_parser_spec


def parse_pdf(path: Path) -> ParsedPDF:
    reader = PdfReader(path)
    # 空白页也保留物理页号，避免后续引文与 PDF 页码错位；扫描页不会在这里自动做 OCR。
    pages = []
    units = []
    for number, page in enumerate(reader.pages, 1):
        page_text, quality = page_projection(page, reader)
        pages.append((number, page_text))
        units.append({
            'kind': 'page', 'label': f'第 {number} 页', 'locator': {'page': number},
            **quality,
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

