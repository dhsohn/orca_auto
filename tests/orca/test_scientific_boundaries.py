"""Regression tests for evidence that must stay with one invocation, table or mode."""

from pathlib import Path

import pytest

from orca_auto.orca.completion_rules import CompletionMode, completion_mode
from orca_auto.orca.frequencies import mode_summaries, parse_frequency_analysis_text
from orca_auto.orca.input_syntax import ensure_route_keywords
from orca_auto.orca.out_analyzer import analyze_output
from orca_auto.orca.parser import parse_orca_output_text
from orca_auto.orca.queue_detail import queue_detail_kind
from orca_auto.orca.relaxed_scan import parse_scan_actual_surface
from orca_auto.orca.report.neb import parse_neb_output_text
from orca_auto.orca.route_rules import route_facts
from tests.machine_contract_helpers import build_test_observation

_ENERGY = "FINAL SINGLE POINT ENERGY -100.00\n"
_OPT = "THE OPTIMIZATION HAS CONVERGED\n"
_END = "****ORCA TERMINATED NORMALLY****\n"
_HEADER = "* O   R   C   A *\n"
_FREQ = "VIBRATIONAL FREQUENCIES\n"
_INPUT = b"! HF OptTS Freq\n* xyz 0 1\nC 0 0 0\nO 1 0 0\n*\n"
_GEOMETRY = "CARTESIAN COORDINATES (ANGSTROEM)\n-----\nC 0.0 0.0 0.0\nO 1.0 0.0 0.0\n\n"
_MATRIX = "NORMAL MODES\n 0 6\n0 1.0 0.0\n1 0.0 0.0\n2 0.0 0.0\n3 0.0 1.0\n4 0.0 0.0\n5 0.0 0.0\n"


@pytest.mark.parametrize(
    "prefix,rows,reason",
    [
        (_OPT + _ENERGY + _END + _HEADER, "6: -100 cm**-1", "optimization_evidence_missing"),
        (_OPT, "6: -100 cm**-10", "frequency_evidence_missing"),
        (_OPT, "6: -100 cm**-1.5", "frequency_evidence_missing"),
        (_OPT, "6: -100 cm**-1\n200 cm**-1\n8: 300 cm**-1", "frequency_evidence_missing"),
        (_OPT, "6: -100 cm**-1 200 cm**-1", "frequency_evidence_missing"),
    ],
)
def test_no_saddle_from_unrelated_or_malformed_evidence(
    tmp_path: Path, prefix: str, rows: str, reason: str
) -> None:
    text = prefix + _ENERGY + _FREQ + rows + "\n" + _END
    observation = build_test_observation(tmp_path, _INPUT, text.encode())
    science = observation["payload"]["data"]["results"]["science"]
    assert science["reason"] == reason
    assert science["stationary_point"] == "unverified"
    assert observation["handoff"]["status"] == "blocked"


@pytest.mark.parametrize("sep", ["\n", "\r", "\r\n"])
def test_last_engine_owns_termination_and_metadata(tmp_path: Path, sep: str) -> None:
    out = tmp_path / "job.out"
    text = (
        "! B3LYP def2-SVP\n* xyz 0 1\n"
        + _ENERGY
        + _FREQ
        + "6: -100 cm**-1\n"
        + _END
        + _HEADER
        + "! PBE def2-TZVP\n* xyz 1 2\n"
        + _ENERGY.replace("100", "101")
    ).replace("\n", sep)
    out.write_text(text)
    analysis = analyze_output(out, CompletionMode("sp", False))
    assert analysis.reason == "run_incomplete"
    assert analysis.markers["energy_line"] == 10
    assert parse_frequency_analysis_text(text) is None
    result = parse_orca_output_text(text, source_path=str(out))
    assert (result.method, result.basis_set, result.charge, result.multiplicity) == (
        "PBE",
        "def2-TZVP",
        1,
        2,
    )
    assert result.energy_hartree == -101


def test_printed_mode_column_drives_atom_assignment() -> None:
    analysis = parse_frequency_analysis_text(
        _GEOMETRY + _ENERGY + _FREQ + "6: -100 cm**-1\n" + _MATRIX
    )
    assert analysis is not None
    (summary,) = mode_summaries(analysis, (0, 1))
    assert (summary.mode_index, summary.top_atoms[0].element) == (6, "O")


