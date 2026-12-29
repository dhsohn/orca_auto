"""NEB-TS job report: CI-NEB path profile, TS refinement, frequencies."""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..evidence import final_out_path, parsed_final_output, parsed_output_facts
from ..frequencies import FrequencyAnalysis, ModeSummary, is_ts_refinement_banner, mode_summaries
from ..output_status import final_engine_text, is_execution_output_line, iter_output_lines
from ..parser import KCAL_PER_HARTREE
from ..parser.extractors import parse_optimization_cycles
from .attempts import (
    AttemptReportRow,
    attempt_chain_section,
    attempt_dicts,
    attempt_index_for_output,
    attempt_report_rows,
    attempts_metric_card,
    latest_attempt_with_content,
    latest_frequency_analysis,
    latest_optimization_progress,
    parse_attempt_output,
    with_details,
)
from .modes import vibrational_summary_section
from .path import (
    NebPathPoint,
    PathPoint,
    attempt_detail_text,
    iter_phase_table_rows,
    parse_path_summary,
    path_marker_index,
    path_marker_point,
    path_profile_chart_svg,
    path_summary_row_re,
    path_table_html,
)
from .render import (
    ChartSeries,
    ReportComponent,
    ReportHeader,
    job_meta_html,
    line_chart_svg,
    metric_card,
    relative_energy_cycle_chart_svg,
    status_badges,
)
from .settings import ReportSetting, match_dotted_setting, settings_table_html

_NEB_SETTINGS_HEADER_RE = re.compile(r"^\s*NEB settings\s*$", re.IGNORECASE)
_HEI_HEADER_RE = re.compile(r"\bE\(HEI\)-E\(0\)", re.IGNORECASE)
_CI_HEADER_RE = re.compile(r"\bE\(CI\)-E\(0\)", re.IGNORECASE)
_NEB_ITERATION_RE = re.compile(
    r"^\s*([A-Za-z][\w-]*)\s+"
    r"(\d+)\s+"
    r"(\d+)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?)\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?)"
    r"(?:\s+([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?))?"
    r"(?:\s+([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?))?\s*$"
)
_PATH_SUMMARY_HEADER_RE = re.compile(r"\bPATH SUMMARY FOR\s+(?:ZOOM-)?NEB(?:-TS|-CI)?\b", re.I)
_PATH_SUMMARY_ROW_RE = path_summary_row_re(r"TS|\d+")
_POSSIBLE_INTERMEDIATE_RE = re.compile(
    r"Possible intermediate minimum found at image\(s\):\s*([^\n]+)", re.IGNORECASE
)
_NEB_CONVERGED_RE = re.compile(
    r"^[ \t*]*THE[ \t]+NEB[ \t]+OPTIMIZATION[ \t]+HAS[ \t]+CONVERGED[ \t*]*$", re.I | re.M
)


@dataclass(frozen=True)
class NebIterationPoint:
    phase: str
    iteration: int
    image: int
    delta_e_hartree: float
    max_force: float
    rms_force: float
    ci_max_force: float | None
    ci_rms_force: float | None


@dataclass(frozen=True)
class NebParsedOutput:
    settings: tuple[ReportSetting, ...]
    iterations: tuple[NebIterationPoint, ...]
    path_points: tuple[NebPathPoint, ...]
    possible_intermediates: tuple[str, ...]
    neb_converged: bool
    ts_converged: bool
    ts_steps: tuple[tuple[int, float], ...] = ()


@dataclass(frozen=True)
class NebReportData:
    header: ReportHeader
    formula: str
    method: str
    basis_set: str
    attempts: tuple[AttemptReportRow, ...]
    settings: tuple[ReportSetting, ...]
    iterations: tuple[NebIterationPoint, ...]
    path_points: tuple[NebPathPoint, ...]
    possible_intermediates: tuple[str, ...]
    neb_converged: bool
    ts_converged: bool
    ts_steps: tuple[tuple[int, float], ...]
    final_energy: float | None
    imaginary_count: int | None
    mode_summaries: tuple[ModeSummary, ...]
    frequency_attempt_index: int | None


