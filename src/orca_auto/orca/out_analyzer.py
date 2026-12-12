from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from .completion_rules import CompletionMode
from .frequencies import scan_frequency_sections
from .output_status import (
    is_execution_output_line,
    optimization_convergence_line,
    scf_convergence_line,
    termination_line,
)
from .parser.io import open_orca_text
from .parser.patterns import FINAL_SINGLE_POINT_ENERGY_RE, final_single_point_energy_value
from .statuses import AnalyzerStatus

logger = logging.getLogger(__name__)

BooleanMarkerName = Literal[
    "terminated_normally",
    "total_run_time_seen",
    "irc_marker_found",
    "opt_converged",
    "scf_error",
    "scfgrad_abort",
    "multiplicity_impossible",
    "disk_io_error",
    "generic_error_termination",
    "ts_failure_marker",
    "memory_error",
    "geometry_zero_distance",
    "geom_not_converged",
]


class OutMarkers(TypedDict):
    out_path: str
    neb_refinement_line: NotRequired[int]
    neb_frequency_line: NotRequired[int]
    terminated_normally: bool
    imaginary_frequency_count: int
    irc_marker_found: bool
    opt_converged: bool
    scf_error: bool
    scfgrad_abort: bool
    multiplicity_impossible: bool
    disk_io_error: bool
    generic_error_termination: bool
    ts_failure_marker: bool
    memory_error: bool
    geometry_zero_distance: bool
    geom_not_converged: bool
    last_opt_converged: bool | None
    total_run_time_seen: bool
    # Whether the count comes from the final frequency section. This is
    # observed evidence, not by itself a successful calculation or a minimum.
    final_frequency_section: bool
    energy_hartree: float | None
    scf_converged: bool | None
    energy_line: int | None
    optimization_line: int | None
    scf_line: int | None


# Evidence that ORCA's IRC driver ran. The analyzer looks for the upper-case
# IRC_PATH_FOUND_NEEDLES in each line that passes is_execution_output_line, so
# input echoes and comments never count. The IRC report's badge applies the same
# needles to the same execution lines of the final output; it means driver or
# path-summary presence, not path convergence. IRC_PATH_SUMMARY_RE is only the
# report's path-summary table header grammar.
IRC_DRIVER_NEEDLE = "IRC-DRV"
IRC_PATH_FOUND_NEEDLES = ("IRC PATH SUMMARY", IRC_DRIVER_NEEDLE)
IRC_PATH_SUMMARY_RE = re.compile(r"\bIRC\s+PATH\s+SUMMARY\b", re.IGNORECASE)

_MARKER_RULES: tuple[tuple[BooleanMarkerName, tuple[str, ...]], ...] = (
    ("total_run_time_seen", ("TOTAL RUN TIME",)),
    ("irc_marker_found", IRC_PATH_FOUND_NEEDLES),
    ("scfgrad_abort", ("ORCA FINISHED BY ERROR TERMINATION IN SCF GRADIENT",)),
    ("disk_io_error", ("COULD NOT WRITE TO DISK", "NO SPACE LEFT ON DEVICE")),
    ("ts_failure_marker", ("NO ACCEPTABLE TS", "FAILED TO FIND TS")),
    (
        "geometry_zero_distance",
        ("ZERO DISTANCE ENCOUNTERED", "ZERO DISTANCE BETWEEN ATOMS"),
    ),
)


_MEMORY_ERROR_NEEDLES = ("OUT OF MEMORY", "INSUFFICIENT MEMORY", "CANNOT ALLOCATE MEMORY")
# ORCA 6 memory advisories after which the run continues: "WARNING [...]: Out of
# memory according to MaxCore limit!" and the LOW MEMORY block's closing line
# "INSUFFICIENT MEMORY MAY LEAD TO SLOW PERFORMANCE OR CRASHES.".
_MEMORY_ADVISORY_NEEDLES = ("WARNING", "MAY LEAD TO")


@dataclass
class OutAnalysis:
    status: AnalyzerStatus
    reason: str
    markers: OutMarkers


def _default_markers(out_path: Path) -> OutMarkers:
    return {
        "out_path": str(out_path),
        "terminated_normally": False,
        "imaginary_frequency_count": 0,
        "irc_marker_found": False,
        "opt_converged": False,
        "scf_error": False,
        "scfgrad_abort": False,
        "multiplicity_impossible": False,
        "disk_io_error": False,
        "generic_error_termination": False,
        "ts_failure_marker": False,
        "memory_error": False,
        "geometry_zero_distance": False,
        "geom_not_converged": False,
        "last_opt_converged": None,
        "total_run_time_seen": False,
        "final_frequency_section": False,
        "energy_hartree": None,
        "scf_converged": None,
        "energy_line": None,
        "optimization_line": None,
        "scf_line": None,
    }


