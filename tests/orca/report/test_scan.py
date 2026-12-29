from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orca_auto.orca.evidence import parsed_frequency_analysis
from orca_auto.orca.report.composer import collect_html_report_parts
from orca_auto.orca.report.publication import write_job_html_report, write_report_files
from orca_auto.orca.report.scan import _profile_chart_svg, scan_report_component
from tests.engine_artifact_helpers import bind_report_generation, report_generation_target
from tests.orca_output_helpers import (
    COORDS_BLOCK,
    SCAN_FREQ_BLOCK,
    SCAN_MODES_BLOCK,
    SCAN_SURFACE_BLOCK,
    write_scan_inp,
    write_scan_out,
)


def _state(reaction_dir: Path, out_path: Path) -> dict[str, Any]:
    return {
        "job_id": "job_test",
        "run_id": "run_test",
        "reaction_dir": str(reaction_dir),
        "selected_inp": str(reaction_dir / "rxn.inp"),
        "status": "completed",
        "started_at": "2026-07-03T01:00:00+00:00",
        "updated_at": "2026-07-03T04:00:00+00:00",
        "attempts": [
            {
                "index": 1,
                "inp_path": str(reaction_dir / "rxn.inp"),
                "out_path": str(out_path),
                "return_code": 0,
                "analyzer_status": "completed",
                "analyzer_reason": "ts_criteria_met",
                "markers": {},
                "patch_actions": [],
                "started_at": "2026-07-03T01:00:00+00:00",
                "ended_at": "2026-07-03T03:48:00+00:00",
            }
        ],
        "final_result": {
            "status": "completed",
            "analyzer_status": "completed",
            "reason": "ts_criteria_met",
            "completed_at": "2026-07-03T03:48:30+00:00",
            "last_out_path": str(out_path),
        },
    }


def test_parse_frequency_analysis_reads_last_blocks(tmp_path: Path) -> None:
    out_path = tmp_path / "rxn.out"
    stale = SCAN_FREQ_BLOCK.replace("-155.30", "-999.00")
    out_path.write_text(
        COORDS_BLOCK + stale + COORDS_BLOCK + SCAN_FREQ_BLOCK + SCAN_MODES_BLOCK,
        encoding="utf-8",
    )

    analysis = parsed_frequency_analysis(out_path)

    assert analysis is not None
    assert len(analysis.frequencies) == 9
    assert analysis.frequencies[6] == pytest.approx(-155.30)
    assert [atom[0] for atom in analysis.atoms] == ["H", "O", "O"]
    vector = analysis.mode_vector(6)
    assert vector[0] == pytest.approx(0.9)
    assert vector[3] == pytest.approx(-0.3)
    assert vector[8] == pytest.approx(0.0)


def test_parse_frequency_analysis_without_freq_block(tmp_path: Path) -> None:
    out_path = tmp_path / "rxn.out"
    out_path.write_text(COORDS_BLOCK + SCAN_SURFACE_BLOCK, encoding="utf-8")
    assert parsed_frequency_analysis(out_path) is None


def test_collect_summarizes_imaginary_mode_and_alignment(tmp_path: Path) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)

    parts = collect_html_report_parts(tmp_path, _state(tmp_path, out_path))

    assert parts is not None
    data = parts.scan
    assert data is not None
    assert data.imaginary_count == 1
    assert len(data.mode_summaries) == 1
    summary = data.mode_summaries[0]
    assert summary.imaginary
    assert summary.frequency_cm == pytest.approx(-155.30)
    top = summary.top_atoms[0]
    assert (top.element, top.atom_index) == ("H", 0)
    # Mode 6: H moves +x, first O moves -x; scanned bond B(0,1) lies on x, so
    # the alignment is |(0.9 - (-0.3))| / sqrt(2).
    assert summary.scan_alignment == pytest.approx(1.2 / 2**0.5, rel=1e-6)
    assert data.forward_barrier_kcal is not None
    assert data.forward_barrier_kcal > 0.5
    assert data.segments[0].points[0].coordinates[0] == pytest.approx(1.86)


def test_non_scan_input_gets_no_scan_section(tmp_path: Path) -> None:
    inp = tmp_path / "rxn.inp"
    inp.write_text("! Opt B3LYP def2-SVP\n* xyzfile 0 1 input.xyz\n", encoding="utf-8")
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)

    parts = collect_html_report_parts(tmp_path, _state(tmp_path, out_path))

    assert parts is not None
    assert parts.scan is None
    assert parts.opt is not None


def test_write_job_html_report_renders_scan_sections(tmp_path: Path) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)

    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path

    assert path == report_generation_target(tmp_path)[0] / "job_report.html"
    text = path.read_text(encoding="utf-8")
    assert "Relaxed scan report" in text
    assert "ts_criteria_met" in text
    assert "<polyline" in text
    assert "initial relaxed scan" in text
    assert "imaginary mode" in text
    assert "B(0,1)" in text
    assert "85%" in text
    assert "TS criteria met" in text


