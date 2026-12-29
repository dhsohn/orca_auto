"""Render a :class:`~orca_auto.core.messaging.richtext.Message` for Slack.

Top-level ``text`` is plain with Markdown off; ``&``, ``<`` and ``>`` are escaped
so nothing in a message can mention or link. Top-level ``blocks`` are native
``rich_text`` blocks whose leaves are typed ``text`` elements only (never
``mrkdwn`` or link/mention element types).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from .richtext import Field, Message

_MAX_TEXT_CHARS = 3000
_MAX_VISIBLE_CHARS = 3000
_MAX_TEXT_LEAVES = 200
_HEADER_LIMIT = 150
_TRUNCATION_MARK = "…"

_SEVERITY_GLYPHS: dict[str, str] = {
    "info": "ℹ️",
    "success": "✅",
    "warning": "⚠️",
    "error": "❌",
}


def _escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    mark_len = len(_TRUNCATION_MARK)
    if limit <= mark_len:
        return _TRUNCATION_MARK[:limit]
    return value[: limit - mark_len] + _TRUNCATION_MARK


def _non_empty(value: str, *, limit: int) -> str:
    trimmed = _truncate(value.strip(), limit)
    return trimmed or "-"


def _text_leaf(text: str, *, bold: bool = False, code: bool = False) -> dict[str, object]:
    leaf: dict[str, object] = {"type": "text", "text": text}
    style: dict[str, bool] = {}
    if bold:
        style["bold"] = True
    if code:
        style["code"] = True
    if style:
        leaf["style"] = style
    return leaf


def _rich_text_block(*sections: dict[str, object]) -> dict[str, object]:
    return {"type": "rich_text", "elements": list(sections)}


def _rich_text_section(*elements: dict[str, object]) -> dict[str, object]:
    return {"type": "rich_text_section", "elements": list(elements)}


def _field_value(field: Field) -> str:
    return "".join(span.text for span in field.value)


def _field_line(field: Field) -> str:
    value = _field_value(field)
    return f"{field.label}: {value}"


@dataclass(frozen=True)
class _Leaf:
    text: str
    bold: bool = False
    code: bool = False


def _message_leaves(message: Message) -> Iterator[_Leaf]:
    """Yield nonempty text elements in display order, including separators."""
    glyph = _SEVERITY_GLYPHS.get(message.severity, _SEVERITY_GLYPHS["info"])
    prefix = f"{glyph} "
    yield _Leaf(prefix)
    yield _Leaf(_non_empty(message.title, limit=max(1, _HEADER_LIMIT - len(prefix))), bold=True)
    author = (message.author or "").strip()
    if author:
        yield _Leaf(f" · {author}")

    separator = "\n"
    for group in message.groups:
        if not group.items:
            continue
        for field in group.items:
            yield _Leaf(separator)
            yield _Leaf(f"{field.label}: ", bold=True)
            has_value = False
            for span in field.value:
                if span.text:
                    has_value = True
                    yield _Leaf(span.text, code=span.style == "code")
            if not has_value:
                yield _Leaf("-")
            separator = "\n"
        separator = "\n\n"


def _bounded_elements(message: Message) -> list[dict[str, object]]:
    """Look ahead one leaf to distinguish an exact fit from omitted content."""
    leaves = _message_leaves(message)
    current = next(leaves, None)
    remaining = _MAX_VISIBLE_CHARS
    elements: list[dict[str, object]] = []
    while current is not None:
        following = next(leaves, None)
        text = current.text
        at_limit = len(text) == remaining or len(elements) + 1 == _MAX_TEXT_LEAVES
        omitted = len(text) > remaining or (at_limit and following is not None)
        if omitted:
            text = text[: remaining - len(_TRUNCATION_MARK)] + _TRUNCATION_MARK
        elements.append(_text_leaf(text, bold=current.bold, code=current.code))
        if omitted:
            break
        remaining -= len(text)
        current = following
    return elements


def render_slack_text(message: Message) -> str:
    """Return the plain-text Slack body for ``message``."""

    headline = _escape(message.title)
    if message.author:
        headline = f"{_escape(message.author)}: {headline}"
    lines = [headline]
    for group in message.groups:
        lines.extend(_escape(_field_line(item)) for item in group.items)
    return _truncate("\n".join(lines), _MAX_TEXT_CHARS)


def render_slack_blocks(message: Message) -> list[dict[str, Any]]:
    """Return top-level ``rich_text`` Block Kit blocks for ``message``."""

    return [_rich_text_block(_rich_text_section(*_bounded_elements(message)))]


__all__ = [
    "render_slack_blocks",
    "render_slack_text",
]