def parse_neb_output_text(text: str) -> NebParsedOutput:
    """NEB facts of decoded output text; ``parse_neb_output`` memoizes this per file."""
    text = "".join(
        line
        for line in iter_output_lines(final_engine_text(text))
        if is_execution_output_line(line)
    )
    return NebParsedOutput(
        settings=_parse_neb_settings(text),
        iterations=_parse_neb_iterations(text),
        path_points=_parse_path_summary(text),
        possible_intermediates=tuple(
            item.strip() for item in _POSSIBLE_INTERMEDIATE_RE.findall(text) if item.strip()
        ),
        neb_converged=bool(_NEB_CONVERGED_RE.search(text)),
        ts_converged=any(is_ts_refinement_banner(line.upper()) for line in iter_output_lines(text)),
        ts_steps=_parse_ts_refinement_steps(text),
    )


def parse_neb_output(out_path: Path) -> NebParsedOutput:
    """Read-only NEB facts from the shared per-file evidence snapshot."""
    return parsed_output_facts(out_path, parse_neb_output_text)


def _neb_ts_steps(out_path: Path) -> tuple[tuple[int, float], ...]:
    return parse_neb_output(out_path).ts_steps


def _neb_frequencies(
    state: Mapping[str, Any], attempts: Sequence[Mapping[str, Any]]
) -> tuple[FrequencyAnalysis | None, int | None]:
    """An earlier attempt's Hessian cannot characterize a new final energy."""
    out_path = final_out_path(state)
    if out_path is not None:
        try:
            result, analysis = parsed_final_output(out_path)
        except OSError:
            return None, None
        if analysis is not None:
            return analysis, attempt_index_for_output(attempts, out_path)
        if result.energy_hartree is not None:
            return None, None
    # Keep the attempt history available when the last attempt produced no output.
    return latest_frequency_analysis(attempts)


def _final_refinement_energy(state: Mapping[str, Any]) -> float | None:
    """Use a clean final energy only when that output contains refinement steps."""
    final_path = final_out_path(state)
    if final_path is None:
        return None
    try:
        if not _neb_ts_steps(final_path):
            return None
        # Diagnostic cycle energies can include an unconverged SCF.
        return parsed_final_output(final_path)[0].energy_hartree
    except OSError:
        return None


def collect_neb_report_data(state: Mapping[str, Any], header: ReportHeader) -> NebReportData:
    attempts = attempt_dicts(state)
    # Keep only the detail strings here. Summary lookups use the versioned
    # evidence cache and can retry an output that was temporarily unreadable.
    details = [
        _neb_attempt_detail(parse_attempt_output(attempt, parse_neb_output)) for attempt in attempts
    ]
    rows = with_details(attempt_report_rows(attempts, "initial NEB-TS"), details)

    # Prefer the latest attempt whose output actually contains NEB data (or
    # optimization cycles); an execution that died before the driver started parses
    # to an empty shell and must not mask an earlier attempt's results.
    parsed = (
        latest_attempt_with_content(attempts, parse_neb_output, _neb_parse_has_content)
        or _EMPTY_NEB_OUTPUT
    )
    progress = latest_optimization_progress(attempts)
    ts_steps = latest_attempt_with_content(attempts, _neb_ts_steps, bool) or ()
    formula = method = basis_set = ""
    ts_point = path_marker_point(parsed.path_points, "TS")
    final_energy = ts_point.energy_hartree if ts_point is not None else None
    opt_converged = False
    if progress is not None:
        formula, method, basis_set = progress.formula, progress.method, progress.basis_set
        opt_converged = bool(progress.is_converged)
        if final_energy is None and ts_steps and (parsed.ts_converged or opt_converged):
            final_energy = _final_refinement_energy(state)

    analysis, frequency_attempt_index = _neb_frequencies(state, attempts)

    return NebReportData(
        header=header,
        formula=formula,
        method=method,
        basis_set=basis_set,
        attempts=rows,
        settings=parsed.settings,
        iterations=parsed.iterations,
        path_points=parsed.path_points,
        possible_intermediates=parsed.possible_intermediates,
        neb_converged=parsed.neb_converged,
        ts_converged=parsed.ts_converged or opt_converged,
        ts_steps=ts_steps,
        final_energy=final_energy,
        imaginary_count=analysis.imaginary_count() if analysis is not None else None,
        mode_summaries=mode_summaries(analysis, None) if analysis is not None else (),
        frequency_attempt_index=frequency_attempt_index,
    )


