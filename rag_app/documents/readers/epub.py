"""Extract EPUB chapter paragraphs using the package reading order and local resources."""

import posixpath
from collections.abc import Iterator
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import Element, ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from .document import Block, Document, Gap
from .epub_styles import UnresolvedStyles, hidden_elements

_BREAKS = frozenset(
    "body section article div main aside blockquote figure figcaption p h1 h2 h3 h4 h5 h6 "
    "ol ul li dl dt dd pre header footer address hr".split()
)
_SKIP = {"script", "style", "head", "nav", "template", "noscript"}
_VISUAL = {
    "img": "image",
    "picture": "image",
    "svg": "drawing",
    "math": "formula",
    "sup": "formula",
    "sub": "formula",
    "table": "unsupported_layout",
    "object": "unsupported_layout",
    "iframe": "unsupported_layout",
    "canvas": "drawing",
    "video": "unsupported_layout",
    "audio": "unsupported_layout",
}
_XHTML = "http://www.w3.org/1999/xhtml"


def _xml(archive: ZipFile, resource: str) -> Element:
    # Apply limits while parsing, before constructing a deeply nested chapter in memory.
    if archive.getinfo(resource).file_size > 6 * 1024 * 1024:
        raise ValueError("电子书单个章节或清单过大。")
    depth = count = 0
    with archive.open(resource) as stream:
        events = ElementTree.iterparse(stream, events=("start", "end"))
        for event, _ in events:
            if event == "start":
                depth += 1
                count += 1
                if depth > 80 or count > 80_000:
                    raise ValueError("电子书章节结构过于复杂。")
            else:
                depth -= 1
        return events.root


def _local_resource(base: str, href: str) -> str | None:
    url = urlsplit(href)
    path = unquote(url.path)
    if (
        url.scheme
        or url.netloc
        or not path
        or path.startswith("/")
        or "\\" in path
        or any(ord(char) < 32 for char in path)
    ):
        return None
    name = posixpath.normpath(posixpath.join(posixpath.dirname(base), path))
    return None if name == ".." or name.startswith("../") else name


def _chapter_order(archive: ZipFile) -> tuple[list[str], bool]:
    saved_chapters = sorted(
        name
        for name in archive.namelist()
        if PurePosixPath(name).suffix.lower() in {".xhtml", ".html", ".htm"}
        and not name.startswith("META-INF/")
    )
    try:
        container = _xml(archive, "META-INF/container.xml")
        rootfile = container.find(".//{*}rootfile[@media-type='application/oebps-package+xml']")
        if rootfile is None:
            rootfile = container.find(".//{*}rootfile")
        package = (
            _local_resource("", rootfile.get("full-path", "")) if rootfile is not None else None
        )
        if not package:
            return saved_chapters, False
        root = _xml(archive, package)
    except (KeyError, ParseError):
        return saved_chapters, False

    entries = {}
    ambiguous = set()
    declared = set()
    for item in root.findall("./{*}manifest/{*}item"):
        key = item.get("id")
        if key:
            if key in entries:
                ambiguous.add(key)
            name = _local_resource(package, item.get("href", ""))
            entries[key] = name
            if (
                name in archive.NameToInfo
                and item.get("media-type") in {"application/xhtml+xml", "text/html"}
                and "nav" not in item.get("properties", "").split()
            ):
                declared.add(name)
    ordered = []
    seen = set()
    excluded = set()
    complete = True
    for itemref in root.findall("./{*}spine/{*}itemref"):
        key = itemref.get("idref")
        name = entries.get(key)
        if itemref.get("linear", "yes") == "no":
            excluded.add(name)
        elif name and name in archive.NameToInfo and key not in ambiguous and name not in seen:
            ordered.append(name)
            seen.add(name)
        else:
            complete = False
    if ordered and complete:
        return ordered, True

    # Without a complete spine, a resource can still confirm its own paragraph.
    candidates = sorted(declared) if entries else saved_chapters
    unavailable = seen | excluded
    return ordered + [name for name in candidates if name not in unavailable], False