@pytest.mark.parametrize(
    "geometry,matrix",
    [
        (_GEOMETRY, _MATRIX.replace("1.0", "NaN")),
        (_GEOMETRY, _MATRIX.split("1 0.0")[0]),
        (_GEOMETRY + _GEOMETRY.replace("C 0.0", "C BAD"), _MATRIX),
    ],
)
def test_incomplete_mode_has_no_alignment(geometry: str, matrix: str) -> None:
    analysis = parse_frequency_analysis_text(
        geometry + _ENERGY + _FREQ + "0: -100 cm**-1\n" + matrix
    )
    assert analysis is not None
    assert mode_summaries(analysis, (0, 1)) == ()


def test_thermochemistry_stays_with_one_temperature() -> None:
    text = (
        _ENERGY + "THERMOCHEMISTRY AT 298.15 K\nTotal Enthalpy ... -99.9 Eh\n"
        "# Final Gibbs free energy ... -999 Eh\nZero point energy ... -1..2 Eh\n"
        "THERMOCHEMISTRY AT 500 K\nFinal Gibbs free energy ... -99.95 Eh\n"
    )
    result = parse_orca_output_text(text, source_path="job.out")
    assert (result.thermo_temperature_k, result.enthalpy) == (298.15, -99.9)
    assert result.gibbs_energy is result.gibbs_correction is result.zpe_correction is None


def test_neb_ignores_echo_and_comment() -> None:
    result = parse_neb_output_text(
        "| 1> # THE NEB OPTIMIZATION HAS CONVERGED\n# THE TS OPTIMIZATION HAS CONVERGED\n"
    )
    assert not result.neb_converged and not result.ts_converged


def test_scan_rows_preserve_finite_repulsive_energies(tmp_path: Path) -> None:
    out = tmp_path / "scan.out"
    out.write_text(
        "THE CALCULATED SURFACE USING THE 'ACTUAL ENERGY'\n1.0 -99.0\n# 1.5 -91.0\nwarning 1.5 -30.0\n1.5 0.25\n2.0 -9.0D+01\n"
    )
    assert [(p.index, p.energy) for p in parse_scan_actual_surface(out)] == [
        (1, -99),
        (2, 0.25),
        (3, -90),
    ]


@pytest.mark.parametrize("name", ["OptTS", "Freq", "IRC"])
def test_quoted_argument_is_preserved_but_not_an_operation(tmp_path: Path, name: str) -> None:
    lines = [f'! HF STO-3G "{name}"']
    path = tmp_path / "job.inp"
    assert queue_detail_kind(path, lines) == "sp"
    assert completion_mode(route_facts(path, lines=lines)) == CompletionMode("sp", False)
    assert ensure_route_keywords(lines, ["TightSCF"])
    assert lines == [f'! HF STO-3G "{name}" TightSCF']


@pytest.mark.parametrize("bad", ["NaN", "Inf", "****", "1E999"])
def test_invalid_path_energy_does_not_join_unrelated_points(bad: str) -> None:
    from orca_auto.orca.report.irc import parse_irc_output_text

    rows = f"1 -1 0 0 0\n2 {bad} 0 0 0\n3 -2 0 0 0\n"
    assert not parse_irc_output_text("IRC PATH SUMMARY\n" + rows).path_points
    assert not parse_neb_output_text("PATH SUMMARY FOR NEB-TS\n" + rows).path_points
    recovered = parse_irc_output_text(
        "IRC PATH SUMMARY\n" + rows + "IRC PATH SUMMARY\n1 -5 0 0 0\n"
    )
    assert recovered.path_points[0].energy_hartree == -5


def test_diagnostic_prose_cannot_supply_a_measurement_or_verdict() -> None:
    result = parse_orca_output_text(
        _ENERGY + "Warning: Final Gibbs free energy ... -200 Eh\n", source_path="job.out"
    )
    assert result.gibbs_energy is None
    neb = parse_neb_output_text(
        "Missing: THE NEB OPTIMIZATION HAS CONVERGED\nMissing: THE TS OPTIMIZATION HAS CONVERGED\n"
    )
    assert not neb.ts_converged and not neb.neb_converged


def test_irc_iteration_overflow_is_not_a_measurement() -> None:
    from orca_auto.orca.report.irc import parse_irc_output_text

    parsed = parse_irc_output_text("FORWARD IRC\n1 1E999 0 0 0\n2 -100 0 0 0\n")
    assert [point.iteration for point in parsed.iterations] == [2]


def test_thermodynamics_accepts_fortran_exponents_and_rejects_overflow() -> None:
    result = parse_orca_output_text(
        _ENERGY + "Final Gibbs free energy ... -9.9D+1 Eh\nTotal Enthalpy ... 1E999 Eh\n",
        source_path="job.out",
    )
    assert result.gibbs_energy == -99
    assert result.gibbs_correction == 1
    assert result.enthalpy is None
