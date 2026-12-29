"""Path-profile pieces shared by the IRC and NEB reports.

Both drivers print a path summary (``IRC PATH SUMMARY`` / ``PATH SUMMARY FOR
NEB-TS``) as rows of ``label  E(Eh)  dE(kcal/mol)  max(|G|)  RMS(G) [<= MARKER]``
and an iteration table under direction/phase banners. The parsers and
renderers here are parameterised by those banners and column labels; the
report modules keep the driver-specific regexes, settings loops, and cards.
"""

from __future__ import annotations

import html
import math
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import TypeVar

from ..output_status import final_engine_text, is_execution_output_line, iter_output_lines
from .render import ChartSeries, line_chart_svg

_NUMBER = r"[-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?"


@dataclass(frozen=True)
class PathPoint:
    """One row of a path summary.

    ``position`` is the printed step (IRC) or image index (NEB) and ``None``
    for the ``TS`` row; ``order`` is the row's place in the table.
    """

    label: str
    order: int
    position: int | None
    energy_hartree: float
    relative_kcal: float
    max_gradient: float
    rms_gradient: float
    marker: str


@dataclass(frozen=True)
class IrcPathPoint(PathPoint):
    @property
    def step(self) -> int | None:
        return self.position


@dataclass(frozen=True)
class NebPathPoint(PathPoint):
    @property
    def image_index(self) -> int | None:
        return self.position


P = TypeVar("P", bound=PathPoint)


def execution_text_and_marker(text: str, marker: Callable[[str], bool]) -> tuple[str, bool]:
    """Check the driver marker on the same final-run lines used for the tables."""
    # final_engine_text normalizes CR and CRLF, so line lengths are offsets
    # into this text. Only split a retained span when a line is excluded.
    text = final_engine_text(text)
    spans: list[str] = []
    start = offset = 0
    found = False
    for line in iter_output_lines(text):
        if is_execution_output_line(line):
            found = found or marker(line)
        else:
            if start < offset:
                spans.append(text[start:offset])
            start = offset + len(line)
        offset += len(line)
    if not spans:
        return text[start:], found
    spans.append(text[start:])
    return "".join(spans), found


def path_summary_row_re(label_pattern: str, *, trailing_columns: bool = False) -> re.Pattern[str]:
    """Row regex: label, E, ΔE, max gradient, RMS gradient, optional ``<= MARKER``.

    ``trailing_columns`` also admits uncaptured numeric columns before the
    marker (IRC ``Monitor_Internals`` prints one per monitored coordinate).
    """
    trailing = rf"(?:\s+{_NUMBER})*" if trailing_columns else ""
    return re.compile(
        rf"^\s*({label_pattern})\s+({_NUMBER})\s+({_NUMBER})\s+({_NUMBER})\s+({_NUMBER})"
        rf"{trailing}(?:\s+<=\s*([A-Za-z-]+))?\s*$",
        re.IGNORECASE,
    )


def _table_lines(text: str) -> Iterator[str]:
    """Yield LF-delimited rows without allocating a list for the entire output.

    The driver has normalized CR and CRLF. Other separators inside an
    execution line must not expose additional table rows.
    """
    start = 0
    while (end := text.find("\n", start)) != -1:
        yield text[start:end]
        start = end + 1
    yield text[start:]


def parse_path_summary(
    text: str,
    *,
    header_re: re.Pattern[str],
    row_re: re.Pattern[str],
    point_type: type[P],
) -> tuple[P, ...]:
    """Rows of the last path summary in ``text``; a later summary replaces an earlier one."""
    points: list[P] = []
    in_summary = False
    for line in _table_lines(text):
        if header_re.search(line):
            in_summary = True
            points = []
            continue
        if not in_summary:
            continue
        match = row_re.match(line)
        if match is None:
            # A broken measurement would silently join non-adjacent points or
            # replace an endpoint. A later complete summary can still recover.
            if re.match(
                r"^\s*(?:TS|[-+]?\d+)\s+(?:[-+]?(?:nan|inf(?:inity)?)|\*{2,}|[-+]?\d)", line, re.I
            ):
                points.clear()
                in_summary = False
            elif points and not line.strip():
                in_summary = False
            continue
        measurements = tuple(float(match.group(i)) for i in range(2, 6))
        if not all(map(math.isfinite, measurements)):
            points.clear()
            in_summary = False
            continue
        label = match.group(1).upper()
        points.append(
            point_type(
                label=label,
                order=len(points),
                position=None if label == "TS" else int(label),
                energy_hartree=measurements[0],
                relative_kcal=measurements[1],
                max_gradient=measurements[2],
                rms_gradient=measurements[3],
                marker=(match.group(6) or "").upper(),
            )
        )
    return tuple(points)


