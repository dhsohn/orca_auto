"""Line-level ORCA input syntax: tokens, comments, route lines, and path quoting.

This is the bottom of the input-handling stack (``input_syntax`` <-
``input_blocks`` <- ``input_references`` and ``resource_directives`` <-
``input_validation``). Nothing here knows about ``%block`` structure, geometry
sections, or external file references; it turns one input line into
comment-free tokens with source spans, finds the value token after a key, and
renders what every rewriter shares: the ``!`` route line, a quoted or bare file
path, and the text of a rewritten input.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from orca_auto.core.confined_io import MAX_AGGREGATE_SNAPSHOT_BYTES
from orca_auto.core.utils.stable_fs import StableFsError, read_stable_regular_file_at

_SAFE_UNQUOTED_ORCA_PATH_RE = re.compile(r"^[A-Za-z0-9._/+\-]+$")


@dataclass(frozen=True)
class OrcaLineToken:
    value: str
    start: int
    end: int
    quoted: bool = False


def orca_line_tokens(line: str, *, start: int = 0) -> list[OrcaLineToken]:
    """Return non-comment ORCA tokens with source spans.

    ORCA permits both end-of-line ``#`` comments and ``# ... #`` inline
    comments.  Keeping spans lets callers replace path/value tokens without
    rebuilding the rest of the input line.
    """

    tokens: list[OrcaLineToken] = []
    index = max(0, int(start))
    while index < len(line):
        character = line[index]
        if character.isspace():
            index += 1
            continue
        if character == "#":
            closing = line.find("#", index + 1)
            if closing < 0:
                break
            index = closing + 1
            continue
        if character == "=":
            tokens.append(OrcaLineToken("=", index, index + 1))
            index += 1
            continue

        token_start = index
        if character in {'"', "'"}:
            quote = character
            index += 1
            value_chars: list[str] = []
            while index < len(line):
                character = line[index]
                if character == "\\" and index + 1 < len(line):
                    value_chars.append(line[index + 1])
                    index += 2
                    continue
                if character == quote:
                    index += 1
                    break
                value_chars.append(character)
                index += 1
            tokens.append(OrcaLineToken("".join(value_chars), token_start, index, quoted=True))
            continue

        while index < len(line):
            character = line[index]
            if character.isspace() or character in {"#", "="}:
                break
            index += 1
        tokens.append(OrcaLineToken(line[token_start:index], token_start, index))
    return tokens


def value_token_index(tokens: Sequence[OrcaLineToken], key_index: int) -> int:
    """Index of the value token after ``tokens[key_index]``, past one optional ``=``.

    ORCA accepts ``key value`` and ``key = value``. The result is
    ``len(tokens)`` or more when the key has no value.
    """

    value_index = key_index + 1
    if value_index < len(tokens) and tokens[value_index].value == "=":
        value_index += 1
    return value_index


def render_orca_input(lines: Sequence[str]) -> str:
    """The text of an input from its lines: trailing blank lines dropped, one final newline."""

    return "\n".join(lines).rstrip() + "\n"


def active_orca_line_text(line: str) -> str:
    """Return active ORCA tokens with closed ``# ... #`` comments removed."""

    return active_text_from_tokens(line, orca_line_tokens(line))


def active_text_from_tokens(line: str, tokens: Sequence[OrcaLineToken]) -> str:
    """:func:`active_orca_line_text` of ``line`` from its already-read ``tokens``."""

    if not tokens:
        return ""
    prefix = line[: tokens[0].start]
    indentation = prefix if not prefix or prefix.isspace() else ""
    return indentation + " ".join(token.value for token in tokens)


def active_orca_directive_text(line: str) -> str:
    """Return canonical active text for a percent-directive line."""

    return active_directive_text_from_tokens(line, orca_line_tokens(line))


def active_directive_text_from_tokens(line: str, tokens: Sequence[OrcaLineToken]) -> str:
    """:func:`active_orca_directive_text` of ``line`` from its already-read ``tokens``."""

    return re.sub(
        r"\A(?P<indent>\s*)%\s+(?=[A-Za-z])",
        r"\g<indent>%",
        active_text_from_tokens(line, tokens),
        count=1,
    )


def orca_route_tokens(line: str) -> list[OrcaLineToken]:
    """Return tokens after the first active ORCA ``!`` route marker."""

    return route_tokens_from(orca_line_tokens(line))


