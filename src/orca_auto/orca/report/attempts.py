"""Attempt-chain rows and table rendering shared by all job reports."""

from __future__ import annotations

import html
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from ..evidence import parsed_final_output, parsed_frequency_analysis, parsed_optimization_progress
from ..frequencies import FrequencyAnalysis
from ..orca_opt_progress import OptProgress
from ..parser import OrcaResult
from ..statuses import AnalyzerStatus
from .render import metric_card

T = TypeVar("T")


@dataclass(frozen=True)
class AttemptReportRow:
    index: int
    label: str
    analyzer_status: str
    analyzer_reason: str
    duration_text: str
    detail: str
    terminal_actions: tuple[str, ...]


def analyzer_status_text(value: Any) -> str:
    """Canonical analyzer status text for both durable strings and live enums."""
    return value.value if isinstance(value, AnalyzerStatus) else str(value or "")


def attempt_dicts(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    attempts = state.get("attempts")
    if not isinstance(attempts, list):
        return []
    return [attempt for attempt in attempts if isinstance(attempt, dict)]


def attempt_actions(attempt: Mapping[str, Any]) -> tuple[str, ...]:
    actions = attempt.get("patch_actions")
    if not isinstance(actions, list):
        return ()
    return tuple(str(action) for action in actions)


def attempt_index(attempt: Mapping[str, Any], position: int) -> int:
    """The attempt's recorded 1-based ``index``; its list position + 1 when absent or zero."""
    return int(attempt.get("index", position + 1) or (position + 1))


def attempt_role(creating_actions: Sequence[str]) -> str:
    """Label for the attempt created by ``creating_actions``."""
    if any(action.startswith("resume_") for action in creating_actions):
        return "resume"
    return "attempt"


def attempt_report_rows(
    attempts: Sequence[Mapping[str, Any]], initial_label: str
) -> tuple[AttemptReportRow, ...]:
    """Rows for job types without a per-attempt detail column (Opt, SP)."""
    rows: list[AttemptReportRow] = []
    for position, attempt in enumerate(attempts):
        if position == 0:
            label = initial_label
        else:
            label = attempt_role(attempt_actions(attempts[position - 1]))
        rows.append(
            AttemptReportRow(
                index=attempt_index(attempt, position),
                label=label,
                analyzer_status=analyzer_status_text(attempt.get("analyzer_status")),
                analyzer_reason=str(attempt.get("analyzer_reason") or ""),
                duration_text=duration_text(attempt.get("started_at"), attempt.get("ended_at")),
                detail="",
                terminal_actions=attempt_actions(attempt) if position == len(attempts) - 1 else (),
            )
        )
    return tuple(rows)


def with_details(
    rows: Sequence[AttemptReportRow], details: Sequence[str]
) -> tuple[AttemptReportRow, ...]:
    """``rows`` with their per-attempt detail column filled from ``details``."""
    return tuple(replace(row, detail=detail) for row, detail in zip(rows, details, strict=True))


def attempt_out_path(attempt: Mapping[str, Any]) -> Path | None:
    """The attempt's recorded output path when it still exists on disk."""
    out_raw = str(attempt.get("out_path") or "").strip()
    if not out_raw:
        return None
    out_path = Path(out_raw)
    return out_path if out_path.exists() else None


def parse_optional_output(out_path: Path | None, parse: Callable[[Path], T]) -> T | None:
    """Return no evidence for a missing or unreadable file. Propagate parser errors."""
    if out_path is None:
        return None
    try:
        return parse(out_path)
    except OSError:
        return None


def parse_attempt_output(attempt: Mapping[str, Any], parse: Callable[[Path], T]) -> T | None:
    """``parse`` of the attempt's output; ``None`` when it is absent or unreadable."""
    return parse_optional_output(attempt_out_path(attempt), parse)


def optional_final_output(
    out_path: Path | None,
) -> tuple[OrcaResult | None, FrequencyAnalysis | None]:
    """Read final facts for reports that can still render without them.

    Each report decides separately whether to show frequencies from an earlier attempt.
    """
    return parse_optional_output(out_path, parsed_final_output) or (None, None)


def latest_attempt_with_content(
    attempts: Sequence[Mapping[str, Any]],
    parse: Callable[[Path], T],
    has_content: Callable[[T], bool],
) -> T | None:
    """Latest attempt output whose parse ``has_content``; else the latest readable parse.

    An execution that died before its driver started (or a trailing Freq-only
    attempt) parses to an empty shell; skipping such shells keeps the report
    consistent with the per-attempt detail column instead of masking an earlier
    attempt's data. ``None`` only when no attempt output can be read.
    """
    fallback: T | None = None
    for attempt in reversed(attempts):
        parsed = parse_attempt_output(attempt, parse)
        if parsed is None:
            continue
        if has_content(parsed):
            return parsed
        if fallback is None:
            fallback = parsed
    return fallback


def latest_frequency_analysis(
    attempts: Sequence[Mapping[str, Any]],
) -> tuple[FrequencyAnalysis | None, int | None]:
    """Latest attempt output with a final-geometry frequency section, and that attempt's index.

    ``(None, None)`` when no readable attempt output has one.
    """
    for position in range(len(attempts) - 1, -1, -1):
        analysis = parse_attempt_output(attempts[position], parsed_frequency_analysis)
        if analysis is not None:
            return analysis, attempt_index(attempts[position], position)
    return None, None


def attempt_index_for_output(attempts: Sequence[Mapping[str, Any]], out_path: Path) -> int | None:
    """The index of the latest attempt whose output is ``out_path``, else ``None``."""
    # Attempt rows store the path as written; the final result path can be
    # the resolved form of the same file. Compare resolved forms.
    target = _resolved_or_self(out_path)
    for position in range(len(attempts) - 1, -1, -1):
        attempt_out = attempt_out_path(attempts[position])
        if attempt_out is not None and _resolved_or_self(attempt_out) == target:
            return attempt_index(attempts[position], position)
    return None


def _resolved_or_self(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


@dataclass(frozen=True)
class FrequencyEvidence:
    """The frequency section a report shows, and where it came from.

    ``attempt_index`` is the attempt whose output holds the section (``None``
    when no attempt row names that output); ``from_final_output`` is whether
    that output is the job's final output, the one the SI block and
    ``machine.json`` describe.
    """

    analysis: FrequencyAnalysis
    attempt_index: int | None
    from_final_output: bool

    def source_note(self) -> str:
        """The note a card adds when the section is not from the final output, else ``""``."""
        if self.from_final_output or self.attempt_index is None:
            return ""
        return earlier_attempt_frequency_note(self.attempt_index)


def earlier_attempt_frequency_note(attempt_index: int) -> str:
    """The shared wording for frequencies shown from an attempt that is not the final output."""
    return f"from attempt {attempt_index}, not the final output"


def final_result_and_frequencies(
    attempts: Sequence[Mapping[str, Any]], final_output: Path | None
) -> tuple[OrcaResult | None, FrequencyEvidence | None]:
    """Prefer the final output for Opt and SP so their cards agree with the SI block.

    Only the frequency section can fall back to an earlier attempt. Keep its
    source so the report can label it separately from the final result.
    """
    result, analysis = optional_final_output(final_output)
    if analysis is not None and final_output is not None:
        index = attempt_index_for_output(attempts, final_output)
        return result, FrequencyEvidence(analysis, index, True)
    analysis, index = latest_frequency_analysis(attempts)
    if analysis is None:
        return result, None
    return result, FrequencyEvidence(analysis, index, False)


def latest_frequency_evidence(
    attempts: Sequence[Mapping[str, Any]], final_output: Path | None
) -> FrequencyEvidence | None:
    """The latest attempt's frequency section, marked final when it is the final output (IRC)."""
    analysis, index = latest_frequency_analysis(attempts)
    if analysis is None:
        return None
    final_index = (
        attempt_index_for_output(attempts, final_output) if final_output is not None else None
    )
    return FrequencyEvidence(analysis, index, index is not None and index == final_index)


def has_opt_steps(progress: OptProgress) -> bool:
    return bool(progress.steps)


def latest_optimization_progress(attempts: Sequence[Mapping[str, Any]]) -> OptProgress | None:
    """Latest attempt's optimization trace that has cycles (see :func:`latest_attempt_with_content`).

    Shared by the Opt, IRC and NEB-TS reports: an execution that died before
    its first cycle parses to an empty trace and must not mask an earlier
    attempt's convergence data.
    """
    return latest_attempt_with_content(attempts, parsed_optimization_progress, has_opt_steps)


def parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def duration_text(start: Any, end: Any) -> str:
    started = parse_iso(start)
    ended = parse_iso(end)
    if started is None or ended is None:
        return ""
    seconds = (ended - started).total_seconds()
    if seconds < 0:
        return ""
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def attempts_table_html(rows: Sequence[AttemptReportRow], detail_header: str) -> str:
    body = []
    for row in rows:
        if row.analyzer_status == AnalyzerStatus.COMPLETED.value:
            status_class = "ok"
        elif row.analyzer_status == "ts_not_found":
            status_class = "warn"
        else:
            status_class = "bad"
        duration = html.escape(row.duration_text) if row.duration_text else "&#8211;"
        detail = html.escape(row.detail) if row.detail else "&#8211;"
        body.append(
            "<tr>"
            f"<td>{row.index}</td>"
            f"<td>{html.escape(row.label)}</td>"
            f"<td>{detail}</td>"
            f'<td class="{status_class}">{html.escape(row.analyzer_status)}'
            f'<div class="sub">{html.escape(row.analyzer_reason)}</div></td>'
            f"<td>{duration}</td>"
            "</tr>"
        )
    return (
        f"<table><thead><tr><th>#</th><th>Recipe</th><th>{html.escape(detail_header)}</th>"
        "<th>Analyzer</th><th>Wall time</th></tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table>"
    )


def terminal_actions_html(rows: Sequence[AttemptReportRow]) -> str:
    terminal = rows[-1].terminal_actions if rows else ()
    if not terminal:
        return ""
    return (
        f'<p class="muted">Final rewrite actions: <code>{html.escape(", ".join(terminal))}'
        "</code></p>"
    )


def attempt_chain_section(
    rows: Sequence[AttemptReportRow], detail_header: str = "Detail"
) -> tuple[str, str]:
    return "Attempt chain", attempts_table_html(rows, detail_header) + terminal_actions_html(rows)


def attempts_metric_card(rows: Sequence[AttemptReportRow], total_duration_text: str) -> str:
    """The "Attempts" metric card every job report ends its card row with."""
    return metric_card(
        "Attempts",
        str(len(rows)),
        total_duration_text and f"total wall time {total_duration_text}",
    )
