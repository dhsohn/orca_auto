"""Single-point job report (job_report.html for SP / bare-Freq jobs)."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orca_auto.orca.evidence import OrcaStructureEvidence
from orca_auto.orca.parser import OrcaResult
from orca_auto.orca.report.composer import collect_html_report_parts
from orca_auto.orca.report.publication import write_job_html_report, write_report_files
from orca_auto.orca.report.si import render_si_block_md
from orca_auto.orca.report.sp import SpReportData, _energy_rows, _metric_cards
from tests.engine_artifact_helpers import bind_report_generation, report_generation_target
from tests.orca_output_helpers import sp_out_text


def _sp_data(reaction_dir: Path, state: dict[str, Any]) -> SpReportData:
    parts = collect_html_report_parts(reaction_dir, state)
    assert parts is not None and parts.sp is not None
    return parts.sp


def _job_dir(
    tmp_path: Path,
    *,
    inp_text: str,
    out_text: str,
    status: str = "completed",
) -> dict[str, Any]:
    inp = tmp_path / "rxn.inp"
    inp.write_text(inp_text, encoding="utf-8")
    out = tmp_path / "rxn.out"
    out.write_text(out_text, encoding="utf-8")
    return {
        "job_id": "job_test",
        "run_id": "run_test",
        "reaction_dir": str(tmp_path),
        "selected_inp": str(inp),
        "status": status,
        "started_at": "2026-07-06T01:00:00+00:00",
        "updated_at": "2026-07-06T02:00:00+00:00",
        "attempts": [
            {
                "index": 1,
                "inp_path": str(inp),
                "out_path": str(out),
                "return_code": 0,
                "analyzer_status": status,
                "analyzer_reason": "normal_termination",
                "markers": {},
                "patch_actions": [],
                "started_at": "2026-07-06T01:00:00+00:00",
                "ended_at": "2026-07-06T01:20:00+00:00",
            }
        ],
        "final_result": {
            "status": status,
            "analyzer_status": status,
            "reason": "normal_termination",
            "completed_at": "2026-07-06T01:20:30+00:00",
            "last_out_path": str(out),
        },
    }


_SP_INP = "! wB97M-V def2-TZVPP CPCM(toluene)\n* xyz 0 1\nC 0 0 0\n*\n"
_FREQ_INP = "! B3LYP def2-SVP Freq\n* xyz 0 1\nC 0 0 0\n*\n"


def test_collect_sp_report_parses_energy_and_si_block(tmp_path: Path) -> None:
    state = _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text())

    data = _sp_data(tmp_path, state)

    assert data is not None
    assert data.result is not None
    assert data.result.energy_hartree == pytest.approx(-1234.567890123456)
    assert data.imaginary_count is None
    assert data.mode_summaries == ()
    assert data.si_block_text is not None
    assert data.si_block_text.startswith(f"== {tmp_path.name} ==")


def test_sp_report_html_renders_energy_and_embedded_si_block(tmp_path: Path) -> None:
    state = _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text())

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path == report_generation_target(tmp_path)[0] / "job_report.html"
    text = path.read_text(encoding="utf-8")
    assert "SP report" in text
    assert "-1234.567890" in text
    assert "Charge / multiplicity" in text
    assert "initial SP" in text
    # Pure single point: no frequency data, so no vibrational section.
    assert "Vibrational summary" not in text
    assert "Imaginary frequencies" not in text
    # Copy-paste-ready SI block embedded in the page.
    assert "<pre>" in text
    assert f"== {tmp_path.name} ==" in text
    assert "si_block.md" in text


def test_sp_report_footer_omits_a_missing_final_output(tmp_path: Path) -> None:
    state = _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text())
    missing_out = tmp_path / "rxn_retry.out"
    state["attempts"].append({"index": 2, "out_path": str(missing_out)})
    state["final_result"]["last_out_path"] = str(missing_out)

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "SP report" in text
    assert "last output:" not in text
    assert "rxn_retry.out" not in text
    assert "<code>rxn.out</code>" not in text


def test_sp_report_does_not_publish_unverified_electronic_state(tmp_path: Path) -> None:
    state = _job_dir(
        tmp_path,
        inp_text=_SP_INP,
        out_text=sp_out_text().replace("|  2> * xyz 0 1", ""),
    )

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "Charge 0, Multiplicity 1" not in text
    assert "0 / 1" not in text
    assert "unavailable" in text


def test_bare_freq_report_includes_vibrational_summary_and_thermo(tmp_path: Path) -> None:
    state = _job_dir(
        tmp_path,
        inp_text=_FREQ_INP,
        out_text=sp_out_text(route="B3LYP def2-SVP Freq", freq_block=True, thermo=True),
    )

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "SP report" in text
    assert "Vibrational summary" in text
    assert "Imaginary frequencies" in text
    assert "-80.5" in text
    assert "ZPE correction" in text
    assert "G-E(el)" in text


def test_failed_sp_report_keeps_attempt_chain_without_si_block(tmp_path: Path) -> None:
    state = _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text(), status="failed")

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "Attempt chain" in text
    # No SI block for an incomplete job: nothing must look publishable.
    assert "SI block" not in text


def test_write_report_files_emits_html_and_si_for_sp(tmp_path: Path) -> None:
    state = _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text())
    generation = bind_report_generation(tmp_path, state)

    reports = write_report_files(tmp_path, state)

    assert reports["report_html"] == str(generation / "job_report.html")
    assert reports["si_block"] == str(generation / "si_block.md")
    assert (generation / "job_report.html").exists()
    assert (generation / "si_block.md").exists()


def test_report_retry_reads_an_output_replaced_with_the_same_size_and_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # HTML and SI were written, machine.json failed, and the output was then
    # replaced keeping its byte length and mtime. The retry in the same process
    # must render the replacement, which machine.json science always re-reads
    # byte by byte, never the cached facts of the file that is gone.
    from orca_auto.orca.report import publication

    state = _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text(energy=-1234.5))
    generation = bind_report_generation(tmp_path, state)
    out = tmp_path / "rxn.out"
    original = out.stat()
    real_write_report_json = publication.write_report_json

    def failing_write_report_json(*args: Any, **kwargs: Any) -> Path:
        raise OSError("machine.json write interrupted")

    monkeypatch.setattr(publication, "write_report_json", failing_write_report_json)
    with pytest.raises(OSError, match="interrupted"):
        write_report_files(tmp_path, state)
    assert "-1234.5" in (generation / "si_block.md").read_text(encoding="utf-8")

    replacement = tmp_path / "rxn.out.new"
    replacement.write_text(sp_out_text(energy=-4321.5), encoding="utf-8")
    replacement.replace(out)
    os.utime(out, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert (out.stat().st_size, out.stat().st_mtime_ns) == (
        original.st_size,
        original.st_mtime_ns,
    )
    monkeypatch.setattr(publication, "write_report_json", real_write_report_json)

    write_report_files(tmp_path, state)

    assert (generation / "machine.json").exists()
    for report in ("job_report.html", "si_block.md"):
        published = (generation / report).read_text(encoding="utf-8")
        assert "-4321.5" in published, report
        assert "-1234.5" not in published, report


def test_output_replaced_during_publication_abandons_it_before_machine_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The output is replaced (same size and mtime) after the HTML report read
    # it and before the SI block does: HTML and SI would describe different
    # outputs, so the publication stops before machine.json, and the next one
    # publishes all three from the replacement.
    from orca_auto.orca.evidence import OutputChangedDuringPublication
    from orca_auto.orca.report import publication

    state = _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text(energy=-1234.5))
    generation = bind_report_generation(tmp_path, state)
    out = tmp_path / "rxn.out"
    original = out.stat()
    real_write_si_block = publication.write_si_block

    def replace_then_write_si(*args: Any, **kwargs: Any) -> Any:
        replacement = tmp_path / "rxn.out.new"
        replacement.write_text(sp_out_text(energy=-4321.5), encoding="utf-8")
        replacement.replace(out)
        os.utime(out, ns=(original.st_atime_ns, original.st_mtime_ns))
        return real_write_si_block(*args, **kwargs)

    monkeypatch.setattr(publication, "write_si_block", replace_then_write_si)
    with pytest.raises(OutputChangedDuringPublication, match="rxn.out"):
        write_report_files(tmp_path, state)
    assert not (generation / "machine.json").exists()

    monkeypatch.setattr(publication, "write_si_block", real_write_si_block)
    write_report_files(tmp_path, state)

    assert (generation / "machine.json").exists()
    for report in ("job_report.html", "si_block.md"):
        published = (generation / report).read_text(encoding="utf-8")
        assert "-4321.5" in published, report
        assert "-1234.5" not in published, report


def test_vibrational_summary_prefers_the_final_output(tmp_path: Path) -> None:
    # The metric cards must agree with the embedded SI block, which is built
    # from the final output only; the attempt chain is just the fallback.
    state = _job_dir(
        tmp_path,
        inp_text=_FREQ_INP,
        out_text=sp_out_text(route="B3LYP def2-SVP Freq", freq_block=True, thermo=True),
    )
    stale = tmp_path / "rxn_stale.out"
    stale.write_text(
        sp_out_text(route="B3LYP def2-SVP Freq", freq_block=True).replace("-80.50", "-333.00"),
        encoding="utf-8",
    )
    # Last attempt points at a stale output; final_result still names rxn.out.
    state["attempts"][-1]["out_path"] = str(stale)

    data = _sp_data(tmp_path, state)

    assert data is not None
    assert data.imaginary_count == 1
    assert any(abs(summary.frequency_cm + 80.5) < 0.01 for summary in data.mode_summaries)


def test_vibrational_summary_falls_back_to_attempt_outputs(tmp_path: Path) -> None:
    # Final output without a frequency section (e.g. the freq step never ran):
    # an earlier attempt's analysis still fills the vibrational summary.
    state = _job_dir(
        tmp_path,
        inp_text=_FREQ_INP,
        out_text=sp_out_text(route="B3LYP def2-SVP Freq"),
    )
    earlier = tmp_path / "rxn_attempt1.out"
    earlier.write_text(sp_out_text(route="B3LYP def2-SVP Freq", freq_block=True), encoding="utf-8")
    state["attempts"].insert(0, dict(state["attempts"][0], index=1, out_path=str(earlier)))

    data = _sp_data(tmp_path, state)

    assert data is not None
    assert data.imaginary_count == 1
    # The count is not the final output's: the card says where it came from,
    # as the Opt report does.
    assert data.frequency_source_note == "from attempt 1, not the final output"


def test_frequency_fallback_source_is_shown_in_the_sp_report(tmp_path: Path) -> None:
    state = _job_dir(
        tmp_path,
        inp_text=_FREQ_INP,
        out_text=sp_out_text(route="B3LYP def2-SVP Freq"),
        status="failed",
    )
    state["final_result"]["reason"] = "frequency_evidence_missing"
    earlier = tmp_path / "rxn_attempt1.out"
    earlier.write_text(sp_out_text(route="B3LYP def2-SVP Freq", freq_block=True), encoding="utf-8")
    state["attempts"].insert(0, dict(state["attempts"][0], index=1, out_path=str(earlier)))

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert '<div class="metric-label">Imaginary frequencies</div>' in text
    assert "from attempt 1, not the final output" in text


def test_final_output_frequencies_carry_no_source_note(tmp_path: Path) -> None:
    state = _job_dir(
        tmp_path,
        inp_text=_FREQ_INP,
        out_text=sp_out_text(route="B3LYP def2-SVP Freq", freq_block=True),
    )

    data = _sp_data(tmp_path, state)

    assert data.imaginary_count == 1
    assert data.frequency_source_note == ""


@pytest.mark.parametrize("keyword", ["EnGrad", "EnergyGrad", "engrad"])
def test_gradient_report_is_not_labeled_energy_only_sp(tmp_path: Path, keyword: str) -> None:
    state = _job_dir(
        tmp_path,
        inp_text=f"! UKS r2SCAN-3c {keyword} CPCM(Water) TightSCF DefGrid3\n",
        out_text=sp_out_text(),
    )
    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "EnGrad report" in text
    assert "initial EnGrad" in text
    assert "SP report" not in text
    assert "initial SP" not in text
    assert "Calculation type" not in text
    assert "Gradient values and completeness are not validated" not in text
    assert "-1234.567890" in text


@pytest.mark.parametrize("route", ["! UKS r2SCAN-3c # EnGrad", '! UKS "EnGrad"', "! UKS MyEnGrad"])
def test_commented_gradient_keyword_keeps_sp_report(tmp_path: Path, route: str) -> None:
    state = _job_dir(tmp_path, inp_text=route + "\n", out_text=sp_out_text())
    assert not _sp_data(tmp_path, state).is_engrad


@pytest.mark.parametrize(
    ("temperature", "suffix"),
    [(None, ""), (0.0, " (0.00 K)"), (350.126, " (350.13 K)")],
)
@pytest.mark.parametrize("include_zpe", [False, True])
def test_html_and_si_share_thermochemistry_order_and_temperature(
    temperature: float | None, suffix: str, include_zpe: bool
) -> None:
    result = OrcaResult(
        source_path="job.out",
        energy_hartree=-2.0,
        energy_ev=-54.4228,
        energy_kcalmol=-1255.02,
        thermo_temperature_k=temperature,
        zpe_correction=0.0 if include_zpe else None,
        enthalpy=-1.9,
        gibbs_energy=-1.95,
        gibbs_correction=0.05,
    )
    block = OrcaStructureEvidence("job", "sp", result, None, None)
    expected = [("E(el)", "-2.000000 Eh", "-54.4228 eV · -1255.02 kcal·mol⁻¹")]
    if include_zpe:
        expected.append(("ZPE correction", "0.000000 Eh", ""))
    expected.extend(
        [
            (f"H{suffix}", "-1.900000 Eh", ""),
            (f"G{suffix}", "-1.950000 Eh", ""),
            ("G-E(el)", "0.050000 Eh", ""),
        ]
    )

    assert _energy_rows(result) == expected
    # The SI block reserves the ZPE label width even when that measurement is absent.
    assert render_si_block_md(block).splitlines()[3:] == [
        f"{label:<14} = {value:>19}" for label, value, _ in expected
    ]


@pytest.mark.parametrize(
    ("method", "basis", "solvent", "note"),
    [
        ("M", "B", "S&", "M/B · S&amp;"),
        ("M", "", "", "M"),
        ("", "B", "S", "B · S"),
        ("", "", "S", "S"),
        ("", "", "", ""),
    ],
)
def test_sp_final_energy_note(
    tmp_path: Path, method: str, basis: str, solvent: str, note: str
) -> None:
    data = _sp_data(tmp_path, _job_dir(tmp_path, inp_text=_SP_INP, out_text=sp_out_text()))
    assert data.result is not None
    result = replace(
        data.result,
        method=method,
        basis_set=basis,
        solvation=solvent,
        charge=-1,
        multiplicity=2,
        electronic_state_verified=True,
    )
    cards = _metric_cards(replace(data, result=result))
    note_html = f'<div class="metric-note">{note}</div>' if note else ""
    assert f"-1234.567890 <small>Eh</small></div>{note_html}</div>" in cards
    assert '<div class="metric-value">-1 / 2</div>' in cards


@pytest.mark.parametrize(("status", "unreadable"), [("completed", False), ("failed", True)])
def test_sp_frequency_fallback_never_supplies_final_result(
    tmp_path: Path, status: str, unreadable: bool
) -> None:
    state = _job_dir(
        tmp_path, inp_text=_FREQ_INP, out_text=sp_out_text(freq_block=True), status=status
    )
    retry = tmp_path / "retry.out"
    retry.write_text(sp_out_text(freq_block=True).replace("-80.50", "-333.00"), encoding="utf-8")
    final = tmp_path / "final.out"
    if unreadable:
        final.mkdir()
    state["attempts"].extend(
        [
            {"index": 2, "out_path": str(retry)},
            {"index": 3, "out_path": str(final)},
        ]
    )
    state["final_result"]["last_out_path"] = str(final)

    data = _sp_data(tmp_path, state)

    assert data.result is None
    assert data.si_block_text is None
    assert data.frequency_source_note == "from attempt 2, not the final output"
    assert data.mode_summaries[0].frequency_cm == pytest.approx(-333.0)
