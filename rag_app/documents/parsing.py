"""Select the parser for a supported original and return located document evidence."""
from pathlib import Path

from .evidence import ParsedDocument
from .formats import FORMATS
from .processing import parse_pdf
from .word import parse_docx


def parse_document(path: Path, suffix: str) -> ParsedDocument:
    reader = FORMATS[suffix].reader
    if reader == "pdf":
        return parse_pdf(path)
    if reader == "docx":
        return parse_docx(path)

    # Keep optional structured-format dependencies off the PDF/Word path.
    from .structured import parse_structured

    return parse_structured(path, suffix)