def route_tokens_from(tokens: Sequence[OrcaLineToken]) -> list[OrcaLineToken]:
    """:func:`orca_route_tokens` of a line from its already-read ``tokens``."""
    if not tokens:
        return []
    first = tokens[0]
    if first.value == "!":
        return list(tokens[1:])
    if not first.value.startswith("!"):
        return []
    compact_value = first.value[1:]
    if not compact_value:
        return list(tokens[1:])
    return [
        OrcaLineToken(
            compact_value,
            first.start + 1,
            first.end,
            quoted=first.quoted,
        ),
        *tokens[1:],
    ]


def orca_route_line(line: str) -> str | None:
    """Return one canonical active route line, or ``None`` for a non-route line."""

    return route_line_from_tokens(orca_line_tokens(line))


def route_line_from_tokens(tokens: Sequence[OrcaLineToken]) -> str | None:
    """:func:`orca_route_line` of a line from its already-read ``tokens``."""

    if not tokens or tokens[0].quoted or not tokens[0].value.startswith("!"):
        return None
    suffix = " ".join(token.value for token in route_tokens_from(tokens) if not token.quoted)
    return f"! {suffix}".rstrip()


def find_route_idx(lines: list[str]) -> int | None:
    for idx, line in enumerate(lines):
        if orca_route_line(line) is not None:
            return idx
    return None


def orca_route_lines(lines: list[str]) -> list[str]:
    """All route (``!``) lines of an ORCA input, stripped.

    ORCA accepts multiple route lines and allows ``%`` blocks before them, so
    callers deciding "does this input request X" must scan every route line,
    not just the first one. ``#`` comments are cut before returning: keyword
    regexes (TS/IRC/OPT/...) run on these lines, and a comment like
    ``# TS guess`` must never reclassify the job.
    """
    return [route for line in lines if (route := orca_route_line(line)) is not None]


def read_input_text(path: Path, *, max_bytes: int | None = None) -> str | None:
    """The text of an input or geometry file read once, or ``None`` when it cannot be used.

    The default limit is the generation budget, not one source's limit: the
    selected input of a run is its bound copy, which binding and claim-time
    verification accept up to that budget.

    Read through the stable regular-file reader: no final-symlink follow, no
    blocking on a FIFO, regular files only, within ``max_bytes``, and only if
    unchanged while read. A caller deriving metadata from an optional input
    (the job index, the molecule key) falls back on ``None`` instead of
    waiting on, or misreading, a file that is not a usable input.
    """
    try:
        payload, _status = read_stable_regular_file_at(
            path,
            max_bytes=MAX_AGGREGATE_SNAPSHOT_BYTES if max_bytes is None else max_bytes,
        )
    except (OSError, StableFsError):
        return None
    return payload.decode("utf-8", errors="ignore")


def input_file_lines(inp_path: Path) -> list[str]:
    """Lines of an input file as the route and ``%geom`` readers see them; ``[]`` when unreadable."""
    text = read_input_text(inp_path)
    return [] if text is None else text.splitlines()


def file_route_lines(inp_path: Path) -> list[str]:
    """:func:`orca_route_lines` of an input file; ``[]`` when unreadable."""
    return orca_route_lines(input_file_lines(inp_path))


def ensure_route_keywords(lines: list[str], keywords: list[str]) -> bool:
    idx = find_route_idx(lines)
    if idx is None:
        lines.insert(0, "! " + " ".join(keywords))
        return True

    current = orca_route_line(lines[idx])
    if current is None:
        raise ValueError("ORCA route index does not identify an active route line")
    tokens = orca_route_tokens(lines[idx])
    token_set = {token.value.upper() for token in tokens if not token.quoted}
    missing = [kw for kw in keywords if kw.upper() not in token_set]
    if not missing:
        return False
    # Preserve quoted arguments when editing the source. The classification
    # view deliberately excludes them.
    if any(token.quoted for token in tokens):
        current = "! " + " ".join(lines[idx][token.start : token.end] for token in tokens)
    lines[idx] = current + " " + " ".join(missing)
    return True


def format_relative_or_absolute(path: Path, base_dir: Path) -> str:
    resolved = path.resolve()
    base_resolved = base_dir.resolve()
    try:
        ref = resolved.relative_to(base_resolved)
    except ValueError:
        ref = resolved
    return str(ref).replace("\\", "/")


def quote_orca_path(path_text: str) -> str:
    escaped = path_text.replace('"', '\\"')
    return f'"{escaped}"'


def is_safe_unquoted_orca_path(path_text: str) -> bool:
    return bool(path_text and _SAFE_UNQUOTED_ORCA_PATH_RE.fullmatch(path_text))


def unquoted_orca_path(path_text: str) -> str:
    if not is_safe_unquoted_orca_path(path_text):
        raise ValueError(f"Unsafe unquoted ORCA input path reference: {path_text!r}")
    return path_text