def test_scan_report_footer_omits_a_missing_final_output(tmp_path: Path) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)
    missing_out = tmp_path / "rxn_retry.out"
    state = _state(tmp_path, out_path)
    state["attempts"].append({"index": 2, "out_path": str(missing_out)})
    state["final_result"]["last_out_path"] = str(missing_out)

    path = write_job_html_report(
        tmp_path, state, generation_target=report_generation_target(tmp_path)
    ).path

    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert "Relaxed scan report" in text
    assert "last output:" not in text
    assert "rxn_retry.out" not in text
    assert "<code>rxn.out</code>" not in text


def test_relaxed_scan_gets_profile_report_not_opt_report(tmp_path: Path) -> None:
    inp = tmp_path / "rxn.inp"
    inp.write_text(
        "\n".join(
            [
                "! Opt B3LYP def2-SVP",
                "",
                "%geom",
                "  Scan",
                "    B 0 1 = 1.86, 1.96, 3",
                "  end",
                "end",
                "",
                "* xyzfile 0 1 input.xyz",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)

    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path

    assert path == report_generation_target(tmp_path)[0] / "job_report.html"
    text = path.read_text(encoding="utf-8")
    assert "Relaxed scan report" in text
    assert "ScanTS" not in text
    assert "Scan energy profile" in text
    assert "<polyline" in text
    assert "initial relaxed scan" in text
    assert "Interior barrier" in text
    assert "prominence over the shallower flank" in text
    assert "Optimization convergence" not in text
    # Freq block present in the fixture out: the vibrational summary and the
    # scan-coordinate alignment apply to relaxed scans too.
    assert "B(0,1)" in text
    assert "85%" in text


def _scan_report_text(tmp_path: Path, geom_block: str) -> str:
    (tmp_path / "rxn.inp").write_text(
        "! Opt B3LYP def2-SVP Freq\n" + geom_block + "* xyzfile 0 1 input.xyz\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)
    path = write_job_html_report(
        tmp_path, _state(tmp_path, out_path), generation_target=report_generation_target(tmp_path)
    ).path
    assert path is not None
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "geom_block",
    [
        "%geom Scan\n  B 0 1 = 1.86, 1.96, 3\n  end\nend\n",
        "%geom\n  MaxIter 80\n  Scan B 0 1 = 1.86, 1.96, 3 end\nend\n",
        "%geom\n  Scan\n    B 0 1 [1.86 1.91 1.96]\n  end\nend\n",
    ],
    ids=["header", "single-line", "value-list"],
)
def test_every_relaxed_scan_form_gets_the_profile_report(tmp_path: Path, geom_block: str) -> None:
    text = _scan_report_text(tmp_path, geom_block)

    assert "Relaxed scan report" in text
    assert "Scan energy profile" in text
    assert "Optimization convergence" not in text
    assert "B(0,1) = 1.86 &#8594; 1.96 Å, 3 pt" in text
    assert "B(0,1) / Å" in text


def test_unreadable_scan_coordinate_still_gets_the_profile_report(tmp_path: Path) -> None:
    text = _scan_report_text(tmp_path, "%geom\n  Scan\n    B 0 1 = 1.86 to 1.96\n  end\nend\n")

    assert "Relaxed scan report" in text
    assert "Optimization convergence" not in text
    assert "for a minimum" not in text
    assert "scan coordinate</text>" in text


@pytest.mark.parametrize(
    ("geom_block", "label"),
    [
        (
            "%geom\n  Scan\n    D 3 0 1 2 = 122.779, 61.1088, 13\n  end\nend\n",
            "D(3,0,1,2)",
        ),
        ("%geom\n  Scan\n    A 0 1 2 = 122.779, 61.1088, 13\n  end\nend\n", "A(0,1,2)"),
    ],
    ids=["dihedral", "angle"],
)
def test_angular_scan_is_labelled_in_degrees(tmp_path: Path, geom_block: str, label: str) -> None:
    text = _scan_report_text(tmp_path, geom_block)

    assert f"{label} = 122.779 &#8594; 61.1088 °, 13 pt" in text
    assert f"{label} / °" in text
    assert "&#8491;" not in text
    assert f"{label} / Å" not in text


def test_write_report_files_includes_html_for_scan(tmp_path: Path) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)

    state = _state(tmp_path, out_path)
    generation = bind_report_generation(tmp_path, state)
    reports = write_report_files(tmp_path, state)

    assert reports["report_html"] == str(generation / "job_report.html")
    assert (generation / "job_report.html").exists()


def test_write_report_files_skips_html_and_removes_stale_for_md(
    tmp_path: Path,
) -> None:
    # MD is a non-stationary job type with no HTML report (single points and IRC
    # now have their own report flavors, so they no longer cover this path).
    inp = tmp_path / "rxn.inp"
    inp.write_text("! B3LYP def2-SVP MD\n* xyzfile 0 1 input.xyz\n", encoding="utf-8")
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)
    state = _state(tmp_path, out_path)
    generation = bind_report_generation(tmp_path, state)
    # Leftover report from a previous Opt job in this reused generation
    # must not survive, or downstream links would surface an obsolete report.
    stale = generation / "job_report.html"
    stale.write_text("<html>old opt report</html>", encoding="utf-8")

    reports = write_report_files(tmp_path, state)

    assert "report_html" not in reports
    assert not stale.exists()