def _scan_line_for_markers(
    line: str, markers: OutMarkers, line_number: int, *, neb_refinement_is_final: bool | None
) -> None:
    if not is_execution_output_line(line):
        return
    upper = line.upper()
    scf = scf_convergence_line(line)
    if scf is not None:
        markers["scf_converged"] = scf
        markers["scf_error"] = not scf
        markers["scf_line"] = line_number
    if upper.lstrip().startswith("FINAL SINGLE POINT ENERGY"):
        # A NEB refinement proves convergence only for its preceding geometry.
        refinement = markers.pop("neb_refinement_line", None)
        if refinement is not None and refinement == markers["optimization_line"]:
            markers["last_opt_converged"] = None
            markers["optimization_line"] = None
        markers["energy_hartree"] = None
        markers["energy_line"] = line_number
        match = FINAL_SINGLE_POINT_ENERGY_RE.fullmatch(line.rstrip("\r\n"))
        if match is not None and match.group(2) is None:
            try:
                markers["energy_hartree"] = final_single_point_energy_value(match.group(1))
            except ValueError:
                pass
        elif match is not None:
            markers["scf_converged"] = False
            markers["scf_error"] = True
            markers["scf_line"] = line_number
    normal, error = termination_line(line)
    markers["terminated_normally"] |= normal
    markers["generic_error_termination"] |= error
    if "MULTIPLICITY" in upper and "IMPOSSIBLE" in upper:
        markers["multiplicity_impossible"] = True
    if any(needle in upper for needle in _MEMORY_ERROR_NEEDLES) and not any(
        needle in upper for needle in _MEMORY_ADVISORY_NEEDLES
    ):
        markers["memory_error"] = True
    verdict = optimization_convergence_line(line)
    if neb_refinement_is_final is not None:
        if upper.strip() == "VIBRATIONAL FREQUENCIES":
            markers["neb_frequency_line"] = line_number
        elif upper.strip(" *\t\r\n") == "THE TS OPTIMIZATION HAS CONVERGED":
            markers["neb_refinement_line"] = line_number
            if neb_refinement_is_final:
                verdict = True
    if verdict is not None:
        markers["last_opt_converged"] = verdict
        markers["optimization_line"] = line_number
        if verdict:
            markers["opt_converged"] = True
        else:
            markers["geom_not_converged"] = True
    for marker_name, needles in _MARKER_RULES:
        if any(needle in upper for needle in needles):
            markers[marker_name] = True


def _marked_lines(lines: Iterable[str], markers: OutMarkers, mode: CompletionMode) -> Iterator[str]:
    """``lines`` passed through unchanged, each scanned for the diagnostic markers."""
    neb_refinement_is_final = True if mode.neb_candidate else mode.neb_refinement_is_final
    for line_number, line in enumerate(lines, start=1):
        _scan_line_for_markers(
            line, markers, line_number, neb_refinement_is_final=neb_refinement_is_final
        )
        yield line


def _interpret_markers(
    markers: OutMarkers, mode: CompletionMode, *, frequency_seen: bool
) -> OutAnalysis:
    error_analysis = _marker_error_analysis(markers)
    if error_analysis is not None:
        return error_analysis

    if (
        mode.kind == "ts"
        and markers["ts_failure_marker"]
        and (
            mode.neb_candidate
            or not markers["terminated_normally"]
            or markers["generic_error_termination"]
        )
    ):
        return OutAnalysis(
            status=AnalyzerStatus.TS_NOT_FOUND, reason="ts_failure_marker", markers=markers
        )

    if markers["generic_error_termination"]:
        return OutAnalysis(
            status=AnalyzerStatus.UNKNOWN_FAILURE, reason="error_termination", markers=markers
        )

    if markers["terminated_normally"]:
        missing = ""
        if markers["energy_hartree"] is None:
            missing = "energy_evidence_missing"
        elif mode.kind in {"opt", "ts"} and markers["last_opt_converged"] is not True:
            missing = "optimization_evidence_missing"
        elif (
            mode.require_frequency
            or (mode.kind == "ts" and (not mode.neb_candidate or frequency_seen))
        ) and not markers["final_frequency_section"]:
            missing = "frequency_evidence_missing"
        elif mode.require_irc and not markers["irc_marker_found"]:
            missing = "irc_evidence_missing"
        if missing:
            return OutAnalysis(status=AnalyzerStatus.INCOMPLETE, reason=missing, markers=markers)
        if mode.neb_candidate and not frequency_seen:
            refinement = markers.get("neb_refinement_line")
            if refinement is None or refinement != markers["optimization_line"]:
                return OutAnalysis(
                    status=AnalyzerStatus.INCOMPLETE,
                    reason="optimization_evidence_missing",
                    markers=markers,
                )
            return OutAnalysis(
                status=AnalyzerStatus.COMPLETED,
                reason="neb_ts_candidate_converged",
                markers=markers,
            )
        if mode.kind == "ts":
            if markers["imaginary_frequency_count"] != 1:
                return OutAnalysis(
                    status=AnalyzerStatus.TS_NOT_FOUND, reason="ts_criteria_failed", markers=markers
                )
            if mode.neb_candidate and not markers.get("neb_refinement_line"):
                return OutAnalysis(
                    status=AnalyzerStatus.INCOMPLETE,
                    reason="optimization_evidence_missing",
                    markers=markers,
                )
            return OutAnalysis(
                status=AnalyzerStatus.COMPLETED, reason="ts_criteria_met", markers=markers
            )
        return OutAnalysis(
            status=AnalyzerStatus.COMPLETED, reason="normal_termination", markers=markers
        )

    return OutAnalysis(status=AnalyzerStatus.INCOMPLETE, reason="run_incomplete", markers=markers)


