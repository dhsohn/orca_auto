from pathlib import Path

import pytest

from tests.machine_contract_helpers import build_test_observation
from tests.orca_output_helpers import FINAL_ENERGY_LINE, NORMAL_TERMINATION_LINE, OPT_CONVERGED_LINE

_REFINED = "*** THE TS OPTIMIZATION HAS CONVERGED ***"
_HEADER = "VIBRATIONAL FREQUENCIES"
_ZERO = f"{_HEADER}\n  6: 180.0 cm**-1\n  7: 240.0 cm**-1"
_ONE = f"{_HEADER}\n  6: -180.0 cm**-1\n  7: 240.0 cm**-1"
_TWO = f"{_HEADER}\n  6: -180.0 cm**-1\n  7: -240.0 cm**-1"
_LATER_ENERGY = "FINAL SINGLE POINT ENERGY -100.3"
_IRC = "IRC PATH SUMMARY"
_IRC_ECHO = "| 4> # IRC PATH SUMMARY"

# Each verdict gives the science reason, handoff status and stationary point.
_MINIMUM = ("normal_termination", "ready", "minimum")
_OPT_WITH_IMAGINARY = ("normal_termination", "ready", "unverified")
_SADDLE = ("ts_criteria_met", "ready", "first_order_saddle")
_WRONG_TS_MODE_COUNT = ("ts_criteria_failed", "blocked", "unverified")
_MISSING_FREQUENCY = ("frequency_evidence_missing", "blocked", "unverified")
_CANDIDATE = ("neb_ts_candidate_converged", "ready", "unverified")
_MISSING_IRC = ("irc_evidence_missing", "blocked", "unverified")


@pytest.mark.parametrize(
    ("route", "evidence", "imaginary", "verdict"),
    [
        ("Opt Freq", (OPT_CONVERGED_LINE, _TWO, _ZERO), 0, _MINIMUM),
        ("Opt Freq", (OPT_CONVERGED_LINE, _ONE), 1, _OPT_WITH_IMAGINARY),
        ("Opt Freq", (OPT_CONVERGED_LINE, _ONE, _TWO), 2, _OPT_WITH_IMAGINARY),
        ("Opt Freq", (_ZERO, _LATER_ENERGY, OPT_CONVERGED_LINE), None, _MISSING_FREQUENCY),
        ("OptTS", (OPT_CONVERGED_LINE, _ONE, _ZERO), 0, _WRONG_TS_MODE_COUNT),
        ("OptTS", (OPT_CONVERGED_LINE, _TWO, _ONE), 1, _SADDLE),
        ("OptTS", (OPT_CONVERGED_LINE, _ONE, _TWO), 2, _WRONG_TS_MODE_COUNT),
        ("OptTS", (OPT_CONVERGED_LINE, _ONE, _HEADER), None, _MISSING_FREQUENCY),
        ("NEB-TS", (_ONE, _REFINED), None, _CANDIDATE),
        ("NEB-TS Freq", (_ONE, _REFINED), None, _MISSING_FREQUENCY),
        ("NEB-TS", (_REFINED, _ONE, _HEADER), None, _MISSING_FREQUENCY),
        ("NEB-TS", (_REFINED, _ZERO), 0, _WRONG_TS_MODE_COUNT),
        ("NEB-TS", (_REFINED, _ONE), 1, _SADDLE),
        ("NEB-TS", (_REFINED, _TWO), 2, _WRONG_TS_MODE_COUNT),
        ("NEB-TS Freq", (_ONE, _REFINED, _ZERO), 0, _WRONG_TS_MODE_COUNT),
        ("NEB-TS Freq", (_TWO, _REFINED, _ONE), 1, _SADDLE),
        ("NEB-TS Freq", (_ONE, _REFINED, _TWO), 2, _WRONG_TS_MODE_COUNT),
        ("NEB-TS IRC", (_REFINED, _IRC), None, _MISSING_FREQUENCY),
        ("NEB-TS IRC", (_REFINED, _ONE, _IRC_ECHO), 1, _MISSING_IRC),
        ("NEB-TS IRC", (_REFINED, _ONE, _IRC), 1, _SADDLE),
    ],
)
def test_calculation_verdict(
    tmp_path: Path,
    route: str,
    evidence: tuple[str, ...],
    imaginary: int | None,
    verdict: tuple[str, str, str],
) -> None:
    output = "\n".join((FINAL_ENERGY_LINE, *evidence, NORMAL_TERMINATION_LINE, ""))
    observation = build_test_observation(tmp_path, f"! HF {route}\n".encode(), output.encode())
    science = observation["payload"]["data"]["results"]["science"]
    assert (
        science["reason"],
        observation["handoff"]["status"],
        science["stationary_point"],
    ) == verdict
    assert science["imaginary_frequency_count"] == imaginary
