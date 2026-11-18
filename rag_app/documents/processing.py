"""Pure PDF/text processing; Store owns files, SQL, state and error conversion."""
from dataclasses import dataclass
from collections.abc import Iterator
from pathlib import Path
import re

from pypdf import PdfReader
from ..config import CHUNK_SIZE, CHUNK_OVERLAP, STOP, ChunkingSpec
from .evidence import make_parser_spec


@dataclass
class ParsedPDF:
    pages: list[tuple[int, str]]
    text: str
    title: str | None
    author: str | None
    parser_spec: dict



def parse_pdf(path: Path) -> ParsedPDF:
    reader = PdfReader(path)
    # 空白页也保留物理页号，避免后续引文与 PDF 页码错位；扫描页不会在这里自动做 OCR。
    pages = [(i + 1, (page.extract_text() or "").strip()) for i, page in enumerate(reader.pages)]
    text = "\n\n".join(page[1] for page in pages).strip()
    raw = reader.metadata
    return ParsedPDF(
        pages=pages, text=text,
        title=str(raw.title) if raw and isinstance(raw.title, str) else None,
        author=str(raw.author) if raw and isinstance(raw.author, str) else None,
        parser_spec=make_parser_spec(),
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


def technical_tokens(text: str) -> list[str]:
    # unicode61 会拆掉技术词的标点；转成十六进制后可作为完整 FTS 词项匹配。
    patterns = r'(?i)(?<!\w)(?:c\+\+|c#|\d+(?:\.\d+)+|--[a-z][\w-]*|(?:/[\w.-]+){2,})(?!\w)'
    return ['techx' + item.lower().encode('utf-8').hex() for item in re.findall(patterns, text)]


def lexical_tokens(text: str, mode: str, *, query=False) -> list[str]:
    # 文档 TF 保留重复词供 BM25 计频；查询始终去重，legacy_unique 仅用于旧基线对照。
    if mode not in ('legacy_unique', 'tf', 'tf_technical'):
        raise ValueError('Unknown lexical mode')
    values = tokenize_document(text)
    if mode == 'tf_technical':
        values.extend(technical_tokens(text))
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

