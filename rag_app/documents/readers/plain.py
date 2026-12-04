"""Line-based references for UTF-8 notes and Markdown source."""

import re

from markdown_it import MarkdownIt

from .document import Block, Document, Gap


def _markdown_lines(text: str, count: int) -> tuple[list[str], dict[int, tuple[int, str]]]:
    # CommonMark resolves reference images and distinguishes markup from fenced examples.
    lines = ["skip"] * count
    headings = {}
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    tables = []
    for i, token in enumerate(tokens):
        if not token.map:
            continue
        first, end = token.map
        if token.type == "table_open":
            tables.append((first, end))
        if token.type == "heading_open" and i + 1 < len(tokens):
            title = tokens[i + 1]
            headings[first] = (int(token.tag[1:]), title.content[:160])
        if token.type in {"fence", "code_block"}:
            state = "text"
        elif token.type == "html_block":
            source = token.content.strip()
            if source.startswith("<!--") and source.endswith("-->"):
                state = "skip"
            else:
                state = (
                    "image"
                    if re.search(r"<(?:img|picture)\b", source, re.I)
                    else "unsupported_layout"
                )
        elif token.type == "inline":
            children = token.children or []
            if any(
                c.type == "image"
                or (c.type == "html_inline" and re.search(r"<(?:img|picture)\b", c.content, re.I))
                for c in children
            ):
                state = "image"
            elif any(c.type == "html_inline" for c in children):
                state = "unsupported_layout"
            else:
                state = "text"
        else:
            continue
        lines[first:end] = [state] * (end - first)
        if state != "text":
            headings.pop(first, None)
    # Pipe tables need verified row/column semantics before they can support a judgment.
    for first, end in tables:
        lines[first:end] = ["table"] * (end - first)
    return lines, headings


def parse(raw: bytes, *, markdown: bool) -> Document:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("文本编码无法确认，请另存为 UTF-8 后导入。") from None
    if any(ord(c) < 32 and c not in "\r\n\t" for c in text):
        raise ValueError("文本含有无法显示的控制字符，请核对原文件。")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if len(lines) > 100_000:
        raise ValueError("文本超过十万行，请按章节拆分后导入。")
    states, titles = _markdown_lines(text, len(lines)) if markdown else (["text"] * len(lines), {})
    blocks, gaps = [], []
    headings: list[tuple[int, str]] = []

    def location(first: int, last: int, column: int = 1) -> dict:
        label = f"第 {first} 行" if first == last else f"第 {first}–{last} 行"
        return {
            "kind": "lines",
            "unit": len(blocks) + len(gaps) + 1,
            "label": label,
            "start_line": first,
            "end_line": last,
            "start_column": column,
            "heading": [h for _, h in headings],
        }

    i = 0
    while i < len(lines):
        first = i
        state, line = states[i], lines[i]
        i += 1
        if state == "skip" or not line.strip():
            continue
        if state != "text":
            while i < len(lines) and states[i] == state:
                i += 1
            gaps.append(Gap(state, location(first + 1, i)))
            continue
        if first in titles:
            level, title = titles[first]
            headings = [(d, h) for d, h in headings if d < level] + [(level, title)]
        if len(line) > 640:
            for offset in range(0, len(line), 640):
                part = line[offset : offset + 640]
                if part.strip():
                    blocks.append(Block(part, location(first + 1, i, offset + 1)))
            continue
        while (
            i < len(lines)
            and states[i] == "text"
            and i not in titles
            and lines[i].strip()
            and len(line) + 1 + len(lines[i]) <= 640
        ):
            line += "\n" + lines[i]
            i += 1
        blocks.append(Block(line, location(first + 1, i)))
    return Document(len(blocks) + len(gaps), blocks, gaps)
