"""Read visible slides in presentation order with per-shape citation anchors."""

from io import BytesIO
from itertools import groupby

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.ns import qn

from .document import Block, Document, Gap

_MATH = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_META = {qn("p:nvGrpSpPr"), qn("p:grpSpPr"), qn("p:extLst")}


def _unreadable_kind(node):
    if any(isinstance(n.tag, str) and n.tag.startswith(_MATH) for n in node.iter()):
        return "formula"
    if any(n.tag == qn("a:blip") for n in node.iter()):
        return "image"
    return "drawing"


def _hidden(shape):
    props = shape.element.xpath("./*/p:cNvPr")
    return bool(props and props[0].get("hidden") in {"1", "true"})


def _font_issue(properties):
    for props in properties:
        if (
            props.find(qn("a:noFill")) is not None
            or props.get("strike") in {"sngStrike", "dblStrike"}
            or props.xpath("./a:solidFill/*/a:alpha[@val='0']")
        ):
            return "unsupported_layout"
        if props.get("baseline", "0") not in {"0", "0%"}:
            return "formula"
    return None


def _shape_issue(shape, styles):
    role = "other"
    if shape.is_placeholder:
        role = (
            "title"
            if "TITLE" in shape.placeholder_format.type.name
            and shape.placeholder_format.type.name != "SUBTITLE"
            else "body"
        )
    issue = _font_issue(shape.element.xpath("./p:txBody/a:lstStyle/*/a:defRPr"))
    # Placeholder text styles can come from its corresponding layout and master.
    base = getattr(shape, "_base_placeholder", None)
    while base is not None and not issue:
        if _hidden(base):
            return "unsupported_layout"
        issue = _font_issue(
            base.element.xpath("./p:txBody/a:lstStyle/*/a:defRPr | ./p:txBody/a:p/a:pPr/a:defRPr")
        )
        base = getattr(base, "_base_placeholder", None)
    return issue or styles[role]


def _paragraph_parts(paragraph, inherited):
    # python-pptx ignores OMML and its alternate representations in .text. They
    # must break the quote even when both adjacent text runs are readable.
    default = _font_issue(paragraph._p.xpath("./a:pPr/a:defRPr")) or inherited
    runs = iter(paragraph.runs)
    for node in paragraph._p:
        if node.tag == qn("a:r"):
            run = next(runs)
            issue = _font_issue(node.xpath("./a:rPr")) or default
            if issue:
                yield issue, ""
            else:
                yield "text", run.text
        elif node.tag == qn("a:br"):
            yield "text", "\n"
        elif node.tag not in {qn("a:pPr"), qn("a:endParaRPr")}:
            yield _unreadable_kind(node), ""


def _text(shape, loc, blocks, issues, styles):
    inherited = _shape_issue(shape, styles)
    for number, paragraph in enumerate(shape.text_frame.paragraphs, 1):
        parts = groupby(_paragraph_parts(paragraph, inherited), key=lambda part: part[0])
        for segment, (kind, items) in enumerate(parts, 1):
            anchor = {
                **loc,
                "paragraph": number,
                "segment": segment,
                "label": f"{loc['label']} · 段落 {number}",
            }
            if kind == "text":
                text = "".join(value for _, value in items).strip()
                if text:
                    blocks.append(Block(text, anchor))
            else:
                issues.append(Gap(kind, anchor))


def _shapes(shapes, base, blocks, issues, styles):
    # Object enumeration is drawing order. Examine omitted XML children as well,
    # e.g. entire formulas represented by mc:AlternateContent beside p:sp objects.
    objects = {s.element: s for s in shapes}
    for number, element in enumerate(shapes._spTree, 1):
        shape = objects.get(element)
        if shape is None:
            if element.tag not in _META:
                loc = {**base, "element": number, "label": f"{base['label']} · 结构元素 {number}"}
                issues.append(Gap(_unreadable_kind(element), loc))
            continue
        if _hidden(shape):
            continue
        loc = {
            **base,
            "shape_id": shape.shape_id,
            "label": f"{base['label']} · 形状 {shape.shape_id}",
        }
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            issues.append(Gap("drawing", loc))
            _shapes(shape.shapes, loc, blocks, issues, styles)
        elif shape.has_text_frame:
            _text(shape, loc, blocks, issues, styles)
            if shape.shape_type not in (MSO_SHAPE_TYPE.TEXT_BOX, MSO_SHAPE_TYPE.PLACEHOLDER):
                issues.append(Gap(_unreadable_kind(element), loc))
        else:
            kind = "table" if shape.has_table else _unreadable_kind(element)
            issues.append(Gap(kind, loc))


def parse(raw: bytes) -> Document:
    presentation = Presentation(BytesIO(raw))
    blocks, issues = [], []
    default = _font_issue(presentation.element.xpath("./p:defaultTextStyle/*/a:defRPr"))
    for unit, slide in enumerate(presentation.slides, 1):
        if slide.element.get("show") in {"0", "false"}:
            continue
        master = slide.slide_layout.slide_master.element
        styles = {
            role: _font_issue(master.xpath(f"./p:txStyles/p:{role}Style/*/a:defRPr")) or default
            for role in ("title", "body", "other")
        }
        title_shape = slide.shapes.title
        title = ""
        if title_shape is not None and not _hidden(title_shape) and title_shape.has_text_frame:
            paragraphs = title_shape.text_frame.paragraphs
            inherited = _shape_issue(title_shape, styles)
            if all(
                kind == "text" for p in paragraphs for kind, _ in _paragraph_parts(p, inherited)
            ):
                title = title_shape.text.strip()
        label = f"第 {unit} 张幻灯片" + (f" · {title}" if title else "")
        loc = {
            "kind": "pptx",
            "unit": unit,
            "slide_id": slide.slide_id,
            "title": title,
            "label": label,
        }
        start = len(blocks)
        _shapes(slide.shapes, loc, blocks, issues, styles)
        body_shapes = {b.locator["shape_id"] for b in blocks[start:]}
        if title_shape is not None:
            body_shapes.discard(title_shape.shape_id)
        if len(body_shapes) > 1:
            issues.append(Gap("reading_order", loc))
        if slide.element.xpath("./p:cSld/p:bg//a:blip"):
            issues.append(Gap("image", loc))
    return Document(len(presentation.slides), blocks, issues)
