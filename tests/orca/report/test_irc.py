from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orca_auto.orca import evidence
from orca_auto.orca.report import irc, si
from orca_auto.orca.report.composer import collect_html_report_parts
from orca_auto.orca.report.irc import IrcReportData, parse_irc_output, parse_irc_output_text
from orca_auto.orca.report.publication import write_job_html_report, write_report_files
from orca_auto.orca.route_rules import route_facts
from tests.engine_artifact_helpers import bind_report_generation, report_generation_target
from tests.orca_output_helpers import (
    IRC_BLOCK,
    IRC_MONITOR_BLOCK,
    write_irc_inp,
    write_irc_out,
)


def _irc_data(reaction_dir: Path, state: dict[str, Any]) -> IrcReportData:
    parts = collect_html_report_parts(reaction_dir, state)
    assert parts is not None and parts.irc is not None
    return parts.irc


def _state(
    reaction_dir: Path,
    out_path: Path,
    *,
    extra_attempts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = [
        {
            "index": 1,
            "inp_path": str(reaction_dir / "rxn.inp"),
            "out_path": str(out_path),
            "return_code": 0,
            "analyzer_status": "completed",
            "analyzer_reason": "normal_termination",
            "markers": {"irc_marker_found": True},
            "patch_actions": [],
            "started_at": "2026-07-07T01:00:00+00:00",
            "ended_at": "2026-07-07T01:12:00+00:00",
        }
    ]
    attempts.extend(extra_attempts or [])
    return {
        "job_id": "job_irc",
        "run_id": "run_irc",
        "reaction_dir": str(reaction_dir),
        "selected_inp": str(reaction_dir / "rxn.inp"),
        "status": "completed",
        "started_at": "2026-07-07T01:00:00+00:00",
        "updated_at": "2026-07-07T01:12:00+00:00",
        "attempts": attempts,
        "final_result": {
            "status": "completed",
            "analyzer_status": "completed",
            "reason": "normal_termination",
            "completed_at": "2026-07-07T01:12:30+00:00",
            "last_out_path": str(out_path),
        },
    }


def test_parse_irc_output_reads_settings_iterations_and_path_summary(tmp_path: Path) -> None:
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC")

    parsed = parse_irc_output(out_path)

    assert parsed.irc_marker_found
    assert parsed.settings[0].label == "Nr. of atoms"
    assert any(setting.label == "Max. no of cycles MaxIter" for setting in parsed.settings)
    assert any(setting.value == "2.000 mEh" for setting in parsed.settings)
    assert any(setting.value == "job_IRC_Full_trj.xyz" for setting in parsed.settings)
    assert [point.direction for point in parsed.iterations] == [
        "FORWARD",
        "FORWARD",
        "FORWARD",
        "BACKWARD",
        "BACKWARD",
    ]
    assert parsed.iterations[2].delta_e_kcal == pytest.approx(-33.081)
    assert len(parsed.path_points) == 5
    ts = next(point for point in parsed.path_points if point.marker == "TS")
    assert ts.step == 3
    assert ts.energy_hartree == pytest.approx(-343.99728)


def test_parse_irc_output_accepts_monitored_internal_columns(tmp_path: Path) -> None:
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC", irc_block=IRC_MONITOR_BLOCK)

    parsed = parse_irc_output(out_path)

    assert [(point.direction, point.iteration) for point in parsed.iterations] == [
        ("FORWARD", 0),
        ("FORWARD", 1),
        ("BACKWARD", 0),
        ("BACKWARD", 1),
    ]
    assert parsed.iterations[1].delta_e_kcal == pytest.approx(-0.044911)
    assert parsed.iterations[3].rms_gradient == pytest.approx(0.000141)
    assert [point.step for point in parsed.path_points] == [1, 2, 3, 4, 5]
    assert [point.marker for point in parsed.path_points] == ["", "", "TS", "", ""]
    assert parsed.path_points[2].energy_hartree == pytest.approx(-1613.778834)
    assert parsed.path_points[0].relative_kcal == pytest.approx(-0.061075)
    assert parsed.path_points[4].rms_gradient == pytest.approx(0.000128)


@pytest.mark.parametrize(
    ("marker_text", "found"),
    [
        # The completion analyzer's IRC_PATH_FOUND_NEEDLES, matched in upper
        # case inside one execution line (input echoes and comments excluded).
        ("IRC PATH SUMMARY", True),
        ("IRC  PATH SUMMARY", False),
        ("IRC\nPATH SUMMARY", False),
        ("irc path summary", True),
        ("|  1> ! IRC  # IRC PATH SUMMARY", False),
        ("irc-drv", True),
        ("XIRC PATH SUMMARY", True),
        ("IRC PATH SUMMARYX", True),
    ],
    ids=[
        "header",
        "double_space",
        "newline",
        "lower_case",
        "input_echo",
        "driver_banner",
        "glued_prefix",
        "glued_suffix",
    ],
)
def test_irc_path_found_badge_uses_the_analyzer_needles_on_execution_lines(
    marker_text: str, found: bool
) -> None:
    text = f"{marker_text}\n****ORCA TERMINATED NORMALLY****\n"

    assert parse_irc_output_text(text).irc_marker_found is found


def test_irc_report_with_monitored_internals_renders_path_profile(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC", irc_block=IRC_MONITOR_BLOCK)

    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "No IRC path-summary points were parsed" not in text
    assert "IRC path profile" in text
    assert "TS marker" in text
    assert "5 path pts, 4 IRC iter" in text


def test_collect_irc_report_data_summarizes_path(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC")

    data = _irc_data(tmp_path, _state(tmp_path, out_path))

    assert data is not None
    assert data.orca_version == "6.0.1"
    assert data.path_points[-1].relative_kcal == pytest.approx(-33.081)
    assert data.attempts[0].detail == "5 path pts, 5 IRC iter"
    assert data.optimization_steps == ()


def test_collect_irc_report_data_reads_the_selected_final_output_beside_a_contentless_retry(
    tmp_path: Path,
) -> None:
    # final_result.last_out_path selects rxn.out (see _state); the later
    # contentless retry stays an attempt-history row and never replaces the
    # selected primary output's IRC evidence.
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC")
    dead_out = tmp_path / "rxn_retry.out"
    dead_out.write_text("ORCA crashed before the IRC driver started\n", encoding="utf-8")

    state = _state(
        tmp_path,
        out_path,
        extra_attempts=[
            {
                "index": 2,
                "inp_path": str(tmp_path / "rxn.inp"),
                "out_path": str(dead_out),
                "return_code": 1,
                "analyzer_status": "failed",
                "analyzer_reason": "abnormal_termination",
                "markers": {},
                "patch_actions": [],
                "started_at": "2026-07-07T01:13:00+00:00",
                "ended_at": "2026-07-07T01:13:30+00:00",
            }
        ],
    )
    data = _irc_data(tmp_path, state)

    assert data is not None
    assert len(data.path_points) == 5
    assert data.irc_marker_found


@pytest.mark.parametrize(
    "initial_has_data,trailing_kind",
    [(True, None), (True, "empty"), (True, "freq"), (True, "missing"), (False, "empty")],
    ids=["complete", "trailing-empty", "trailing-freq", "trailing-missing", "only-empty"],
)
def test_irc_report_decodes_each_attempt_output_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_has_data: bool,
    trailing_kind: str | None,
) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(
        out_path,
        route="! B3LYP def2-SVP IRC",
        irc_block=IRC_BLOCK if initial_has_data else "",
    )
    existing_outputs = [str(out_path)]
    state = _state(tmp_path, out_path)
    if trailing_kind is not None:
        trailing_out = tmp_path / "rxn_retry.out"
        if trailing_kind == "freq":
            write_irc_out(trailing_out, route="! B3LYP def2-SVP Freq", freq=True, irc_block="")
        elif trailing_kind == "empty":
            trailing_out.write_text(
                "ORCA crashed before the IRC driver started\n", encoding="utf-8"
            )
        if trailing_out.exists():
            existing_outputs.append(str(trailing_out))
        state["attempts"].append({"index": 2, "out_path": str(trailing_out)})
        state["final_result"]["last_out_path"] = str(trailing_out)

    # Every IRC fact (path table, final result, frequencies, optimization
    # progress) comes from one decoded snapshot per attempt output.
    read_paths: list[str] = []
    original_read = evidence.read_orca_text

    def tracked_read(path: str) -> str:
        read_paths.append(path)
        return original_read(path)

    monkeypatch.setattr(evidence, "read_orca_text", tracked_read)

    data = _irc_data(tmp_path, state)

    assert data is not None
    # The current badge and path profile come only from the final output; a
    # trailing attempt that became the final output has neither, and the
    # initial attempt's data stays in its own attempt row below.
    final_has_data = initial_has_data and trailing_kind is None
    assert len(data.path_points) == (5 if final_has_data else 0)
    assert data.irc_marker_found is final_has_data
    assert data.attempts[0].detail == ("5 path pts, 5 IRC iter" if initial_has_data else "")
    if trailing_kind is not None:
        assert data.attempts[-1].detail == ""
    assert data.imaginary_count == (1 if trailing_kind == "freq" else None)
    assert sorted(read_paths) == sorted(existing_outputs)


def test_irc_report_footer_omits_a_missing_final_output(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC")
    missing_out = tmp_path / "rxn_retry.out"
    state = _state(tmp_path, out_path, extra_attempts=[{"index": 2, "out_path": str(missing_out)}])
    state["final_result"]["last_out_path"] = str(missing_out)

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "IRC path profile" in text
    assert "last output:" not in text
    assert "rxn_retry.out" not in text
    assert "<code>rxn.out</code>" not in text


def test_irc_report_html_renders_path_profile(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC")

    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path

    assert path == report_generation_target(tmp_path)[0] / "job_report.html"
    text = path.read_text(encoding="utf-8")
    assert "IRC report" in text
    assert "IRC path profile" in text
    assert "TS marker" in text
    assert "path endpoint 1" in text
    assert "job_IRC_Full_trj.xyz" in text
    assert "kcal mol⁻¹" in text
    assert "<polyline" in text
    assert "TS optimization convergence" not in text


def test_irc_report_does_not_publish_unverified_electronic_state(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC")
    out_path.write_text(out_path.read_text().replace("|  2> * xyz 0 1", ""))

    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "0 / 1" not in text
    assert "unavailable" in text


def test_combined_optts_freq_irc_route_renders_composite_sections(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! OptTS Freq IRC B3LYP def2-SVP")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! OptTS Freq IRC B3LYP def2-SVP", freq=True, opt=True)

    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "IRC report" in text
    assert "TS report" not in text
    assert "Calculation summary" in text
    assert "TS optimization convergence" in text
    assert "Vibrational summary" in text
    assert "IRC path profile" in text
    assert "TS opt cycles" in text
    assert text.index("TS optimization convergence") < text.index("Calculation summary")
    assert text.count("<h2>Attempt chain</h2>") == 1
    assert text.count("<h2>Vibrational summary</h2>") == 1
    assert text.count(">IRC path found</span>") == 1
    assert text.count('<div class="metric-label">Final energy</div>') == 1
    assert text.count('<div class="metric-label">Imaginary frequencies</div>') == 1


def test_irc_frequencies_from_an_earlier_attempt_name_their_source(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! OptTS Freq IRC B3LYP def2-SVP")
    earlier = tmp_path / "rxn_attempt1.out"
    write_irc_out(earlier, route="! OptTS Freq IRC B3LYP def2-SVP", freq=True, opt=True)
    final = tmp_path / "rxn.out"
    write_irc_out(final, route="! OptTS Freq IRC B3LYP def2-SVP", opt=True)
    state = _state(tmp_path, earlier)
    state["attempts"].append(dict(state["attempts"][0], index=2, out_path=str(final)))
    state["final_result"]["last_out_path"] = str(final)

    data = _irc_data(tmp_path, state)

    assert data.imaginary_count is not None
    assert data.frequency_source_note == "from attempt 1, not the final output"
    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path
    assert path is not None
    assert "from attempt 1, not the final output" in path.read_text(encoding="utf-8")


def test_irc_frequencies_from_the_final_output_carry_no_source_note(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! OptTS Freq IRC B3LYP def2-SVP")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! OptTS Freq IRC B3LYP def2-SVP", freq=True, opt=True)

    data = _irc_data(tmp_path, _state(tmp_path, out_path))

    assert data.imaginary_count is not None
    assert data.frequency_source_note == ""


def test_irc_report_with_missing_path_summary_has_fallback(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(
        out_path,
        route="! B3LYP def2-SVP IRC",
        irc_block=IRC_BLOCK.split("IRC PATH SUMMARY", maxsplit=1)[0],
    )

    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "No IRC path-summary points were parsed" in text
    assert "IRC setup" in text


def test_multiline_route_classifies_ts_correctly(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP\n! OptTS Freq IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! OptTS Freq IRC B3LYP def2-SVP", freq=True, opt=True)

    data = _irc_data(tmp_path, _state(tmp_path, out_path))

    assert data is not None
    assert "OptTS" in " ".join(data.header.route_lines)
    assert data.ts_route
    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "TS optimization convergence" in text
    assert "TS opt cycles" in text
    assert "expected 1" in text


def test_neb_trajectory_not_captured_as_irc_setting(tmp_path: Path) -> None:
    neb_plus_irc_block = ("Writing initial trajectory to file  .... neb_init.xyz\n\n") + IRC_BLOCK
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! NEB-TS IRC B3LYP def2-SVP", irc_block=neb_plus_irc_block)

    parsed = parse_irc_output(out_path)

    assert not any("neb_init" in s.value for s in parsed.settings)
    assert any("job_IRC_Full_trj.xyz" in s.value for s in parsed.settings)


def test_write_report_files_emits_irc_html_and_summary_si(tmp_path: Path) -> None:
    write_irc_inp(tmp_path / "rxn.inp", "! B3LYP def2-SVP IRC")
    out_path = tmp_path / "rxn.out"
    write_irc_out(out_path, route="! B3LYP def2-SVP IRC")

    state = _state(tmp_path, out_path)
    generation = bind_report_generation(tmp_path, state)
    reports = write_report_files(tmp_path, state)

    assert reports["report_html"] == str(generation / "job_report.html")
    assert reports["si_block"] == str(generation / "si_block.md")
    si_text = (generation / "si_block.md").read_text(encoding="utf-8")
    assert "IRC validation summary" in si_text
    assert "Storing full IRC trajectory in: job_IRC_Full_trj.xyz" in si_text
    assert "C      0.000000" not in si_text


def _completed_irc_job(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    selected = tmp_path / "rxn.inp"
    output = tmp_path / "rxn.out"
    route = "! B3LYP def2-SVP IRC"
    write_irc_inp(selected, route)
    write_irc_out(output, route=route)
    return selected, _state(tmp_path, output)


@pytest.mark.parametrize("missing", [True, False])
def test_irc_si_requires_a_readable_final_path_even_when_html_can_show_history(
    tmp_path: Path, missing: bool
) -> None:
    selected, state = _completed_irc_job(tmp_path)
    final = tmp_path / "final.out"
    if not missing:
        final.mkdir()
    state["final_result"]["last_out_path"] = str(final)

    data = _irc_data(tmp_path, state)
    assert data.attempts[0].detail == "5 path pts, 5 IRC iter"
    assert data.path_points == ()
    assert data.result is None
    with pytest.raises(si.IrcReportError if missing else OSError):
        si.collect_irc_si_block(tmp_path, state, route_facts(selected))


def test_irc_path_survives_an_unreadable_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected, state = _completed_irc_job(tmp_path)

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("result unreadable")

    monkeypatch.setattr(evidence, "_parsed_output", unavailable)
    data = _irc_data(tmp_path, state)
    block = si.collect_irc_si_block(tmp_path, state, route_facts(selected))

    assert data.result is None
    assert block is not None
    assert data.orca_version == block.orca_version == ""
    assert data.path_points == block.path_points
    assert len(data.path_points) == 5


def test_irc_html_keeps_result_when_path_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected, state = _completed_irc_job(tmp_path)

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("path unreadable")

    monkeypatch.setattr(irc, "parsed_output_facts", unavailable)
    data = _irc_data(tmp_path, state)

    assert data.path_points == ()
    assert data.result is not None
    assert data.orca_version == "6.0.1"
    with pytest.raises(PermissionError, match="path unreadable"):
        si.collect_irc_si_block(tmp_path, state, route_facts(selected))


def test_irc_result_parse_error_is_not_treated_as_missing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected, state = _completed_irc_job(tmp_path)
    state["attempts"] = []

    def invalid(*args: Any, **kwargs: Any) -> None:
        raise ValueError("invalid result")

    monkeypatch.setattr(evidence, "_parsed_output", invalid)
    with pytest.raises(ValueError, match="invalid result"):
        _irc_data(tmp_path, state)
    with pytest.raises(ValueError, match="invalid result"):
        si.collect_irc_si_block(tmp_path, state, route_facts(selected))


@pytest.mark.parametrize(
    ("method", "basis", "level"),
    [("M<", "B", "M&lt;/B"), ("", "B", "B"), ("M", "", "M"), ("", "", "")],
)
def test_irc_summary_and_card_use_report_level(
    tmp_path: Path, method: str, basis: str, level: str
) -> None:
    _, state = _completed_irc_job(tmp_path)
    data = _irc_data(tmp_path, state)
    assert data.result is not None
    result = replace(
        data.result,
        energy_hartree=-1.23456789,
        solvation="water",
        charge=-1,
        multiplicity=2,
        electronic_state_verified=False,
    )
    data = replace(data, method=method, basis_set=basis, result=result)
    summary = irc._calculation_summary_html(data)
    cards = irc._irc_metric_cards(data, is_primary=True, optimization_elsewhere=False)
    if level:
        assert f"<th>Level</th><td>{level}</td>" in summary
    else:
        assert "<th>Level</th>" not in summary
    assert "<th>Charge / multiplicity</th><td>unavailable</td>" in summary
    assert "<td>-1.23456789 Eh</td>" in summary
    note = f'<div class="metric-note">{level}</div>' if level else ""
    assert f"-1.234568 <small>Eh</small></div>{note}</div>" in cards