def _neb_parse_has_content(parsed: NebParsedOutput) -> bool:
    return bool(parsed.path_points or parsed.iterations or parsed.settings)


_EMPTY_NEB_OUTPUT = NebParsedOutput(
    settings=(),
    iterations=(),
    path_points=(),
    possible_intermediates=(),
    neb_converged=False,
    ts_converged=False,
)


def _neb_attempt_detail(parsed: NebParsedOutput | None) -> str:
    if parsed is None:
        return ""
    return attempt_detail_text(
        parsed.path_points,
        f"{parsed.iterations[-1].iteration} NEB iter" if parsed.iterations else "",
        f"{len(parsed.ts_steps)} TS cycles" if parsed.ts_steps else "",
    )


def _parse_ts_refinement_steps(text: str) -> tuple[tuple[int, float], ...]:
    start = 0
    for marker in _NEB_CONVERGED_RE.finditer(text):
        start = marker.end()
    text = text[start:]

    return tuple(
        (cycle_num, energy)
        for cycle_num, energy, _ in parse_optimization_cycles(text)
        if energy is not None
    )


def _parse_neb_settings(text: str) -> tuple[ReportSetting, ...]:
    settings: list[ReportSetting] = []
    in_settings = False
    for line in text.splitlines():
        if _NEB_SETTINGS_HEADER_RE.match(line):
            in_settings = True
            continue
        if not in_settings:
            continue
        # Match dotted rows before checking terminators: "Generation of
        # initial path ....  idpp" is itself a setting, while the section ends
        # at the non-dotted "Generation of  the initial path:" narration.
        setting = match_dotted_setting(line)
        if setting is not None:
            settings.append(setting)
            continue
        if line.strip().lower().startswith(("generation of", "starting iterations")):
            break
    return tuple(settings)


def _neb_phase_of_line(line: str) -> str | None:
    if _HEI_HEADER_RE.search(line):
        return "HEI"
    if _CI_HEADER_RE.search(line):
        return "CI"
    return None


def _parse_neb_iterations(text: str) -> tuple[NebIterationPoint, ...]:
    return tuple(
        NebIterationPoint(
            phase=phase,
            iteration=int(match.group(2)),
            image=int(match.group(3)),
            delta_e_hartree=float(match.group(4)),
            max_force=float(match.group(5)),
            rms_force=float(match.group(6)),
            ci_max_force=_optional_float(match.group(8)),
            ci_rms_force=_optional_float(match.group(9)),
        )
        for phase, match in iter_phase_table_rows(
            text, phase_of_line=_neb_phase_of_line, row_re=_NEB_ITERATION_RE
        )
    )


def _parse_path_summary(text: str) -> tuple[NebPathPoint, ...]:
    return parse_path_summary(
        text,
        header_re=_PATH_SUMMARY_HEADER_RE,
        row_re=_PATH_SUMMARY_ROW_RE,
        point_type=NebPathPoint,
    )


def _optional_float(value: str | None) -> float | None:
    return None if value is None else float(value)


def _path_peak(points: Sequence[NebPathPoint]) -> NebPathPoint | None:
    if not points:
        return None
    return max(points, key=lambda point: point.relative_kcal)


