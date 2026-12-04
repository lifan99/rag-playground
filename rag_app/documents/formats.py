"""Supported original-file suffixes, MIME types and parser families."""
from dataclasses import dataclass


@dataclass(frozen=True)
class FileFormat:
    media_type: str
    reader: str
    version: str = ""
    container: bool = False


_MARKDOWN = FileFormat("text/markdown", "markdown", "md-2")
_JPEG = FileFormat("image/jpeg", "jpeg", "jpeg-1")
FORMATS = {
    ".pdf": FileFormat("application/pdf", "pdf"),
    ".docx": FileFormat("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
    ".txt": FileFormat("text/plain", "txt", "txt-1"),
    ".md": _MARKDOWN,
    ".markdown": _MARKDOWN,
    ".pptx": FileFormat("application/vnd.openxmlformats-officedocument.presentationml.presentation", "pptx", "pptx-2", True),
    ".xlsx": FileFormat("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx", "xlsx-4", True),
    ".csv": FileFormat("text/csv", "csv", "csv-4"),
    ".tsv": FileFormat("text/tab-separated-values", "tsv", "tsv-4"),
    ".epub": FileFormat("application/epub+zip", "epub", "epub-2", True),
    ".png": FileFormat("image/png", "png", "png-1"),
    ".jpg": _JPEG,
    ".jpeg": _JPEG,
}
ORIGINAL_MEDIA_TYPES = {suffix: entry.media_type for suffix, entry in FORMATS.items()}
SUPPORTED_FORMATS_MESSAGE = "请选择以下格式：" + "、".join(FORMATS) + "。"


def original_suffix(filename: str) -> str | None:
    name = filename.lower()
    return next((suffix for suffix in FORMATS if name.endswith(suffix)), None)