def iter_phase_table_rows(
    text: str,
    *,
    phase_of_line: Callable[[str], str | None],
    row_re: re.Pattern[str],
) -> Iterator[tuple[str, re.Match[str]]]:
    """``(phase, row match)`` for iteration tables printed under phase banners.

    ``phase_of_line`` names the phase a banner line opens (IRC direction, NEB
    HEI/CI header), ``""`` for a line that ends the current phase, and ``None``
    for any other line. A table ends at the first non-blank, non-row line after
    its first row.
    """
    phase = ""
    table_started = False
    for line in _table_lines(text):
        new_phase = phase_of_line(line)
        if new_phase is not None:
            phase = new_phase
            table_started = False
            continue
        if not phase:
            continue
        match = row_re.match(line)
        if match is None and table_started and line.strip():
            phase = ""
            table_started = False
            continue
        if match is None:
            continue
        table_started = True
        if all(
            math.isfinite(float(token)) for token in line.split() if re.fullmatch(_NUMBER, token)
        ):
            yield phase, match


def attempt_detail_text(path_points: Sequence[PathPoint], *parts: str) -> str:
    """Attempt-chain detail cell: ``"N path pts"`` plus the non-empty driver ``parts``."""
    cells = [f"{len(path_points)} path pts"] if path_points else []
    cells.extend(part for part in parts if part)
    return ", ".join(cells)


def path_endpoints(points: Sequence[P]) -> tuple[P | None, P | None]:
    """First and last point; the second is ``None`` for a one-point path."""
    if not points:
        return None, None
    if len(points) == 1:
        return points[0], None
    return points[0], points[-1]


def path_marker_index(points: Sequence[PathPoint], marker: str) -> int | None:
    """Index of the first point whose ``marker`` or ``label`` equals ``marker``."""
    marker = marker.upper()
    for index, point in enumerate(points):
        if point.marker == marker or point.label == marker:
            return index
    return None


def path_marker_point(points: Sequence[P], marker: str) -> P | None:
    """The point :func:`path_marker_index` finds, or ``None``."""
    index = path_marker_index(points, marker)
    return None if index is None else points[index]


def path_table_html(
    points: Sequence[PathPoint],
    columns: Sequence[tuple[str, Callable[[PathPoint], str]]],
) -> str:
    """Path table with the given ``(header, cell)`` columns plus the marker column."""
    if not points:
        return ""
    rows = []
    for point in points:
        marker = f"<= {html.escape(point.marker)}" if point.marker else ""
        cells = "".join(f"<td>{cell(point)}</td>" for _header, cell in columns)
        rows.append(f"<tr>{cells}<td>{marker}</td></tr>")
    headers = "".join(f"<th>{header}</th>" for header, _cell in columns)
    return (
        f"<table><thead><tr>{headers}<th>Marker</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def path_profile_chart_svg(
    points: Sequence[PathPoint],
    *,
    x_of: Callable[[int], float],
    path_label: str,
    highlights: Sequence[tuple[str, str, int | None]],
    x_label: str,
    y_label: str,
    x_ticks: Sequence[float] | None = None,
) -> str:
    """Relative-energy profile with single-point ``(label, color, index)`` highlights."""
    if len(points) < 2:
        return ""
    coordinates = tuple((x_of(index), point.relative_kcal) for index, point in enumerate(points))
    series = [
        ChartSeries(
            label=path_label,
            color="#2f6fb2",
            dash="",
            points=coordinates,
        )
    ]
    for label, color, index in highlights:
        if index is None:
            continue
        series.append(
            ChartSeries(
                label=label,
                color=color,
                dash="",
                points=(coordinates[index],),
            )
        )
    return line_chart_svg(
        tuple(series),
        x_label=x_label,
        y_label=y_label,
        x_tick_fmt=".0f",
        x_ticks=x_ticks,
    )


__all__ = [
    "IrcPathPoint",
    "NebPathPoint",
    "PathPoint",
    "attempt_detail_text",
    "execution_text_and_marker",
    "iter_phase_table_rows",
    "parse_path_summary",
    "path_endpoints",
    "path_marker_index",
    "path_marker_point",
    "path_profile_chart_svg",
    "path_summary_row_re",
    "path_table_html",
]