def _stylesheets(archive: ZipFile, resource: str, root: Element) -> Iterator[str | bytes]:
    alternate_base = any(
        node.tag.rsplit("}", 1)[-1] == "base"
        or "{http://www.w3.org/XML/1998/namespace}base" in node.attrib
        for node in root.iter()
    )
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1].lower()
        linked = tag == "link" and "stylesheet" in node.get("rel", "").lower().split()
        if not linked and tag != "style":
            continue
        if (
            "alternate" in node.get("rel", "").lower().split()
            or "disabled" in node.attrib
            or node.get("media", "").strip().lower() not in {"", "all", "screen"}
        ):
            raise UnresolvedStyles()
        if linked:
            name = _local_resource(resource, node.get("href", ""))
            if (
                alternate_base
                or name not in archive.NameToInfo
                or archive.getinfo(name).file_size > 512 * 1024
            ):
                raise UnresolvedStyles()
            yield archive.read(name)
        else:
            yield "".join(node.itertext())


def _events(node: Element, hidden: set[Element]) -> Iterator[tuple[str, str]]:
    tag = node.tag.rsplit("}", 1)[-1].lower()
    if tag in _SKIP or "hidden" in node.attrib or node.get("aria-hidden") == "true":
        return
    if tag in _VISUAL:
        if node not in hidden:
            yield "gap", _VISUAL[tag]
        return
    if "}" in node.tag and not node.tag.startswith("{" + _XHTML + "}"):
        if node not in hidden:
            yield "gap", "unsupported_layout"
        return
    if tag in _BREAKS:
        yield "break", ""
    if tag == "br" and node not in hidden:
        yield "text", "\n"
    if node.text and node not in hidden:
        yield "text", node.text
    for child in node:
        yield from _events(child, hidden)
        if child.tail and node not in hidden:
            yield "text", child.tail
    if tag in _BREAKS:
        yield "break", ""


def _chapter(
    root: Element,
    location: dict,
    blocks: list[Block],
    gaps: list[Gap],
    sheets: Iterator[str | bytes],
) -> None:
    body = root.find("./{*}body")
    if body is None:
        gaps.append(Gap("unsupported_layout", location))
        return
    words: list[str] = []
    visual: list[str] = []
    number = 0
    try:
        hidden = hidden_elements(root, sheets)
    except UnresolvedStyles:
        gaps.append(
            Gap(
                "unsupported_layout", {**location, "label": f"{location['label']} · 样式可见性待核"}
            )
        )
        return
    for kind, value in _events(body, hidden):
        if kind == "text":
            words.append(value)
        elif kind == "gap":
            visual.append(value)
        elif words or visual:
            text = "".join(words).strip()
            if text or visual:
                number += 1
                locator = {
                    **location,
                    "paragraph": number,
                    "label": f"{location['label']} · 第 {number} 段",
                }
                # Text split by a diagram or formula does not establish a complete statement.
                if visual:
                    for index, issue in enumerate(visual, start=1):
                        gaps.append(Gap(issue, {**locator, "element": index}))
                else:
                    blocks.append(Block(text, locator))
            words.clear()
            visual.clear()
    if number == 0:
        gaps.append(Gap("blank", location))


def parse(raw: bytes) -> Document:
    blocks: list[Block] = []
    gaps: list[Gap] = []
    try:
        with ZipFile(BytesIO(raw)) as archive:
            if archive.read("mimetype") != b"application/epub+zip":
                raise ValueError("材料不是 EPUB 电子书。")
            chapters, ordered = _chapter_order(archive)
            if not chapters:
                raise ValueError("电子书没有可定位的章节。")
            for unit, resource in enumerate(chapters, start=1):
                label = f"第 {unit} 章" if ordered else "章节顺序待核"
                location = {
                    "kind": "epub",
                    "unit": unit,
                    "resource": resource,
                    "label": f"{label} · {resource}",
                }
                if not ordered:
                    gaps.append(Gap("unsupported_layout", location))
                try:
                    root = _xml(archive, resource)
                except ParseError:
                    gaps.append(Gap("unsupported_layout", location))
                    continue
                _chapter(root, location, blocks, gaps, _stylesheets(archive, resource, root))
    except (BadZipFile, KeyError, DefusedXmlException) as exc:
        raise ValueError("电子书容器或 XML 内容无法安全读取。") from exc
    return Document(len(chapters), blocks, gaps)
