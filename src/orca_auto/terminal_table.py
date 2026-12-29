"""Display-width math for terminal tables: widths of wide and combining characters."""

from __future__ import annotations

import shutil
import unicodedata
from typing import Any


def terminal_max_width() -> int | None:
    """Return the usable terminal width, or ``None`` when it cannot be detected.

    ``shutil.get_terminal_size`` honors ``COLUMNS`` first, then queries the
    attached terminal. When output is piped (no terminal) the fallback of ``0``
    is returned here as ``None`` so piped/redirected output keeps full-width
    columns and stays stable for downstream scripts.
    """

    try:
        columns = shutil.get_terminal_size(fallback=(0, 0)).columns
    except (ValueError, OSError):
        return None
    return columns if columns > 0 else None


def table_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def char_width(char: str) -> int:
    if not char:
        return 0
    if unicodedata.combining(char):
        return 0
    if unicodedata.category(char) == "Cf":
        return 0
    if unicodedata.east_asian_width(char) in {"W", "F"}:
        return 2
    return 1


def display_width(value: str) -> int:
    text = table_text(value)
    if text.isascii():
        return len(text)
    return sum(char_width(char) for char in text)


def _prefix(text: str, limit: int) -> tuple[str, int]:
    """Return the longest fitting prefix and the columns it actually occupies."""
    if text.isascii():
        end = min(len(text), limit)
        return text[:end], end
    width = 0
    for index, char in enumerate(text):
        next_width = width + char_width(char)
        if next_width > limit:
            return text[:index], width
        width = next_width
    return text, width


def trim_to_width(value: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    return _prefix(table_text(value), max_width)[0]


def _truncate_with_width(text: str, limit: int) -> tuple[str, int]:
    if limit <= 0:
        return (text if display_width(text) <= limit else ""), 0
    prefix, width = _prefix(text, limit)
    if len(prefix) == len(text) or limit <= 3:
        return prefix, width
    prefix, width = _prefix(prefix, limit - 3)
    return prefix + "...", width + 3


def truncate(value: str, *, max_width: int) -> str:
    return _truncate_with_width(table_text(value), max_width)[0]


def fit_cell(value: str, width: int) -> str:
    """Truncate and pad to the column width, including gaps left by wide characters."""
    text, used = _truncate_with_width(table_text(value), width)
    return text + " " * (width - used)


def pad_right(value: str, width: int) -> str:
    padding = max(0, int(width) - display_width(value))
    return table_text(value) + (" " * padding)


__all__ = [
    "char_width",
    "display_width",
    "fit_cell",
    "pad_right",
    "table_text",
    "terminal_max_width",
    "trim_to_width",
    "truncate",
]