def test_repeated_scan_does_not_create_an_interior_barrier(tmp_path: Path) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out = tmp_path / "rxn.out"
    out.write_text("THE CALCULATED SURFACE USING THE 'ACTUAL ENERGY'\n1.0 -100.0\n2.0 -99.99\n")
    state = _state(tmp_path, out)
    state["attempts"].append({"index": 2, "out_path": str(out)})
    parts = collect_html_report_parts(tmp_path, state)
    assert parts and parts.scan
    assert len(parts.scan.segments) == 2
    assert parts.scan.forward_barrier_kcal is None


@pytest.mark.parametrize(
    ("count", "attempt", "irc_present", "expected_note"),
    [
        (0, 0, False, "from attempt 0"),
        (2, None, False, ""),
        (None, 1, False, None),
        (1, 1, True, None),
    ],
)
def test_scan_frequency_card_tracks_source_and_defers_to_irc(
    tmp_path: Path,
    count: int | None,
    attempt: int | None,
    irc_present: bool,
    expected_note: str | None,
) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out_path = tmp_path / "rxn.out"
    write_scan_out(out_path)
    parts = collect_html_report_parts(tmp_path, _state(tmp_path, out_path))
    assert parts is not None and parts.scan is not None
    data = replace(parts.scan, imaginary_count=count, frequency_attempt_index=attempt)
    component = scan_report_component(data, is_primary=False, irc_present=irc_present)
    label = '<div class="metric-label">Imaginary frequencies</div>'
    if expected_note is None:
        assert label not in component.metrics_html
    else:
        note = f'<div class="metric-note">{expected_note}</div>' if expected_note else ""
        assert (
            f'{label}<div class="metric-value">{count}</div>{note}</div>' in component.metrics_html
        )


@pytest.mark.parametrize(
    ("blocks", "count", "frequencies"),
    [
        ("", None, ()),
        (SCAN_FREQ_BLOCK, 1, ()),
        (
            SCAN_FREQ_BLOCK.replace("-155.30 cm**-1 ***imaginary mode***", "55.30 cm**-1")
            + SCAN_MODES_BLOCK,
            0,
            (55.30,),
        ),
    ],
    ids=["no-analysis", "no-vectors", "lowest-real-mode"],
)
def test_scan_counts_imaginary_frequencies_independently_of_mode_summaries(
    tmp_path: Path, blocks: str, count: int | None, frequencies: tuple[float, ...]
) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out_path = tmp_path / "rxn.out"
    out_path.write_text(COORDS_BLOCK + SCAN_SURFACE_BLOCK + blocks, encoding="utf-8")

    parts = collect_html_report_parts(tmp_path, _state(tmp_path, out_path))

    assert parts is not None and parts.scan is not None
    assert parts.scan.imaginary_count == count
    assert tuple(mode.frequency_cm for mode in parts.scan.mode_summaries) == frequencies


def test_scan_attempt_details_stay_aligned_across_a_missing_output(tmp_path: Path) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    final = tmp_path / "rxn.out"
    write_scan_out(final)
    first = tmp_path / "first.out"
    first.write_text("THE CALCULATED SURFACE USING THE 'ACTUAL ENERGY'\n1.0 -100.0\n2.0 -99.99\n")
    state = _state(tmp_path, final)
    state["attempts"] = [
        {"index": 4, "out_path": str(first), "patch_actions": ["resume_scan"]},
        {"index": 5, "out_path": str(tmp_path / "missing.out")},
        {"index": 7, "out_path": str(final), "patch_actions": ["stop"]},
    ]

    parts = collect_html_report_parts(tmp_path, state)

    assert parts and parts.scan
    assert [(r.index, r.label, r.detail, r.terminal_actions) for r in parts.scan.attempts] == [
        (4, "initial relaxed scan", "2", ()),
        (5, "resume", "", ()),
        (7, "attempt", "3", ("stop",)),
    ]
    assert [segment.attempt_index for segment in parts.scan.segments] == [4, 7]


def test_scan_chart_shares_energy_reference_across_single_point_attempts(tmp_path: Path) -> None:
    write_scan_inp(tmp_path / "rxn.inp")
    out = tmp_path / "rxn.out"
    write_scan_out(out)
    parts = collect_html_report_parts(tmp_path, _state(tmp_path, out))
    assert parts and parts.scan
    data = parts.scan
    segment = data.segments[0]
    first = replace(segment, points=segment.points[:1])
    retry = replace(segment, attempt_index=2, role="attempt", points=segment.points[-1:])

    assert _profile_chart_svg(replace(data, segments=(first,))) == ""
    svg = _profile_chart_svg(replace(data, segments=(first, retry)))
    assert '<circle cx="81.2" cy="35.4"' in svg
    assert '<circle cx="722.8" cy="278.0"' in svg
    assert "<polyline" not in svg
