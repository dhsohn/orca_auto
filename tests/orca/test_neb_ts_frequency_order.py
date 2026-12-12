import json
from pathlib import Path

import pytest

from orca_auto.orca.attempt.reporting import decide_attempt_outcome
from orca_auto.orca.completion_rules import detect_completion_mode
from orca_auto.orca.out_analyzer import OutAnalysis, analyze_output
from orca_auto.orca.report.publication import write_report_json
from orca_auto.orca.statuses import AnalyzerStatus
from tests.engine_artifact_helpers import orca_artifact_payload, report_generation_target
from tests.machine_contract_helpers import validate_common_machine
from tests.orca_output_helpers import NORMAL_TERMINATION_LINE

_ENERGY = "FINAL SINGLE POINT ENERGY -1.0\n"
_OPT_DONE = "*** OPTIMIZATION RUN DONE ***\n"
_TS_CONVERGED = "*** THE TS OPTIMIZATION HAS CONVERGED ***\n"
_FREQUENCIES = "VIBRATIONAL FREQUENCIES\n  1: -100.0 cm**-1\n"


def _analyze(inp: Path, route: str, evidence: str) -> OutAnalysis:
    inp.write_text(f"! HF {route}\n", encoding="utf-8")
    out = inp.with_suffix(".out")
    out.write_text(_ENERGY + evidence + NORMAL_TERMINATION_LINE + "\n", encoding="utf-8")
    return analyze_output(out, detect_completion_mode(inp))


@pytest.mark.parametrize(
    "route", ["NEB-TS Freq", "NEB-TS\n%freq NumFreq true end"], ids=["route-freq", "block-numfreq"]
)
@pytest.mark.parametrize(
    ("evidence", "verified", "refinement_line"),
    [
        pytest.param(_OPT_DONE + _FREQUENCIES + _TS_CONVERGED, False, 5, id="before-refinement"),
        pytest.param(_TS_CONVERGED + _FREQUENCIES, True, 2, id="after-refinement"),
    ],
)
def test_requested_neb_ts_frequency_order_in_machine_json(
    tmp_path: Path, route: str, evidence: str, verified: bool, refinement_line: int
) -> None:
    target = report_generation_target(tmp_path)
    inp = target[0] / "job.inp"
    analysis = _analyze(inp, route, evidence)
    reason = "ts_criteria_met" if verified else "frequency_evidence_missing"
    assert analysis.status is (AnalyzerStatus.COMPLETED if verified else AnalyzerStatus.INCOMPLETE)
    assert analysis.reason == reason
    assert analysis.markers["final_frequency_section"] is verified
    assert analysis.markers["imaginary_frequency_count"] == (1 if verified else 0)

    decision = decide_attempt_outcome(
        analyzer_status=analysis.status, analyzer_reason=analysis.reason
    )
    payload = orca_artifact_payload(
        job_id="neb-ts",
        run_id="neb-ts",
        reaction_dir=str(tmp_path),
        selected_inp=str(inp),
        status=decision.run_status.value,
        final_result={
            "analyzer_status": analysis.status.value,
            "reason": decision.reason,
            "last_out_path": str(inp.with_suffix(".out")),
        },
    )
    report = target[0] / "machine.json"
    assert write_report_json(tmp_path, payload, generation_target=target) == report
    validate_common_machine(report)
    observation = json.loads(report.read_text(encoding="utf-8"))
    science = observation["payload"]["data"]["results"]["science"]
    assert science["reason"] == reason
    assert science["status"] == ("verified" if verified else "unknown")
    assert science["evidence_lines"]["optimization"] == refinement_line
    assert science["frequencies_available"] is verified
    assert science["imaginary_frequency_count"] == (1 if verified else None)
    assert science["stationary_point"] == ("first_order_saddle" if verified else "unverified")
    assert observation["lifecycle"]["outcome"] == ("succeeded" if verified else "failed")
    assert observation["handoff"]["status"] == ("ready" if verified else "blocked")


@pytest.mark.parametrize(
    ("route", "evidence", "reason"),
    [
        ("NEB-TS Freq", _TS_CONVERGED + _FREQUENCIES + _TS_CONVERGED, "frequency_evidence_missing"),
        ("NEB-TS Freq", _TS_CONVERGED + _FREQUENCIES + _OPT_DONE, "frequency_evidence_missing"),
        ("NEB-TS Freq", _TS_CONVERGED + _ENERGY + _FREQUENCIES, "optimization_evidence_missing"),
        ("NEB-TS Freq", "| 4> " + _TS_CONVERGED + _FREQUENCIES, "optimization_evidence_missing"),
        ("NEB-TS", _TS_CONVERGED + "VIBRATIONAL FREQUENCIES\n", "frequency_evidence_missing"),
        ("NEB-TS OptTS", _OPT_DONE + _FREQUENCIES, "ts_criteria_met"),
        ("NEB-TS OptTS", _TS_CONVERGED + _FREQUENCIES, "optimization_evidence_missing"),
        ("NEB-TS Opt", _OPT_DONE + _FREQUENCIES + _TS_CONVERGED, "frequency_evidence_missing"),
        ("NEB-TS IRC", _TS_CONVERGED + _FREQUENCIES, "irc_evidence_missing"),
        ("OptTS Freq", _TS_CONVERGED + _FREQUENCIES, "optimization_evidence_missing"),
    ],
)
def test_neb_ts_refinement_evidence_controls(
    tmp_path: Path, route: str, evidence: str, reason: str
) -> None:
    assert _analyze(tmp_path / "job.inp", route, evidence).reason == reason
