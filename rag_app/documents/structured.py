"""Project source-located readers onto the store's existing page/chunk contract."""
from functools import partial
from importlib.metadata import version
from pathlib import Path
from zipfile import BadZipFile

from defusedxml.common import DefusedXmlException
from lxml.etree import XMLSyntaxError
from openpyxl.utils.exceptions import InvalidFileException
from pptx.exc import PythonPptxError

from .evidence import ParsedDocument
from .formats import FORMATS
from .readers import containers, epub, image, plain, pptx, tabular


_READERS = {
    "txt": (partial(plain.parse, markdown=False), ()),
    "markdown": (partial(plain.parse, markdown=True), ("markdown-it-py",)),
    "pptx": (pptx.parse, ("python-pptx", "lxml", "defusedxml")),
    "xlsx": (partial(tabular.parse, extension=".xlsx"), ("openpyxl", "defusedxml")),
    "csv": (partial(tabular.parse, extension=".csv"), ()),
    "tsv": (partial(tabular.parse, extension=".tsv"), ()),
    "epub": (epub.parse, ("defusedxml", "cssselect2", "tinycss2")),
    "png": (partial(image.parse, expected_format="png"), ("pillow",)),
    "jpeg": (partial(image.parse, expected_format="jpeg"), ("pillow",)),
}


def parse_structured(path: Path, suffix: str) -> ParsedDocument:
    fmt = FORMATS[suffix]
    read, dependencies = _READERS[fmt.reader]
    raw = path.read_bytes()
    try:
        if fmt.container:
            containers.check_container(raw, fmt.reader)
        result = read(raw)
    except (BadZipFile, DefusedXmlException, XMLSyntaxError, InvalidFileException, PythonPptxError) as exc:
        raise ValueError("文档结构与声明的格式不符。") from exc

    # Storage ordinals stay contiguous; the locator keeps the original address.
    # A review-only block or unreadable region has no projection and cannot become a chunk.
    located = []
    for block in result.blocks:
        locator = block.locator
        ready = block.evidence_use == "eligible"
        unit = {"kind": block.kind, "label": locator["label"], "locator": locator,
                "quality": "ready" if ready else "review"}
        if not ready:
            unit["preview_text"] = block.text
        located.append((unit, block.text if ready else ""))
    for issue in result.issues:
        locator = issue.locator
        located.append(({"kind": "unreadable", "label": locator["label"], "locator": locator,
                         "quality": "needs_ocr" if issue.kind in {"needs_ocr", "image"} else "review",
                         "reason": issue.kind}, ""))
    if not located:
        raise ValueError("没有可读取或复核的来源位置。")
    located.sort(key=lambda item: item[0]["locator"]["unit"])
    units = [unit for unit, _ in located]
    pages = [(number, body) for number, (_, body) in enumerate(located, 1)]
    return ParsedDocument(
        pages=pages, text="\n\n".join(body for _, body in pages if body).strip(),
        title=None, author=None, units=units,
        parser_spec={"reader": fmt.reader, "version": fmt.version, "projection": "source-block/1",
                     "dependencies": {name: version(name) for name in dependencies}},
    )