def _marker_error_analysis(markers: OutMarkers) -> OutAnalysis | None:
    checks: tuple[tuple[BooleanMarkerName, AnalyzerStatus, str], ...] = (
        (
            "multiplicity_impossible",
            AnalyzerStatus.ERROR_MULTIPLICITY_IMPOSSIBLE,
            "multiplicity_parity_mismatch",
        ),
        ("disk_io_error", AnalyzerStatus.ERROR_DISK_IO, "disk_write_failed"),
        ("memory_error", AnalyzerStatus.ERROR_MEMORY, "out_of_memory"),
        (
            "geometry_zero_distance",
            AnalyzerStatus.ERROR_GEOMETRY,
            "geometry_zero_distance",
        ),
        ("scfgrad_abort", AnalyzerStatus.ERROR_SCFGRAD_ABORT, "scf_gradient_abort"),
        ("scf_error", AnalyzerStatus.ERROR_SCF, "scf_not_converged"),
    )
    for marker_name, status, reason in checks:
        if markers[marker_name]:
            return OutAnalysis(status=status, reason=reason, markers=markers)
    if markers["last_opt_converged"] is False:
        return OutAnalysis(
            status=AnalyzerStatus.GEOM_NOT_CONVERGED,
            reason="geometry_not_converged",
            markers=markers,
        )
    return None


def analyze_output(
    out_path: Path, mode: CompletionMode, *, byte_observer: Callable[[bytes], None] | None = None
) -> OutAnalysis:
    markers = _default_markers(out_path)
    logger.debug("Analyzing output: %s (mode=%s)", out_path, mode.kind)
    if not out_path.exists():
        return OutAnalysis(
            status=AnalyzerStatus.INCOMPLETE, reason="output_missing", markers=markers
        )

    try:
        with open_orca_text(out_path, byte_observer=byte_observer) as handle:
            # The verdict needs the final section's frequencies only; the
            # mode matrix and geometry are report detail.
            sections = scan_frequency_sections(
                _marked_lines(handle, markers, mode), include_modes_and_geometry=False
            )
    except OSError:
        return OutAnalysis(
            status=AnalyzerStatus.INCOMPLETE, reason="output_read_error", markers=markers
        )
    frequency_seen = sections.seen
    if (refinement := markers.get("neb_refinement_line")) is not None:
        # An intermediate Hessian cannot characterize the final refined geometry.
        final_optimization = max(refinement, markers["optimization_line"] or 0)
        frequency_seen = markers.get("neb_frequency_line", 0) > final_optimization
    if frequency_seen and sections.analysis is not None:
        markers["imaginary_frequency_count"] = sections.analysis.imaginary_count()
        markers["final_frequency_section"] = True
    return _interpret_markers(markers, mode, frequency_seen=frequency_seen)


def apply_exit_code(analysis: OutAnalysis, return_code: int) -> OutAnalysis:
    """Reconcile the verdict with the ORCA process exit code.

    A specific analyzer failure stands, but success is never published over a
    failed process: a completed-looking output of a nonzero exit becomes
    ``nonzero_exit_code``, observed evidence remains available for diagnosis.
    """
    if analysis.status != AnalyzerStatus.COMPLETED or return_code == 0:
        return analysis
    markers = analysis.markers.copy()
    return OutAnalysis(
        status=AnalyzerStatus.UNKNOWN_FAILURE,
        reason="nonzero_exit_code",
        markers=markers,
    )