def _path_plot_x(points: Sequence[NebPathPoint], index: int) -> float:
    point = points[index]
    if point.image_index is not None:
        return float(point.image_index)

    previous_image = next(
        (
            candidate.image_index
            for candidate in reversed(points[:index])
            if candidate.image_index is not None
        ),
        None,
    )
    next_image = next(
        (
            candidate.image_index
            for candidate in points[index + 1 :]
            if candidate.image_index is not None
        ),
        None,
    )
    if previous_image is not None and next_image is not None:
        return (previous_image + next_image) / 2
    if previous_image is not None:
        return float(previous_image) + 0.5
    if next_image is not None:
        return float(next_image) - 0.5
    return float(point.order)


def _path_x_ticks(points: Sequence[NebPathPoint]) -> tuple[float, ...]:
    image_indices = sorted({point.image_index for point in points if point.image_index is not None})
    if not image_indices:
        return ()
    low, high = image_indices[0], image_indices[-1]
    step = max(1, (high - low + 9) // 10)
    ticks = list(range(low, high + 1, step))
    if ticks[-1] != high:
        ticks.append(high)
    return tuple(float(tick) for tick in ticks)


# NEB-specific chart highlights (climbing image + optimized TS) and metric
# cards; the IRC report has its own versions in irc.py.
def _neb_path_chart_svg(data: NebReportData) -> str:
    points = data.path_points
    return path_profile_chart_svg(
        points,
        x_of=lambda index: _path_plot_x(points, index),
        path_label="NEB path",
        highlights=(
            ("climbing image", "#d97706", path_marker_index(points, "CI")),
            ("optimized TS", "#158a72", path_marker_index(points, "TS")),
        ),
        x_label="path image index",
        y_label="dE / kcal mol⁻¹",
        x_ticks=_path_x_ticks(points),
    )


def _neb_history_chart_svg(data: NebReportData) -> str:
    if len(data.iterations) < 2:
        return ""
    series = []
    for phase, color, dash in (("HEI", "#2f6fb2", ""), ("CI", "#d97706", "6 4")):
        phase_points = tuple(
            (float(point.iteration), point.delta_e_hartree * KCAL_PER_HARTREE)
            for point in data.iterations
            if point.phase == phase
        )
        if phase_points:
            series.append(
                ChartSeries(
                    label=f"{phase} image",
                    color=color,
                    dash=dash,
                    points=phase_points,
                )
            )
    return line_chart_svg(
        tuple(series),
        x_label="NEB iteration",
        y_label="dE(image)-E(0) / kcal mol⁻¹",
        x_tick_fmt=".0f",
    )


def _neb_badges(data: NebReportData) -> tuple[tuple[str, str], ...]:
    badges = status_badges(data.header)
    if data.neb_converged:
        badges.append(("CI-NEB converged", "ok"))
    if data.ts_converged:
        badges.append(("TS optimized", "ok"))
    return tuple(badges)


def _neb_metric_cards(data: NebReportData, *, is_primary: bool, irc_present: bool) -> str:
    cards = []
    peak = _path_peak(data.path_points)
    ci = path_marker_point(data.path_points, "CI")
    ts = path_marker_point(data.path_points, "TS")
    if peak is not None:
        peak_label = f"image {peak.label}"
        if peak.marker:
            peak_label += f" ({peak.marker})"
        cards.append(
            metric_card(
                "NEB path barrier",
                f"{peak.relative_kcal:.2f} <small>kcal/mol</small>",
                peak_label,
            )
        )
    if ci is not None and ts is not None:
        cards.append(
            metric_card(
                "CI to TS shift",
                f"{ts.relative_kcal - ci.relative_kcal:+.2f} <small>kcal/mol</small>",
                "optimized TS relative to climbing image",
            )
        )
    if data.iterations:
        last = data.iterations[-1]
        cards.append(
            metric_card(
                "NEB iterations",
                str(last.iteration),
                f"{last.phase} image {last.image}",
            )
        )
    if data.final_energy is not None:
        cards.append(
            metric_card(
                "Final TS energy",
                f"{data.final_energy:.6f} <small>Eh</small>",
                f"{data.method}/{data.basis_set}" if data.method and data.basis_set else "",
            )
        )
    if not irc_present and data.imaginary_count is not None:
        cards.append(
            metric_card(
                "Imaginary frequencies",
                str(data.imaginary_count),
                f"from attempt {data.frequency_attempt_index}"
                if data.frequency_attempt_index is not None
                else "",
            )
        )
    if is_primary:
        cards.append(attempts_metric_card(data.attempts, data.header.total_duration_text))
    return "".join(cards)


def _path_profile_html(data: NebReportData) -> str:
    chart = _neb_path_chart_svg(data) or (
        '<p class="muted">No NEB path-summary points were parsed from the attempt outputs.</p>'
    )
    table = path_table_html(data.path_points, _NEB_PATH_TABLE_COLUMNS)
    notes = []
    if data.possible_intermediates:
        notes.append(
            "Possible intermediate minimum image(s): "
            f"<code>{html.escape(', '.join(data.possible_intermediates))}</code>"
        )
    if data.neb_converged:
        notes.append("CI-NEB converged before the final TS optimization.")
    note_html = "".join(f'<p class="muted">{note}</p>' for note in notes)
    return chart + table + note_html


_NEB_PATH_TABLE_COLUMNS: tuple[tuple[str, Callable[[PathPoint], str]], ...] = (
    ("Image", lambda point: html.escape(point.label)),
    ("dE kcal/mol", lambda point: f"{point.relative_kcal:.2f}"),
    ("E(Eh)", lambda point: f"{point.energy_hartree:.6f}"),
    ("max(|Fp|)", lambda point: f"{point.max_gradient:.5f}"),
    ("RMS(Fp)", lambda point: f"{point.rms_gradient:.5f}"),
)


def _neb_history_html(data: NebReportData) -> str:
    chart = _neb_history_chart_svg(data) or (
        '<p class="muted">No NEB-CI iteration table was parsed from the attempt outputs.</p>'
    )
    if not data.iterations:
        return chart
    last = data.iterations[-1]
    extra = ""
    if last.ci_max_force is not None and last.ci_rms_force is not None:
        extra = f"; CI force max {last.ci_max_force:.5f}, RMS {last.ci_rms_force:.5f}"
    return (
        chart
        + '<p class="muted">'
        + (
            f"Last parsed {html.escape(last.phase)} step: iteration {last.iteration}, "
            f"image {last.image}, dE {last.delta_e_hartree * KCAL_PER_HARTREE:.2f} "
            f"kcal/mol, max force {last.max_force:.5f}, RMS force {last.rms_force:.5f}"
            f"{extra}."
        )
        + "</p>"
    )


def neb_report_component(
    data: NebReportData, *, is_primary: bool, irc_present: bool
) -> ReportComponent:
    ts_chart = relative_energy_cycle_chart_svg(data.ts_steps, x_label="TS optimization cycle") or (
        '<p class="muted">No TS optimization cycles were parsed from the attempt outputs.</p>'
    )
    sections: list[tuple[str, str]] = [
        ("NEB-CI path profile", _path_profile_html(data)),
        ("NEB-CI optimization", _neb_history_html(data)),
        ("TS optimization convergence", ts_chart),
    ]
    settings_html = settings_table_html(data.settings)
    if settings_html:
        sections.append(("NEB setup", settings_html))
    if is_primary:
        sections.append(attempt_chain_section(data.attempts, "NEB/TS detail"))
    if not irc_present:
        sections.append(
            vibrational_summary_section(data.mode_summaries, data.frequency_attempt_index)
        )

    formula_text = f" &#183; {html.escape(data.formula)}" if data.formula else ""
    return ReportComponent(
        kind_label="NEB-TS",
        badges=_neb_badges(data),
        meta_html=job_meta_html(data.header, data.header.first_route_line, formula_text),
        metrics_html=_neb_metric_cards(data, is_primary=is_primary, irc_present=irc_present),
        sections=tuple(sections),
    )


__all__ = [
    "NebIterationPoint",
    "NebParsedOutput",
    "NebPathPoint",
    "NebReportData",
    "collect_neb_report_data",
    "neb_report_component",
    "parse_neb_output",
    "parse_neb_output_text",
]
