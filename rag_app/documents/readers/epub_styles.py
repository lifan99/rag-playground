"""Resolve common static visibility declarations without executing or fetching book content."""

from collections.abc import Iterator
from xml.etree.ElementTree import Element

import cssselect2
import tinycss2


class UnresolvedStyles(ValueError):
    """This chapter needs its original EPUB reader to establish what is visible."""


# These properties can hide content or change its order in ways a text extractor cannot verify.
_LAYOUT = {
    "clip",
    "clip-path",
    "mask",
    "mask-image",
    "filter",
    "transform",
    "columns",
    "column-count",
    "order",
    "animation",
    "animation-name",
    "position",
    "text-indent",
}
_VISIBILITY = {"display", "visibility", "opacity", "content-visibility"}
_SHOWN = {
    "display": set(
        "block inline inline-block flex inline-flex grid inline-grid flow-root contents "
        "list-item table table-row table-cell table-caption table-row-group".split()
    ),
    "visibility": {"visible"},
    "content-visibility": {"visible", "auto"},
    "opacity": set(),
}


def _declarations(tokens) -> list:
    result = []
    for item in tinycss2.parse_declaration_list(tokens, skip_comments=True, skip_whitespace=True):
        if item.type != "declaration":
            raise UnresolvedStyles()
        name = item.lower_name
        values = [token for token in item.value if token.type not in {"whitespace", "comment"}]
        keywords = [getattr(token, "lower_value", "") for token in values]
        if name == "text-indent" and len(values) == 1 and values[0].type == "dimension":
            unit = values[0].lower_unit
            if 0 <= values[0].value <= {"em": 4, "rem": 4, "px": 64, "pt": 48}.get(unit, -1):
                continue
        if name in _LAYOUT:
            if keywords not in (["none"], ["auto"], ["normal"], ["static"], ["relative"]) and not (
                len(values) == 1 and getattr(values[0], "value", None) == 0
            ):
                result.append((name, "unknown", item.important))
            continue
        if name not in _VISIBILITY:
            continue
        if len(values) == 1 and keywords[0] in {"inherit", "initial", "unset"}:
            value = keywords[0]
        elif name == "opacity" and len(values) == 1 and values[0].type in {"number", "percentage"}:
            value = "hide" if values[0].value <= 0 else "show"
        elif (
            (name == "display" and keywords == ["none"])
            or (name == "visibility" and keywords in (["hidden"], ["collapse"]))
            or (name == "content-visibility" and keywords == ["hidden"])
        ):
            value = "hide"
        elif len(keywords) == 1 and keywords[0] in _SHOWN[name]:
            value = "show"
        else:
            value = "unknown"
        result.append((name, value, item.important))
    return result


def _matcher(sheets: Iterator[str | bytes]) -> cssselect2.Matcher:
    matcher = cssselect2.Matcher()
    size = count = 0
    for sheet in sheets:
        size += len(sheet)
        if size > 512 * 1024:
            raise UnresolvedStyles()
        options = {"skip_comments": True, "skip_whitespace": True}
        if isinstance(sheet, bytes):
            rules, _ = tinycss2.parse_stylesheet_bytes(sheet, **options)
        else:
            rules = tinycss2.parse_stylesheet(sheet, **options)
        for rule in rules:
            if rule.type == "at-rule" and rule.lower_at_keyword in {"charset", "font-face", "page"}:
                continue
            if rule.type != "qualified-rule":
                raise UnresolvedStyles()
            declarations = _declarations(rule.content)
            if not declarations:
                continue
            # Dynamic pseudo-classes and generated content depend on the reading environment.
            if len(rule.prelude) > 100 or any(t == ":" for t in rule.prelude):
                raise UnresolvedStyles()
            selectors = cssselect2.compile_selector_list(rule.prelude)
            count += len(selectors)
            if count > 512:
                raise UnresolvedStyles()
            for selector in selectors:
                matcher.add_selector(selector, declarations)
    return matcher


def hidden_elements(root: Element, sheets: Iterator[str | bytes]) -> set[Element]:
    """Match linked, embedded and inline CSS in cascade order, including hidden ancestors."""
    try:
        matcher = _matcher(sheets)
        hidden = set()
        # display:none and opacity:0 hide whole subtrees. visibility:hidden can be overridden.
        covered = set()
        states = {}
        for element in cssselect2.ElementWrapper.from_xml_root(root).iter_subtree():
            node = element.etree_element
            parent = element.parent.etree_element if element.parent is not None else None
            if (
                parent in covered
                or "hidden" in node.attrib
                or node.get("aria-hidden", "").lower() == "true"
            ):
                covered.add(node)
                hidden.add(node)
                continue
            styles = [entry[3] for entry in matcher.match(element)]
            if inline := node.get("style"):
                styles.append(_declarations(inline))
            normal, important = {}, {}
            for declarations in styles:
                for name, value, priority in declarations:
                    (important if priority else normal)[name] = value
            parent_state = states.get(parent, {})
            state = {"visibility": parent_state.get("visibility", "show")}
            for name, value in (normal | important).items():
                if value == "unknown":
                    raise UnresolvedStyles()
                if value == "inherit" or (value == "unset" and name == "visibility"):
                    value = parent_state.get(name, "show")
                state[name] = value
            states[node] = state
            if any(
                state.get(key) == "hide" for key in ("display", "opacity", "content-visibility")
            ):
                covered.add(node)
            if node in covered or state["visibility"] == "hide":
                hidden.add(node)
        return hidden
    except (cssselect2.SelectorError, RecursionError) as exc:
        raise UnresolvedStyles() from exc
