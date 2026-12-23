from __future__ import annotations

import re
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orca_auto.core.confined_io import MAX_INPUT_SNAPSHOT_BYTES
from orca_auto.core.queue.generation import is_visible_generation_name
from orca_auto.orca import input_blocks, input_references
from orca_auto.orca.execution_binding import (
    retire_snapshot_intent_for_row,
    verify_orca_execution_snapshot,
)
from orca_auto.orca.execution_binding._inputs import _inline_geometry_atom_count, _runtime_outputs
from orca_auto.orca.file_identity import file_content_identity
from orca_auto.orca.geometry_limits import MAX_ADMISSION_ATOMS, MAX_HESSIAN_ADMISSION_ATOMS
from orca_auto.orca.input_blocks import parse_input
from orca_auto.orca.operation_facts import parse_operation_facts
from orca_auto.orca.route_rules import route_facts
from tests.conftest import build_submitted_snapshot, write_fake_orca


def _route_outputs(lines: list[str]) -> Any:
    """The binding's runtime outputs for ``lines``, through the shared operation facts."""
    return _runtime_outputs(parse_operation_facts(lines, inp_path=Path("job.inp")))


def _visible_generations(job_dir: Path) -> list[Path]:
    return [path for path in job_dir.iterdir() if is_visible_generation_name(path.name)]


def _snapshot(tmp_path: Path) -> tuple[Path, Path, dict[str, Any], dict[str, int]]:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "input.xyz").write_text("1\ninput\nH 0 0 0\n", encoding="utf-8")
    (job_dir / "charges.pc").write_text("0\n", encoding="utf-8")
    (job_dir / "guess.gbw").write_bytes(b"checkpoint")
    (job_dir / "initial.hess").write_text("$hessian\n1\n1.0\n$end\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        "\n".join(
            [
                "! Opt MORead",
                '%moinp "guess.gbw"',
                '%pointcharges "charges.pc"',
                "%geom",
                '  InHessName "initial.hess"',
                "end",
                "* xyzfile 0 1 input.xyz",
                "",
            ]
        ),
        encoding="utf-8",
    )
    executable = write_fake_orca(tmp_path / "orca")
    resources = {"max_cores": 2, "max_memory_gb": 4}
    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str((job_dir / "input.xyz").resolve()),
        resource_request=resources,
        orca_executable=executable,
    )
    return job_dir, selected, snapshot, resources


def _same_basename_neb_sources(
    tmp_path: Path,
    *,
    reactant_payload: str,
    product_payload: str,
) -> tuple[Path, Path, Path, Path]:
    job_dir = tmp_path / "job"
    reactant = job_dir / "reactant" / "input.xyz"
    product = job_dir / "product" / "input.xyz"
    reactant.parent.mkdir(parents=True)
    product.parent.mkdir()
    reactant.write_text(reactant_payload, encoding="utf-8")
    product.write_text(product_payload, encoding="utf-8")
    selected = job_dir / "neb.inp"
    selected.write_text(
        '! NEB-TS\n%neb\n  Product "product/input.xyz"\nend\n* xyzfile 0 1 reactant/input.xyz\n',
        encoding="utf-8",
    )
    return job_dir, selected, reactant, product


def _verify(
    job_dir: Path,
    _selected: Path,
    snapshot: dict[str, Any],
    resources: dict[str, int],
) -> tuple[Path, str]:
    return verify_orca_execution_snapshot(
        job_dir,
        snapshot,
        expected_selected_inp=snapshot["selected_inp"],
        expected_source_selected_inp=snapshot["source_selected_inp"],
        expected_selected_input_xyz=str((job_dir / "input.xyz").resolve()),
        expected_resource_request=resources,
    )


def test_orca_execution_snapshot_binds_selected_dependencies_and_executable(
    tmp_path: Path,
) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)

    verified_selected, executable = _verify(job_dir, selected, snapshot, resources)

    assert verified_selected == Path(snapshot["selected_inp"])
    assert executable == str((tmp_path / "orca").resolve())
    assert snapshot["dependency_paths"] == [
        str((job_dir / "charges.pc").resolve()),
        str((job_dir / "guess.gbw").resolve()),
        str((job_dir / "initial.hess").resolve()),
        str((job_dir / "input.xyz").resolve()),
    ]
    assert snapshot["version"] == 4
    assert set(snapshot["source_inputs"]) == {
        "selected_source",
        "dependency_000000",
        "dependency_000001",
        "dependency_000002",
        "dependency_000003",
    }
    assert "input_snapshots" not in snapshot
    assert "input_snapshot_namespace" not in snapshot
    execution_dir = Path(snapshot["execution_dir"])
    assert execution_dir.parent == job_dir.resolve()
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{8}", execution_dir.name)
    assert all(
        Path(identity["path"]).parent == execution_dir
        for identity in snapshot["materialized_inputs"].values()
    )
    assert {
        role: Path(identity["path"]).name
        for role, identity in snapshot["materialized_inputs"].items()
    } == {
        "dependency_000000": "charges.pc",
        "dependency_000001": "guess.gbw",
        "dependency_000002": "initial.hess",
        "dependency_000003": "input.xyz",
    }
    assert not (job_dir / ".orca_auto_orca_executions").exists()
    assert not (job_dir / ".orca_auto_input_snapshots").exists()
    assert (
        job_dir / ".orca_auto_snapshot_intents" / f"{snapshot['snapshot_intent_token']}.json"
    ).is_file()
    bound_text = verified_selected.read_text(encoding="utf-8")
    assert str(job_dir) not in bound_text
    assert "* xyzfile 0 1 input.xyz" in bound_text
    assert '%moinp "orca_auto_moinp_guess.gbw"' in bound_text
    assert '%pointcharges "charges.pc"' in bound_text
    assert 'InHessName "initial.hess"' in bound_text
    assert ".inputs/" not in bound_text


def test_visible_generation_name_contract() -> None:
    assert is_visible_generation_name("20260716-224400-3da546fd")
    assert not is_visible_generation_name("generation-20260716-224400-3da546fd")
    assert not is_visible_generation_name("20260716-224400-3DA546FD")
    assert not is_visible_generation_name("20260716-224400-3da546f")
    assert not is_visible_generation_name("20260716-224400-3da546fd0")
    assert not is_visible_generation_name("2026716-224400-3da546fd")
    assert not is_visible_generation_name("20260716-224400-3da546fd\n")
    assert not is_visible_generation_name("٢٠٢٦٠٧١٦-٢٢٤٤٠٠-3da546fd")


def test_orca_execution_snapshot_allows_same_stem_xyz_dependency(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    geometry = job_dir / "h2.xyz"
    geometry.write_text("2\nH2\nH 0 0 0\nH 0 0 0.74\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(
        "! HF STO-3G SP\n* xyzfile 0 1 h2.xyz\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str(geometry.resolve()),
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    generation = Path(snapshot["execution_dir"])
    assert {path.name for path in generation.iterdir()} == {"h2.inp", "h2.xyz"}
    assert Path(snapshot["materialized_inputs"]["dependency_000000"]["path"]) == (
        generation / "h2.xyz"
    )
    assert "* xyzfile 0 1 h2.xyz" in Path(snapshot["selected_inp"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "route",
    [
        "! HF STO-3G Opt",
        "! HF STO-3G TightOpt",
        "! HF STO-3G SloppyOpt",
        "! HF STO-3G CrudeOpt",
        "! HF STO-3G OptH",
        "! HF STO-3G L-OptH",
        "! HF STO-3G MD-L-Opt",
        "! HF STO-3G MD-L-OptH",
        "! XTB QMMMOpt",
        "! HF STO-3G SurfCrossOpt",
        "! HF STO-3G MECP-Opt",
        "! HF STO-3G CI-Opt",
        "! HF STO-3G ConicalIntersect-Opt",
        "! HF STO-3G OptTS(GMF)",
        "! XTB GOAT",
        "! XTB GOAT-Explore",
    ],
)
def test_orca_execution_snapshot_inlines_same_stem_xyz_for_optimization(
    tmp_path: Path,
    route: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    geometry = job_dir / "h2.xyz"
    geometry.write_text("2\nH2\nH 0 0 0\nH 0 0 0.74\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(f"{route}\n* xyzfile 0 1 h2.xyz\n", encoding="utf-8")

    resources = {"max_cores": 1, "max_memory_gb": 1}
    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str(geometry.resolve()),
        resource_request=resources,
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    generation = Path(snapshot["execution_dir"])
    bound_text = Path(snapshot["selected_inp"]).read_text(encoding="utf-8")
    assert "* xyzfile" not in bound_text
    assert "* xyz 0 1\nH 0 0 0\nH 0 0 0.74\n*" in bound_text
    assert snapshot["runtime_mutable_input_roles"] == ["dependency_000000"]
    runtime_xyz = generation / "h2.xyz"
    assert stat.S_IMODE(runtime_xyz.stat().st_mode) == 0o600
    runtime_xyz.write_text("1\noptimized\nH 1 2 3\n", encoding="utf-8")

    with pytest.raises(ValueError, match="private dependency"):
        verify_orca_execution_snapshot(
            job_dir,
            snapshot,
            expected_selected_inp=snapshot["selected_inp"],
            expected_source_selected_inp=snapshot["source_selected_inp"],
            expected_selected_input_xyz=str(geometry.resolve()),
            expected_resource_request=resources,
        )
    verify_orca_execution_snapshot(
        job_dir,
        snapshot,
        expected_selected_inp=snapshot["selected_inp"],
        expected_source_selected_inp=snapshot["source_selected_inp"],
        expected_selected_input_xyz=str(geometry.resolve()),
        expected_resource_request=resources,
        allow_runtime_outputs=True,
    )


def test_orca_execution_snapshot_rejects_same_stem_hessian_for_frequency(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    hessian = job_dir / "h2.hess"
    hessian.write_text("$hessian\n1\n1.0\n$end\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(
        '! HF STO-3G Freq\n%geom InHessName "h2.hess" end\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="runtime/output file: h2.hess"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)


@pytest.mark.parametrize(
    "dependency_name",
    [
        "h2.out",
        "h2.gbw",
        "job_state.json",
        "machine.json",
        "job_report.html",
        "si_block.md",
        "execution_provenance.json",
        "orca_auto_moinp_seed.gbw",
    ],
)
def test_orca_execution_snapshot_rejects_generation_runtime_name_collisions(
    tmp_path: Path,
    dependency_name: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / dependency_name
    dependency.write_bytes(b"runtime-name collision")
    selected = job_dir / "h2.inp"
    selected.write_text(
        f'%moinp "{dependency_name}"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="runtime/output file"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)


@pytest.mark.parametrize(
    "route",
    [
        "! HF STO-3G EnGrad",
        "! HF STO-3G EnergyGrad",
        "! HF STO-3G Opt",
        "! HF STO-3G SloppyOpt",
        "! HF STO-3G CrudeOpt",
        "! HF STO-3G OptH",
        "! HF STO-3G L-OPT",
        "! HF STO-3G L-OPTH",
        "! HF STO-3G QMMMOpt",
        "! HF STO-3G QMMMOpt/pDynamo",
        "! HF STO-3G CI-OPT",
        "! HF STO-3G ConicalIntersect-Opt",
        "! HF STO-3G SurfCrossOpt",
        "! HF STO-3G MECP-Opt",
        "! HF STO-3G OptTS",
        "! HF STO-3G OptTS(GMF)",
        "! XTB GOAT",
        "! HF STO-3G IRC",
        "! HF STO-3G NumGrad",
    ],
)
def test_orca_execution_snapshot_rejects_engrad_name_collisions_for_gradient_routes(
    tmp_path: Path,
    route: str,
) -> None:
    dependency_name = "h2.engrad"
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / dependency_name
    dependency.write_text("0\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(
        f'{route}\n%pointcharges "{dependency_name}"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="runtime/output file"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)


def _neb_restart_job(tmp_path: Path, route: str, restart_name: str) -> tuple[Path, Path, Path]:
    job_dir = tmp_path / "TS6_NEB-TS"
    previous = job_dir / "20260724-231121-813ed27d"
    previous.mkdir(parents=True)
    (previous / restart_name).write_text(
        "1\nimage0\nH 0 0 0\n>\n1\nimage1\nH 0 0 0.1\n",
        encoding="utf-8",
    )
    (job_dir / "input.xyz").write_text("1\nreactant\nH 0 0 0\n", encoding="utf-8")
    (job_dir / "output.xyz").write_text("1\nproduct\nH 0 0 1\n", encoding="utf-8")
    selected = job_dir / "nebts.inp"
    selected.write_text(
        f'{route}\n%neb\n  Product "output.xyz"\n'
        f'  Restart_ALLXYZFile "{previous.name}/{restart_name}"\nend\n'
        "* xyzfile 0 1 input.xyz\n",
        encoding="utf-8",
    )
    return job_dir, previous, selected


@pytest.mark.parametrize(
    "route",
    [
        "! HF STO-3G NEB",
        "! HF STO-3G NEB-CI",
        "! HF STO-3G NEB-TS",
        "! HF STO-3G ZOOM-NEB-TS",
    ],
)
def test_orca_execution_snapshot_rejects_neb_restart_path_named_like_neb_output(
    tmp_path: Path,
    route: str,
) -> None:
    job_dir, previous, selected = _neb_restart_job(tmp_path, route, "nebts_MEP.allxyz")

    with pytest.raises(ValueError, match=r"runtime/output file: nebts_MEP\.allxyz; rename"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert _visible_generations(job_dir) == [previous]


@pytest.mark.parametrize(
    "dependency_name",
    [
        "nebts_MEP_trj.xyz",
        "nebts_MEP_ALL_trj.xyz",
        "nebts_MEP_zoom.allxyz",
        "nebts_initial_path_trj.xyz",
        "nebts_NEB-CI_converged.xyz",
        "nebts_NEB-TS_converged.xyz",
        "nebts_trj.xyz",
        "nebts_im0.gbw",
        "nebts_im21.cpcm",
        "nebts.interp",
        "nebts.final.interp",
        "nebts.NEB.log",
        "nebts.opt",
        "nebts.hess",
        "nebts_MMFTSOpt_trj.xyz",
        "nebts_spline.dat",
    ],
)
def test_orca_execution_snapshot_rejects_neb_output_name_collisions(
    tmp_path: Path,
    dependency_name: str,
) -> None:
    job_dir = tmp_path / "job"
    previous = job_dir / "previous"
    previous.mkdir(parents=True)
    (previous / dependency_name).write_text("0\n", encoding="utf-8")
    selected = job_dir / "nebts.inp"
    selected.write_text(
        f'! HF STO-3G NEB-TS\n%pointcharges "previous/{dependency_name}"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=f"runtime/output file: {re.escape(dependency_name)}"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)


@pytest.mark.parametrize(
    ("neb_setting", "preoptimized"),
    [
        pytest.param("", False, id="default"),
        pytest.param("  PreOpt_Ends false\n", False, id="preopt-ends-false"),
        pytest.param("  PreOpt off\n", False, id="preopt-off"),
        pytest.param("  PreOpt_EndPoints = 0\n", False, id="preopt-endpoints-0"),
        pytest.param("  PreOpt_Minima NO\n", False, id="preopt-minima-no"),
        pytest.param("  PreOpt_Ends true\n", True, id="preopt-ends-true"),
        pytest.param("  PreOpt yes\n", True, id="preopt-yes"),
        pytest.param("  PreOpt_EndPoints = 1\n", True, id="preopt-endpoints-1"),
        pytest.param("  PreOpt_Minima On\n", True, id="preopt-minima-on"),
        pytest.param("  PreOpt_Ends maybe\n", True, id="unreadable-value"),
        pytest.param("  PreOpt_Ends\n", True, id="missing-value"),
        pytest.param(
            "  Monitor_Internals\n  { B 0 1 }\n  end\n  PreOpt_Ends true\n",
            True,
            id="after-monitor-internals",
        ),
        pytest.param(
            "  Monitor_Internals{ B 0 1 }\n  end\n  PreOpt_Ends true\n",
            True,
            id="after-attached-brace-monitor-internals",
        ),
    ],
)
@pytest.mark.parametrize(
    "dependency_name",
    ["nebts_reactant.gbw", "nebts_reactant_trj.xyz", "nebts_product.opt"],
)
def test_orca_execution_snapshot_reserves_neb_preopt_names_only_with_preopt(
    tmp_path: Path,
    neb_setting: str,
    preoptimized: bool,
    dependency_name: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / dependency_name).write_text("0\n", encoding="utf-8")
    selected = job_dir / "nebts.inp"
    selected.write_text(
        f"! HF STO-3G NEB-TS\n%neb\n{neb_setting}end\n"
        f'%pointcharges "{dependency_name}"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    def build() -> dict[str, Any]:
        return build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    if preoptimized:
        with pytest.raises(ValueError, match=f"runtime/output file: {re.escape(dependency_name)}"):
            build()
        assert not _visible_generations(job_dir)
    else:
        snapshot = build()
        assert Path(snapshot["materialized_inputs"]["dependency_000000"]["path"]).name == (
            dependency_name
        )


def test_orca_execution_snapshot_binds_neb_end_points_named_like_preopt_sub_jobs(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    for name in ("rxn_reactant.xyz", "rxn_product.xyz"):
        (job_dir / name).write_text("1\nend point\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "rxn.inp"
    selected.write_text(
        '! HF STO-3G NEB-TS\n%neb\n  Product "rxn_product.xyz"\nend\n'
        "* xyzfile 0 1 rxn_reactant.xyz\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert sorted(Path(path).name for path in snapshot["dependency_paths"]) == [
        "rxn_product.xyz",
        "rxn_reactant.xyz",
    ]


def test_orca_execution_snapshot_rejects_neb_end_point_after_monitor_internals_preopt(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    for name in ("rxn_reactant.xyz", "rxn_product.xyz"):
        (job_dir / name).write_text("1\nend point\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "rxn.inp"
    selected.write_text(
        '! HF STO-3G NEB-TS\n%neb\n  Product "rxn_product.xyz"\n'
        "  Monitor_Internals\n  { B 0 1 }\n  end\n  PreOpt_Ends true\nend\n"
        "* xyzfile 0 1 rxn_reactant.xyz\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="runtime/output file: rxn_product.xyz"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )
    assert not _visible_generations(job_dir)


@pytest.mark.parametrize(
    ("route", "neb_block", "geometry_reference", "dependency_name"),
    [
        pytest.param(
            "! HF STO-3G NEB-TS",
            '  Product "nebts_product.xyz"\n  PreOpt_Ends true\n',
            "input.xyz",
            "nebts_product.xyz",
            id="product-endpoint",
        ),
        pytest.param(
            "! HF STO-3G NEB-TS",
            '  Product "output.xyz"\n  PreOpt_Ends true\n',
            "nebts_reactant.xyz",
            "nebts_reactant.xyz",
            id="reactant-endpoint",
        ),
        pytest.param(
            "! HF STO-3G NEB-MMFTS",
            '  Product "output.xyz"\n  NEB_TS_XYZFILE "previous/nebts_MMF-TS_converged.xyz"\n',
            "input.xyz",
            "nebts_MMF-TS_converged.xyz",
            id="mmfts-converged",
        ),
    ],
)
def test_orca_execution_snapshot_rejects_neb_endpoint_and_mmfts_output_names(
    tmp_path: Path,
    route: str,
    neb_block: str,
    geometry_reference: str,
    dependency_name: str,
) -> None:
    job_dir = tmp_path / "job"
    previous = job_dir / "previous"
    previous.mkdir(parents=True)
    xyz = "1\nimage\nH 0 0 0\n"
    (previous / "nebts_MMF-TS_converged.xyz").write_text(xyz, encoding="utf-8")
    for name in ("input.xyz", "output.xyz", "nebts_product.xyz", "nebts_reactant.xyz"):
        (job_dir / name).write_text(xyz, encoding="utf-8")
    selected = job_dir / "nebts.inp"
    selected.write_text(
        f"{route}\n%neb\n{neb_block}end\n* xyzfile 0 1 {geometry_reference}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=f"runtime/output file: {re.escape(dependency_name)}"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)


@pytest.mark.parametrize(
    ("route", "dependency_name"),
    [
        ("! HF STO-3G SP", "nebts_MEP.allxyz"),
        ("! HF STO-3G SP", "nebts.interp"),
        ("! HF STO-3G NEB-TS", "nebts_image.xyz"),
        ("! HF STO-3G NEB-TS", "other_MEP.allxyz"),
        ("! HF STO-3G NEB-TS", "nebts_products.xyz"),
    ],
)
def test_orca_execution_snapshot_allows_names_outside_neb_outputs(
    tmp_path: Path,
    route: str,
    dependency_name: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / dependency_name
    dependency.write_text("0\n", encoding="utf-8")
    selected = job_dir / "nebts.inp"
    selected.write_text(
        f'{route}\n%pointcharges "{dependency_name}"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert Path(snapshot["materialized_inputs"]["dependency_000000"]["path"]).name == (
        dependency_name
    )


def test_orca_execution_snapshot_binds_renamed_neb_restart_path(tmp_path: Path) -> None:
    job_dir, previous, selected = _neb_restart_job(
        tmp_path, "! HF STO-3G NEB-TS", "restart_path.allxyz"
    )
    resources = {"max_cores": 1, "max_memory_gb": 1}

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request=resources,
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    restart = Path(snapshot["execution_dir"]) / "restart_path.allxyz"
    assert str((previous / "restart_path.allxyz").resolve()) in snapshot["dependency_paths"]
    assert restart.read_bytes() == (previous / "restart_path.allxyz").read_bytes()
    assert snapshot["runtime_mutable_input_roles"] == []
    assert 'Restart_ALLXYZFile "restart_path.allxyz"' in Path(snapshot["selected_inp"]).read_text(
        encoding="utf-8"
    )
    verified_selected, _executable = verify_orca_execution_snapshot(
        job_dir,
        snapshot,
        expected_selected_inp=snapshot["selected_inp"],
        expected_source_selected_inp=snapshot["source_selected_inp"],
        expected_selected_input_xyz="",
        expected_resource_request=resources,
    )
    assert verified_selected == Path(snapshot["selected_inp"])


@pytest.mark.parametrize(
    "route",
    [
        "! HF STO-3G SP",
        "! HF STO-3G SP # EnGrad",
        "! HF STO-3G NEB-TS",
        "! HF STO-3G ZOOM-NEB-TS",
        "! HF STO-3G InterpOpt",
        "! HF STO-3G RigidBodyOpt",
        "! HF STO-3G MD-L-Opt",
    ],
)
def test_orca_execution_snapshot_allows_same_stem_engrad_without_active_engrad_route(
    tmp_path: Path,
    route: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / "h2.engrad"
    dependency.write_text("external gradient data\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(
        f'{route}\n%pointcharges "h2.engrad"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert Path(snapshot["materialized_inputs"]["dependency_000000"]["path"]).name == (
        dependency.name
    )
    verified_selected, _executable = verify_orca_execution_snapshot(
        job_dir,
        snapshot,
        expected_selected_inp=snapshot["selected_inp"],
        expected_source_selected_inp=snapshot["source_selected_inp"],
        expected_selected_input_xyz="",
        expected_resource_request={"max_cores": 1, "max_memory_gb": 1},
    )
    assert verified_selected == Path(snapshot["selected_inp"])


def test_orca_execution_snapshot_allows_unreserved_dependency_name(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / "charges.dat"
    dependency.write_text("0\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(
        '! HF STO-3G Opt\n%pointcharges "charges.dat"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert Path(snapshot["materialized_inputs"]["dependency_000000"]["path"]).name == (
        dependency.name
    )


def test_orca_execution_snapshot_creates_sequential_sibling_generations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orca_auto.orca.execution_binding import _reservation

    generation_names = iter(
        (
            "20260714-224054-959479f2",
            "20260714-224055-deadbeef",
        )
    )
    monkeypatch.setattr(_reservation, "new_visible_generation_name", lambda: next(generation_names))
    job_dir, selected, first, resources = _snapshot(tmp_path)
    second = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str((job_dir / "input.xyz").resolve()),
        resource_request=resources,
        orca_executable=tmp_path / "orca",
    )

    first_dir = Path(first["execution_dir"])
    second_dir = Path(second["execution_dir"])
    assert first_dir != second_dir
    assert first_dir.parent == second_dir.parent == job_dir.resolve()
    assert {path.name for path in _visible_generations(job_dir)} == {
        "20260714-224054-959479f2",
        "20260714-224055-deadbeef",
    }
    assert first_dir.is_dir()
    assert second_dir.is_dir()
    _verify(job_dir, selected, first, resources)
    _verify(job_dir, selected, second, resources)


@pytest.mark.parametrize(
    ("reactant_payload", "product_payload"),
    [
        (
            "1\nsame endpoint\nH 0 0 0\n",
            "1\nsame endpoint\nH 0 0 0\n",
        ),
        (
            "1\nreactant\nH 0 0 0\n",
            "1\nproduct\nH 1 0 0\n",
        ),
    ],
    ids=("identical-content", "different-content"),
)
def test_orca_execution_snapshot_rejects_distinct_sources_with_same_basename_and_cleans_up(
    tmp_path: Path,
    reactant_payload: str,
    product_payload: str,
) -> None:
    job_dir, selected, reactant, product = _same_basename_neb_sources(
        tmp_path,
        reactant_payload=reactant_payload,
        product_payload=product_payload,
    )

    with pytest.raises(ValueError) as exc_info:
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(reactant.resolve()),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    message = str(exc_info.value)
    assert "different source paths use the same basename" in message
    assert "input.xyz" in message
    assert "product/input.xyz" in message
    assert "reactant/input.xyz" in message
    assert reactant.read_text(encoding="utf-8") == reactant_payload
    assert product.read_text(encoding="utf-8") == product_payload
    assert not _visible_generations(job_dir)
    assert not (job_dir / ".orca_auto_orca_executions").exists()
    assert not (job_dir / ".orca_auto_input_snapshots").exists()
    assert not list((job_dir / ".orca_auto_snapshot_intents").glob("*.json"))


def test_orca_execution_snapshot_allows_repeated_references_to_one_source_path(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    geometry = job_dir / "input.xyz"
    geometry.write_text("1\nsame source\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "neb.inp"
    selected.write_text(
        '! NEB-TS\n%neb\n  Product "./input.xyz"\nend\n* xyzfile 0 1 input.xyz\n',
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str(geometry.resolve()),
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["dependency_paths"] == [str(geometry.resolve())]
    assert set(snapshot["materialized_inputs"]) == {"dependency_000000"}
    bound_text = Path(snapshot["selected_inp"]).read_text(encoding="utf-8")
    assert 'Product "input.xyz"' in bound_text
    assert "* xyzfile 0 1 input.xyz" in bound_text


@pytest.mark.parametrize(
    "neb_block",
    [
        '%neb\n  Product "output.xyz"\n  TS = "guessTS.xyz"\nend',
        '% neb Product "output.xyz" TS = "guessTS.xyz" end',
    ],
)
def test_orca_execution_snapshot_binds_official_neb_geometry_files(
    tmp_path: Path,
    neb_block: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    for name, label in (
        ("input.xyz", "reactant"),
        ("output.xyz", "product"),
        ("guessTS.xyz", "TS guess"),
    ):
        (job_dir / name).write_text(f"1\n{label}\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "neb.inp"
    selected.write_text(
        f"! NEB-TS HF STO-3G\n{neb_block}\n* xyzfile 0 1 input.xyz\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str((job_dir / "input.xyz").resolve()),
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["dependency_paths"] == [
        str((job_dir / "guessTS.xyz").resolve()),
        str((job_dir / "input.xyz").resolve()),
        str((job_dir / "output.xyz").resolve()),
    ]
    assert set(snapshot["materialized_inputs"]) == {
        "dependency_000000",
        "dependency_000001",
        "dependency_000002",
    }
    assert set(snapshot["source_inputs"]) == {
        "selected_source",
        "dependency_000000",
        "dependency_000001",
        "dependency_000002",
    }
    generation = Path(snapshot["execution_dir"])
    assert {path.name for path in generation.iterdir()} == {
        "neb.inp",
        "input.xyz",
        "output.xyz",
        "guessTS.xyz",
    }
    bound_text = Path(snapshot["selected_inp"]).read_text(encoding="utf-8")
    assert "* xyzfile 0 1 input.xyz" in bound_text
    assert 'Product "output.xyz"' in bound_text
    assert 'TS = "guessTS.xyz"' in bound_text
    assert ".inputs/" not in bound_text
    assert all(
        Path(identity["path"]).is_file() for identity in snapshot["materialized_inputs"].values()
    )


def test_orca_execution_snapshot_does_not_bind_product_or_ts_outside_neb_block(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        "! SP TS Product\n%scf Product missing-product.xyz TS missing-ts.xyz end\n"
        "* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["dependency_paths"] == []


def test_orca_execution_snapshot_limits_neb_file_keys_to_end_boundary(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "product.xyz").write_text("1\nproduct\nH 0 0 0\n", encoding="utf-8")
    (job_dir / "guessTS.xyz").write_text("1\nTS guess\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        '! NEB-TS\n%NEB Product = # kept # "product.xyz" TS "guessTS.xyz" end '
        "Product missing-product.xyz TS missing-ts.xyz\n"
        "%scf Product missing-scf-product.xyz TS missing-scf-ts.xyz end\n"
        "* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["dependency_paths"] == [
        str((job_dir / "guessTS.xyz").resolve()),
        str((job_dir / "product.xyz").resolve()),
    ]
    bound_text = Path(snapshot["selected_inp"]).read_text(encoding="utf-8")
    assert '# kept # "product.xyz"' in bound_text
    assert 'TS "guessTS.xyz"' in bound_text
    assert "Product missing-product.xyz TS missing-ts.xyz" in bound_text
    assert "%scf Product missing-scf-product.xyz TS missing-scf-ts.xyz end" in bound_text
    assert ".inputs/" not in bound_text
    with pytest.raises(ValueError, match="Unsupported ORCA file reference"):
        input_references.scan_orca_file_references(
            ['%NEB Product "product.xyz" end Product "missing-product.xyz"']
        )


def _intent_file(job_dir: Path, snapshot: dict[str, Any]) -> Path:
    return job_dir / ".orca_auto_snapshot_intents" / f"{snapshot['snapshot_intent_token']}.json"


@pytest.mark.parametrize("version", [2, 3, 4])
def test_retire_snapshot_intent_for_row_retires_a_matching_generation(
    tmp_path: Path, version: int
) -> None:
    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    assert _intent_file(job_dir, snapshot).is_file()

    retire_snapshot_intent_for_row(
        job_dir, SimpleNamespace(metadata={"execution_snapshot": {**snapshot, "version": version}})
    )

    assert not _intent_file(job_dir, snapshot).exists()
    assert Path(snapshot["execution_dir"]).is_dir()


def _another_generation(job_dir: Path, snapshot: dict[str, Any]) -> dict[str, Any]:
    other = job_dir / "20000101-000000-deadbeef"
    other.mkdir()
    return {"execution_dir": str(other)}


# Check order: queue root, then (under the mutation lock, after the intent is
# read and its bound directory checked) the row's generation fields.
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda job_dir, snapshot: {"snapshot_intent_queue_root": str(job_dir.parent)},
            "Queued snapshot intent does not match its queue root",
        ),
        (
            lambda job_dir, snapshot: {"snapshot_intent_token": ""},
            "Queued snapshot intent does not match its queue root",
        ),
        (
            lambda job_dir, snapshot: {"version": 1},
            "Queued snapshot has no visible generation identity",
        ),
        (
            lambda job_dir, snapshot: {"execution_dir": ""},
            "Queued snapshot has no visible generation identity",
        ),
        (
            lambda job_dir, snapshot: {"execution_dir_identity": "missing"},
            "Queued snapshot has no visible generation identity",
        ),
        (
            lambda job_dir, snapshot: {"execution_dir": Path(snapshot["execution_dir"]).name},
            "Queued snapshot has an invalid visible generation path",
        ),
        (
            lambda job_dir, snapshot: {
                "execution_dir": f"{snapshot['execution_dir']}/../{snapshot['generation_name']}"
            },
            "Queued snapshot has an invalid visible generation path",
        ),
        (_another_generation, "Queued snapshot intent names another generation"),
        (
            lambda job_dir, snapshot: {
                "execution_dir_identity": {
                    **snapshot["execution_dir_identity"],
                    "inode": snapshot["execution_dir_identity"]["inode"] + 1,
                }
            },
            "Queued snapshot intent identity does not match metadata",
        ),
    ],
)
def test_retire_snapshot_intent_for_row_refusal_texts(
    tmp_path: Path, change: Any, message: str
) -> None:
    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    row = SimpleNamespace(
        metadata={"execution_snapshot": {**snapshot, **change(job_dir, snapshot)}}
    )

    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        retire_snapshot_intent_for_row(job_dir, row)

    assert _intent_file(job_dir, snapshot).is_file()


def test_retire_snapshot_intent_for_row_checks_the_intent_before_the_row(
    tmp_path: Path,
) -> None:
    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    row = SimpleNamespace(metadata={"execution_snapshot": {**snapshot, "version": 1}})
    generation = Path(snapshot["execution_dir"])
    # Keep the original alive while its replacement is made, so the inode cannot be reused.
    generation.rename(job_dir / "moved-generation")
    generation.mkdir()

    with pytest.raises(ValueError, match="^Visible generation directory identity changed$"):
        retire_snapshot_intent_for_row(job_dir, row)

    _intent_file(job_dir, snapshot).unlink()
    retire_snapshot_intent_for_row(job_dir, row)


def test_retire_snapshot_intent_for_row_ignores_rows_without_an_intent(tmp_path: Path) -> None:
    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    bare = {
        key: value
        for key, value in snapshot.items()
        if key not in {"snapshot_intent_token", "snapshot_intent_queue_root"}
    }

    for metadata in ({}, {"execution_snapshot": "legacy"}, {"execution_snapshot": bare}):
        retire_snapshot_intent_for_row(job_dir, SimpleNamespace(metadata=metadata))
    retire_snapshot_intent_for_row(job_dir, SimpleNamespace(metadata=None))

    assert _intent_file(job_dir, snapshot).is_file()


def test_orca_cleanup_rejects_a_mismatched_visible_generation(tmp_path: Path) -> None:
    import orca_auto.orca.execution_binding as binding

    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    foreign_namespace = "20000101-000000-deadbeef"
    foreign_generation = job_dir / foreign_namespace
    foreign_generation.mkdir()
    mismatched = dict(snapshot)
    mismatched["generation_name"] = foreign_namespace

    with pytest.raises(ValueError, match="mismatched"):
        binding.cleanup_unowned_orca_execution_snapshot(job_dir, mismatched)

    assert Path(snapshot["execution_dir"]).is_dir()
    assert foreign_generation.is_dir()


def test_orca_cleanup_rejects_same_name_replacement_even_if_inode_identity_matches(
    tmp_path: Path,
) -> None:
    from orca_auto.orca.execution_binding import cleanup_unowned_orca_execution_snapshot

    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    generation = Path(snapshot["execution_dir"])
    shutil.rmtree(generation)
    generation.mkdir()
    sentinel = generation / "sentinel.txt"
    sentinel.write_text("user replacement", encoding="utf-8")
    replacement_status = generation.stat()
    simulated_inode_reuse = dict(snapshot)
    simulated_inode_reuse["execution_dir_identity"] = {
        "device": replacement_status.st_dev,
        "inode": replacement_status.st_ino,
    }

    with pytest.raises(ValueError, match="owner identity"):
        cleanup_unowned_orca_execution_snapshot(job_dir, simulated_inode_reuse)

    assert sentinel.read_text(encoding="utf-8") == "user replacement"


def test_orca_execution_directory_collision_preserves_existing_generation(
    tmp_path: Path,
) -> None:
    from orca_auto.orca.execution_binding import _reservation

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    generation_name = "20260714-224054-959479f2"
    existing = job_dir / generation_name
    existing.mkdir()
    marker = existing / "owner.txt"
    marker.write_text("owner", encoding="utf-8")

    with pytest.raises(FileExistsError):
        _reservation._execution_directory(job_dir, generation_name)

    assert marker.read_text(encoding="utf-8") == "owner"


def test_orca_cleanup_failure_retains_durable_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orca_auto.orca.execution_binding import _cleanup

    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    intent_path = (
        job_dir / ".orca_auto_snapshot_intents" / f"{snapshot['snapshot_intent_token']}.json"
    )

    def fail_remove(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated execution cleanup failure")

    monkeypatch.setattr(_cleanup, "cleanup_unowned_direct_generation_directory", fail_remove)
    with pytest.raises(OSError, match="simulated"):
        _cleanup.cleanup_unowned_orca_execution_snapshot(job_dir, snapshot)

    assert Path(snapshot["execution_dir"]).is_dir()
    assert intent_path.is_file()


def test_orca_cleanup_does_not_follow_substituted_visible_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import orca_auto.core.queue.generation_owner as generation_owner
    import orca_auto.orca.execution_binding as binding

    job_dir, _selected, snapshot, _resources = _snapshot(tmp_path)
    execution_generation = Path(snapshot["execution_dir"])
    moved_generation = job_dir / "moved-execution-generation"
    outside_generation = tmp_path / "outside-execution-generation"
    outside_generation.mkdir()
    sentinel = outside_generation / "sentinel.txt"
    sentinel.write_text("must survive", encoding="utf-8")
    original_remove = generation_owner._remove_directory_contents_at
    substituted = False

    def substitute_root(directory_fd: int, *, label: str) -> None:
        nonlocal substituted
        if not substituted and label == "ORCA execution snapshot generation":
            substituted = True
            execution_generation.rename(moved_generation)
            execution_generation.symlink_to(outside_generation, target_is_directory=True)
        original_remove(directory_fd, label=label)

    monkeypatch.setattr(generation_owner, "_remove_directory_contents_at", substitute_root)

    with pytest.raises(ValueError, match="ORCA execution snapshot generation"):
        binding.cleanup_unowned_orca_execution_snapshot(job_dir, snapshot)

    assert substituted
    assert sentinel.read_text(encoding="utf-8") == "must survive"
    assert execution_generation.is_symlink()
    assert moved_generation.is_dir()


@pytest.mark.parametrize(
    "geometry_block",
    [
        "* int 0 1\nH 0 0 0\n*\n",
        "* internal 0 1\nH 0 0 0\n*\n",
        "* gzmtfile 0 1 geometry.gzmt\n",
        "%coords\n  CTyp xyz\n  Charge 0\n  Mult 1\n  coords\n    H 0 0 0\n  end\nend\n",
        "# hidden # % coords\n  CTyp xyz\nend\n",
        "%compound\nend\n",
        "%compound_file payload.inp\n",
        "Compound payload.inp\n",
        "! Compound\n",
        "* xyzfile 0 1\n",
    ],
)
def test_orca_execution_snapshot_rejects_unbounded_geometry_formats(
    tmp_path: Path,
    geometry_block: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text("! Freq\n" + geometry_block, encoding="utf-8")
    executable = write_fake_orca(tmp_path / "orca")

    with pytest.raises(ValueError, match="unsupported|invalid"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 2, "max_memory_gb": 4},
            orca_executable=executable,
        )


@pytest.mark.parametrize(
    ("geometry_block", "message"),
    [
        ("* xyz 0 1\nH 0 0 0\n", "unterminated"),
        ("* xyzfile 0 1 input.xyz\n*\n", "unexpected"),
    ],
)
def test_orca_execution_snapshot_rejects_malformed_xyz_terminators(
    tmp_path: Path,
    geometry_block: str,
    message: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "input.xyz").write_text("1\ninput\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text("! SP\n" + geometry_block, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(job_dir / "input.xyz"),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


def test_orca_execution_snapshot_rejects_multiple_geometry_blocks(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        "! SP\n* xyz 0 1\nH 0 0 0\n*\n$new_job\n* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )
    executable = write_fake_orca(tmp_path / "orca")

    with pytest.raises(ValueError, match="multiple"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 2, "max_memory_gb": 4},
            orca_executable=executable,
        )


@pytest.mark.parametrize(
    "directives",
    [
        "%maxcore 1000\n# hidden # %maxcore 999999",
        "%pal nprocs 4 end\n# hidden # %pal nprocs 999 end",
        "%pal nprocs 4 nprocs 999 end",
        "! PAL4 PAL999",
        "%pal nprocs 4 end\n! PAL999",
        '%moinp "first.gbw"\n# hidden # %moinp "second.gbw"',
        '%moinp "first.gbw"\n%scf Guess MORead MOInp "second.gbw" end',
        '%scf MOInp "first.gbw" MOInp "second.gbw" end',
        '%scf\n  MOInp "first.gbw"\n  moinp = "second.gbw"\nend',
    ],
)
def test_orca_execution_snapshot_rejects_ambiguous_duplicate_directives(
    tmp_path: Path,
    directives: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        f"! SP\n{directives}\n* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="ambiguous duplicate"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


def test_orca_execution_snapshot_binds_spaced_percent_moinp(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "guess.gbw").write_bytes(b"checkpoint")
    selected = job_dir / "job.inp"
    selected.write_text(
        '% moinp "guess.gbw"\n! SP\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )
    executable = write_fake_orca(tmp_path / "orca")

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 2, "max_memory_gb": 4},
        orca_executable=executable,
    )

    assert snapshot["dependency_paths"] == [str((job_dir / "guess.gbw").resolve())]
    assert '% moinp "orca_auto_moinp_guess.gbw"' in Path(snapshot["selected_inp"]).read_text(
        encoding="utf-8"
    )
    assert Path(snapshot["materialized_inputs"]["dependency_000000"]["path"]).name == ("guess.gbw")


@pytest.mark.parametrize(
    "moread_directive",
    [
        "! SP MORead",
        "! SP\n%scf Guess MORead end",
        "! SP\n% SCF\n  GUESS   moread\nend",
    ],
)
def test_orca_execution_snapshot_rejects_moread_without_explicit_moinp(
    tmp_path: Path,
    moread_directive: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        f"{moread_directive}\n* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="MORead requires an explicit MOInp"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not any(
        child.is_dir() and is_visible_generation_name(child.name) for child in job_dir.iterdir()
    )


@pytest.mark.parametrize(
    "scf_block",
    [
        '%scf Guess MORead MOInp "guess.gbw" end',
        "% SCF\n  GUESS   moread\n  MOINP = 'guess.gbw'\nEND",
    ],
)
def test_orca_execution_snapshot_binds_scf_block_moinp(
    tmp_path: Path,
    scf_block: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "guess.gbw").write_bytes(b"checkpoint")
    selected = job_dir / "job.inp"
    selected.write_text(
        f"! SP\n{scf_block}\n* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["dependency_paths"] == [str((job_dir / "guess.gbw").resolve())]
    assert Path(snapshot["materialized_inputs"]["dependency_000000"]["path"]).read_bytes() == (
        b"checkpoint"
    )


def test_orca_execution_snapshot_allows_unquoted_progress_input_filenames(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    checkpoint = job_dir / "progress.gbw"
    checkpoint.write_bytes(b"checkpoint")
    geometry = job_dir / "progress.xyz"
    geometry.write_text("1\ninput\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        "%moinp progress.gbw\n! SP\n* xyzfile 0 1 progress.xyz\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str(geometry),
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert set(snapshot["dependency_paths"]) == {
        str(checkpoint.resolve()),
        str(geometry.resolve()),
    }


def test_orca_execution_snapshot_rejects_unsafe_generated_xyzfile_path_and_cleans_up(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    geometry = job_dir / "geometry.xyz bad"
    geometry.write_text("1\ninput\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        '! SP\n* xyzfile 0 1 "geometry.xyz bad"\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Unsafe unquoted ORCA input path"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(geometry.resolve()),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)
    assert not (job_dir / ".orca_auto_orca_executions").exists()
    assert not (job_dir / ".orca_auto_input_snapshots").exists()
    assert not list((job_dir / ".orca_auto_snapshot_intents").glob("*.json"))


def test_orca_execution_snapshot_allows_builtin_gcpmethod(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        '! SP\n%method GCPMETHOD "dft/svp" end\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["dependency_paths"] == []


@pytest.mark.parametrize(
    "directive",
    [
        '%cclib "aux.dat"',
        'orcafffilename "aux.dat"',
        'neb_end_pdbfile "aux.dat"',
        '%eda\n  Frag1_MethodFile "aux.dat"\nend',
        '%qmmm\n  QM2CustomFile "aux.dat"\nend',
        '%method\n  ProgExt "aux.dat"\n  Ext_Params "payload"\nend',
        "! ExtOpt",
        "!ExtOpt",
        "! SP GCP(FILE)",
        '%xtb\n  XTBINPUTSTRING "--input aux.dat"\nend',
        '%basis\n  GTOName "aux.dat"\nend',
        '%basis\n  ReadFragBasis "aux.dat"\nend',
        '%method\n  XTBParamFile "aux.dat"\nend',
        '%method\n  ProgCIS "aux.dat"\nend',
        '%method\n  ProgXTB "aux.dat"\nend',
        '%base "safe_name"',
        '%base "../../escape"',
        '%neb\n  neb_restart_gbwname "../../escape"\nend',
        '%neb\n  restart_gbw_basename "elsewhere"\nend',
    ],
)
def test_orca_execution_snapshot_rejects_unbound_auxiliary_directives(
    tmp_path: Path,
    directive: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "aux.dat").write_text("aux", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        f"! SP\n{directive}\n* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )
    executable = write_fake_orca(tmp_path / "orca")

    with pytest.raises(ValueError, match="Unsupported ORCA auxiliary"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 2, "max_memory_gb": 4},
            orca_executable=executable,
        )


@pytest.mark.parametrize(
    "keyword",
    [
        "GSHessian",
        "ESHessian",
        "TSHessian",
        "ISCISHess",
        "ISCFSHess",
        "ICISHessian",
        "ICFSHess",
        "RRHessName",
    ],
)
def test_scan_orca_file_references_binds_esd_hessian_inputs(keyword: str) -> None:
    lines = ["! B3LYP def2-SVP ESD(FLUOR)", "%esd", f'  {keyword} "S0.hess"', "end"]

    references = input_references.scan_orca_file_references(lines)

    assert [(reference.kind, reference.value) for reference in references] == [
        ("auxiliary", "S0.hess")
    ]
    assert lines[2][references[0].start : references[0].end] == '"S0.hess"'


@pytest.mark.parametrize(
    "directive",
    [
        '%docker\n  Guest "guest.xyz"\nend',
        '%mtr\n  HessName "freq.hess"\nend',
        '%geom\n  InHessName2 "second.hess"\nend',
        '%esd\n  Unknown "/abs/source/S0"\nend',
        '%esd\n  Unknown "../S0"\nend',
        '%esd\n  Unknown "S0.hess "\nend',
    ],
)
def test_scan_orca_file_references_rejects_unrecognized_file_values(directive: str) -> None:
    with pytest.raises(ValueError, match="Unsupported ORCA file reference"):
        input_references.scan_orca_file_references(
            ["! SP", *directive.splitlines(), "* xyz 0 1", "H 0 0 0", "*"]
        )


@pytest.mark.parametrize(
    ("keyword", "kind"),
    [
        ("Product_XYZFile", "neb_geometry"),
        ("NEB_End_XYZFile", "neb_geometry"),
        ("NEB_TS_XYZFile", "neb_geometry"),
        ("NEB_Restart_XYZFile", "auxiliary"),
        ("Restart_ALLXYZFile", "auxiliary"),
    ],
)
def test_neb_xyz_keywords_distinguish_single_geometries_from_restart_paths(
    keyword: str, kind: str
) -> None:
    lines = ["! HF STO-3G NEB-CI", "%neb", f'  {keyword} = "path.xyz"', "end"]

    references = input_references.scan_orca_file_references(lines)

    assert [(reference.kind, reference.value) for reference in references] == [(kind, "path.xyz")]


@pytest.mark.parametrize("value", ['"ts.pdb"', "ts.pdb"])
def test_scan_orca_file_references_rejects_neb_ts_pdbfile(value: str) -> None:
    with pytest.raises(ValueError, match="Unsupported ORCA auxiliary file directive"):
        input_references.scan_orca_file_references(
            ["! HF STO-3G NEB-TS", "%neb", f"  NEB_TS_PDBFile {value}", "end"]
        )


@pytest.mark.parametrize(
    "directive",
    [
        '%cpcm\n  SMDsolvent "water"\nend',
        '%cpcm\n  SMDsolvent "THF"\nend',
        '%cpcm\n  SMDsolvent "1,4-dioxane"\nend',
        '%basis\n  AuxJ "def2/J"\n  AuxC "def2-TZVP/C"\nend',
        '%basis\n  NewGTO Pt "def2-TZVP" end\nend',
    ],
)
def test_scan_orca_file_references_accepts_non_file_strings(directive: str) -> None:
    lines = ["! SP", *directive.splitlines(), "* xyz 0 1", "H 0 0 0", "*"]

    assert input_references.scan_orca_file_references(lines) == []


@pytest.mark.parametrize(
    "directive",
    [
        '%md\n  Dump Position Stride 10 Filename "traj.xyz"\n  Run 100\nend',
        '%md\n  Dump Position Stride 10 filename = "traj.xyz"\nend',
        '%plots\n  Format Gaussian_Cube\n  MO( "orb.cube", 1, 0);\nend',
        '%plots\n  MO("orb.cube",1,0);\n  ElDens( "dens.cube" );\n  SpinDens("spin.cube");\nend',
    ],
)
def test_scan_orca_file_references_accepts_output_file_names(directive: str) -> None:
    lines = ["! SP", *directive.splitlines(), "* xyz 0 1", "H 0 0 0", "*"]

    assert input_references.scan_orca_file_references(lines) == []


@pytest.mark.parametrize(
    "directive",
    [
        '%md\n  Dump Position Stride 10 Filename "/abs/traj.xyz"\nend',
        '%md\n  Dump Position Stride 10 Filename "../traj.xyz"\nend',
        '%md\n  Dump Position Stride 10 Filename "~/traj.xyz"\nend',
        '%md\n  Dump Position Stride 10 Filename "sub/traj.xyz"\nend',
        '%plots\n  MO( "/abs/orb.cube", 1, 0);\nend',
        '%plots\n  MO("/abs/orb.cube",1,0);\nend',
        '%plots\n  ElDens("dens dir/dens.cube");\nend',
    ],
)
def test_scan_orca_file_references_rejects_output_file_paths(directive: str) -> None:
    with pytest.raises(ValueError, match="ORCA output file name must be a plain basename"):
        input_references.scan_orca_file_references(
            ["! SP", *directive.splitlines(), "* xyz 0 1", "H 0 0 0", "*"]
        )


def test_scan_orca_file_references_rejects_filename_outside_md_block() -> None:
    with pytest.raises(ValueError, match="Unsupported ORCA file reference"):
        input_references.scan_orca_file_references(
            ["! SP", "%esd", '  Filename "traj.xyz"', "end", "* xyz 0 1", "H 0 0 0", "*"]
        )


def test_orca_execution_snapshot_binds_esd_hessian_inputs(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "g.xyz").write_text("1\ng\nH 0 0 0\n", encoding="utf-8")
    (job_dir / "S0.hess").write_text("$hessian\nS0\n$end\n", encoding="utf-8")
    (job_dir / "S1.hess").write_text("$hessian\nS1\n$end\n", encoding="utf-8")
    selected = job_dir / "esd.inp"
    selected.write_text(
        "! B3LYP def2-SVP ESD(FLUOR)\n"
        '%esd\n  GSHessian "S0.hess"\n  ESHessian "S1.hess"\nend\n'
        "* xyzfile 0 1 g.xyz\n",
        encoding="utf-8",
    )
    resources = {"max_cores": 1, "max_memory_gb": 1}

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request=resources,
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    execution_dir = Path(snapshot["execution_dir"])
    assert (execution_dir / "S0.hess").read_text(encoding="utf-8") == "$hessian\nS0\n$end\n"
    assert (execution_dir / "S1.hess").read_text(encoding="utf-8") == "$hessian\nS1\n$end\n"
    assert snapshot["dependency_paths"] == [
        str((job_dir / "S0.hess").resolve()),
        str((job_dir / "S1.hess").resolve()),
        str((job_dir / "g.xyz").resolve()),
    ]
    verify_orca_execution_snapshot(
        job_dir,
        snapshot,
        expected_selected_inp=snapshot["selected_inp"],
        expected_source_selected_inp=snapshot["source_selected_inp"],
        expected_selected_input_xyz="",
        expected_resource_request=resources,
    )


@pytest.mark.parametrize("target_name", ["job.inp", "input.xyz", "initial.hess"])
def test_orca_execution_snapshot_ignores_source_mutation_after_submission(
    tmp_path: Path,
    target_name: str,
) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    (job_dir / target_name).write_bytes(b"mutated")

    verified_selected, _executable = _verify(job_dir, selected, snapshot, resources)

    assert verified_selected.read_text(encoding="utf-8") != "mutated"


def test_orca_execution_snapshot_ignores_source_symlink_replacement_after_submission(
    tmp_path: Path,
) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    source_dependency = job_dir / "guess.gbw"
    source_dependency.unlink()
    source_dependency.symlink_to(job_dir / "charges.pc")

    verified_selected, _executable = _verify(job_dir, selected, snapshot, resources)

    assert verified_selected == Path(snapshot["selected_inp"])


def test_orca_execution_snapshot_rejects_private_dependency_mutation(tmp_path: Path) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    private_dependency = Path(snapshot["materialized_inputs"]["dependency_000000"]["path"])
    private_dependency.chmod(0o600)
    private_dependency.write_bytes(b"mutated")

    with pytest.raises(ValueError, match="private dependency"):
        _verify(job_dir, selected, snapshot, resources)


def test_orca_execution_snapshot_rejects_materialized_basename_metadata_tamper(
    tmp_path: Path,
) -> None:

    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    generation = Path(snapshot["execution_dir"])
    tampered = generation / "renamed.pc"
    tampered.write_bytes((job_dir / "charges.pc").read_bytes())
    snapshot["materialized_inputs"]["dependency_000000"] = file_content_identity(tampered)

    with pytest.raises(ValueError, match="does not preserve its source basename"):
        _verify(job_dir, selected, snapshot, resources)

    assert generation.is_dir()


@pytest.mark.parametrize(
    "output_route",
    [
        "! HF STO-3G EnGrad",
        "! HF STO-3G EnergyGrad",
        "! HF STO-3G Opt",
        "! HF STO-3G SloppyOpt",
        "! HF STO-3G CrudeOpt",
        "! HF STO-3G OptH",
        "! HF STO-3G L-OPT",
        "! HF STO-3G L-OPTH",
        "! HF STO-3G QMMMOpt",
        "! HF STO-3G CI-OPT",
        "! HF STO-3G ConicalIntersect-Opt",
        "! HF STO-3G SurfCrossOpt",
        "! HF STO-3G MECP-Opt",
        "! HF STO-3G OptTS",
        "! HF STO-3G OptTS(GMF)",
        "! XTB GOAT",
        "! HF STO-3G Opt",
        "! HF STO-3G IRC",
        "! HF STO-3G NumGrad",
    ],
)
def test_verify_orca_execution_snapshot_rejects_engrad_output_name_tamper(
    tmp_path: Path,
    output_route: str,
) -> None:

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / "external.pc"
    dependency.write_text("0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        '! HF STO-3G SP\n%pointcharges "external.pc"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )
    resources = {"max_cores": 1, "max_memory_gb": 1}
    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request=resources,
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )
    role = "dependency_000000"
    original_private = Path(snapshot["materialized_inputs"][role]["path"])
    reserved_source = job_dir / "job.engrad"
    reserved_private = Path(snapshot["execution_dir"]) / reserved_source.name
    original_private.rename(reserved_private)
    snapshot["dependency_paths"][0] = str(reserved_source.resolve())
    snapshot["source_inputs"][role]["source_path"] = str(reserved_source.resolve())
    snapshot["materialized_inputs"][role] = file_content_identity(reserved_private)
    bound_selected = Path(snapshot["selected_inp"])
    bound_selected.chmod(0o600)
    bound_selected.write_text(
        bound_selected.read_text(encoding="utf-8")
        .replace("! HF STO-3G SP", output_route)
        .replace(dependency.name, reserved_source.name),
        encoding="utf-8",
    )
    bound_selected.chmod(0o400)
    snapshot["bound_selected_identity"] = file_content_identity(bound_selected)

    with pytest.raises(ValueError, match="runtime/output file: job.engrad"):
        verify_orca_execution_snapshot(
            job_dir,
            snapshot,
            expected_selected_inp=snapshot["selected_inp"],
            expected_source_selected_inp=snapshot["source_selected_inp"],
            expected_selected_input_xyz="",
            expected_resource_request=resources,
        )


@pytest.mark.parametrize(
    ("reserved_name", "neb_block"),
    [
        ("job_MEP.allxyz", ""),
        ("job_reactant.xyz", "%neb PreOpt_Ends true end\n"),
    ],
)
def test_verify_orca_execution_snapshot_rejects_neb_output_name_tamper(
    tmp_path: Path,
    reserved_name: str,
    neb_block: str,
) -> None:

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / "external.pc"
    dependency.write_text("0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        '! HF STO-3G SP\n%pointcharges "external.pc"\n* xyz 0 1\nH 0 0 0\n*\n',
        encoding="utf-8",
    )
    resources = {"max_cores": 1, "max_memory_gb": 1}
    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request=resources,
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )
    role = "dependency_000000"
    reserved_source = job_dir / reserved_name
    reserved_private = Path(snapshot["execution_dir"]) / reserved_source.name
    Path(snapshot["materialized_inputs"][role]["path"]).rename(reserved_private)
    snapshot["dependency_paths"][0] = str(reserved_source.resolve())
    snapshot["source_inputs"][role]["source_path"] = str(reserved_source.resolve())
    snapshot["materialized_inputs"][role] = file_content_identity(reserved_private)
    bound_selected = Path(snapshot["selected_inp"])
    bound_selected.chmod(0o600)
    bound_selected.write_text(
        bound_selected.read_text(encoding="utf-8")
        .replace("! HF STO-3G SP\n", f"! HF STO-3G NEB-TS\n{neb_block}")
        .replace(dependency.name, reserved_source.name),
        encoding="utf-8",
    )
    bound_selected.chmod(0o400)
    snapshot["bound_selected_identity"] = file_content_identity(bound_selected)

    with pytest.raises(ValueError, match=f"runtime/output file: {re.escape(reserved_name)}"):
        verify_orca_execution_snapshot(
            job_dir,
            snapshot,
            expected_selected_inp=snapshot["selected_inp"],
            expected_source_selected_inp=snapshot["source_selected_inp"],
            expected_selected_input_xyz="",
            expected_resource_request=resources,
        )


def test_verify_orca_execution_snapshot_rejects_distinct_sources_with_same_basename(
    tmp_path: Path,
) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    conflicting_source = job_dir / "nested" / "charges.pc"
    snapshot["dependency_paths"][1] = str(conflicting_source.resolve())
    snapshot["source_inputs"]["dependency_000001"]["source_path"] = str(
        conflicting_source.resolve()
    )

    with pytest.raises(ValueError) as exc_info:
        _verify(job_dir, selected, snapshot, resources)

    message = str(exc_info.value)
    assert "different source paths use the same basename" in message
    assert "charges.pc" in message
    assert "nested/charges.pc" in message


def test_verify_orca_execution_snapshot_rejects_duplicate_canonical_dependency_roles(
    tmp_path: Path,
) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    snapshot["dependency_paths"][1] = snapshot["dependency_paths"][0]
    snapshot["source_inputs"]["dependency_000001"] = {
        **snapshot["source_inputs"]["dependency_000000"],
        "role": "dependency_000001",
    }
    snapshot["materialized_inputs"]["dependency_000001"] = dict(
        snapshot["materialized_inputs"]["dependency_000000"]
    )

    with pytest.raises(ValueError, match="duplicate dependency source paths"):
        _verify(job_dir, selected, snapshot, resources)


def test_verify_orca_execution_snapshot_rejects_dependency_role_permutation(
    tmp_path: Path,
) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    snapshot["dependency_paths"][0], snapshot["dependency_paths"][1] = (
        snapshot["dependency_paths"][1],
        snapshot["dependency_paths"][0],
    )
    first_source = snapshot["source_inputs"]["dependency_000000"]
    second_source = snapshot["source_inputs"]["dependency_000001"]
    snapshot["source_inputs"]["dependency_000000"] = {
        **second_source,
        "role": "dependency_000000",
    }
    snapshot["source_inputs"]["dependency_000001"] = {
        **first_source,
        "role": "dependency_000001",
    }
    first_materialized = snapshot["materialized_inputs"]["dependency_000000"]
    second_materialized = snapshot["materialized_inputs"]["dependency_000001"]
    snapshot["materialized_inputs"]["dependency_000000"] = second_materialized
    snapshot["materialized_inputs"]["dependency_000001"] = first_materialized

    with pytest.raises(ValueError, match="canonical source path order"):
        _verify(job_dir, selected, snapshot, resources)


def test_verify_orca_execution_snapshot_rejects_selected_source_metadata_substitution(
    tmp_path: Path,
) -> None:
    job_dir, _selected, snapshot, resources = _snapshot(tmp_path)
    original_source = snapshot["source_selected_inp"]
    substituted_source = str((job_dir / "nested" / Path(original_source).name).resolve())
    snapshot["source_selected_inp"] = substituted_source
    snapshot["source_inputs"]["selected_source"]["source_path"] = substituted_source

    with pytest.raises(ValueError, match="does not match its queue metadata"):
        verify_orca_execution_snapshot(
            job_dir,
            snapshot,
            expected_selected_inp=snapshot["selected_inp"],
            expected_source_selected_inp=original_source,
            expected_selected_input_xyz=str((job_dir / "input.xyz").resolve()),
            expected_resource_request=resources,
        )


def test_verify_orca_execution_snapshot_rejects_selected_input_as_dependency(
    tmp_path: Path,
) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    omitted_private = Path(snapshot["materialized_inputs"]["dependency_000001"]["path"])
    snapshot["dependency_paths"][1] = snapshot["source_selected_inp"]
    snapshot["source_inputs"]["dependency_000001"] = {
        **snapshot["source_inputs"]["selected_source"],
        "role": "dependency_000001",
    }
    snapshot["materialized_inputs"]["dependency_000001"] = dict(snapshot["bound_selected_identity"])
    omitted_private.chmod(0o600)
    omitted_private.write_bytes(b"tampered but no longer listed")

    with pytest.raises(ValueError, match="lists its selected input as a dependency"):
        _verify(job_dir, selected, snapshot, resources)


def test_verify_orca_execution_snapshot_rejects_dependency_role_substitution(
    tmp_path: Path,
) -> None:

    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    role = "dependency_000001"
    original_private = Path(snapshot["materialized_inputs"][role]["path"])
    replacement_source = job_dir / "replacement.gbw"
    replacement_private = Path(snapshot["execution_dir"]) / replacement_source.name
    replacement_private.write_bytes(original_private.read_bytes())
    snapshot["dependency_paths"][1] = str(replacement_source.resolve())
    snapshot["source_inputs"][role]["source_path"] = str(replacement_source.resolve())
    snapshot["materialized_inputs"][role] = file_content_identity(replacement_private)

    with pytest.raises(ValueError, match="bound input references do not match"):
        _verify(job_dir, selected, snapshot, resources)


def test_orca_execution_snapshot_rejects_executable_replacement(tmp_path: Path) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    write_fake_orca(tmp_path / "orca", "#!/bin/sh\nexit 1\n")

    with pytest.raises(ValueError, match="executable no longer matches"):
        _verify(job_dir, selected, snapshot, resources)


def test_orca_execution_snapshot_rejects_cross_field_tamper(tmp_path: Path) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    snapshot["resource_request"] = {"max_cores": 8, "max_memory_gb": 4}

    with pytest.raises(ValueError, match="resource request"):
        _verify(job_dir, selected, snapshot, resources)


def test_orca_execution_snapshot_rejects_referenced_path_escape(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    outside = tmp_path / "outside.xyz"
    outside.write_text("1\noutside\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text("! SP\n* xyzfile 0 1 ../outside.xyz\n", encoding="utf-8")

    with pytest.raises(ValueError, match="stay inside its root"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(outside),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


def test_orca_execution_snapshot_rejects_selected_input_symlink(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    source = job_dir / "source.inp"
    source.write_text("! SP\n* xyz 0 1\nH 0 0 0\n*\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.symlink_to(source.name)

    with pytest.raises(ValueError, match="must not be a symlink"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


def test_orca_execution_snapshot_caps_external_reference_count(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "input.xyz").write_text("1\ninput\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(
        "! SP\n"
        + "\n".join(
            f'%pointcharges "input.xyz" # {index}'
            for index in range(input_references.MAX_ORCA_INPUT_REFERENCES + 1)
        )
        + "\n* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="external file references"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


def test_orca_execution_snapshot_checks_aggregate_budget_before_dependency_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orca_auto.orca.execution_binding import _capture

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / "input.xyz"
    dependency.write_text("1\ninput\nH 0 0 0\n", encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text("! SP\n* xyzfile 0 1 input.xyz\n", encoding="utf-8")
    monkeypatch.setattr(
        _capture,
        "MAX_ORCA_AGGREGATE_SNAPSHOT_BYTES",
        selected.stat().st_size + dependency.stat().st_size - 1,
    )

    with pytest.raises(ValueError, match="aggregate snapshot size"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(dependency),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)
    assert not (job_dir / ".orca_auto_orca_executions").exists()
    assert not (job_dir / ".orca_auto_input_snapshots").exists()
    assert not list((job_dir / ".orca_auto_snapshot_intents").glob("*.json"))


def test_orca_execution_snapshot_rejects_oversized_dependency_before_copy(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    dependency = job_dir / "large.gbw"
    with dependency.open("wb") as handle:
        handle.truncate(MAX_INPUT_SNAPSHOT_BYTES + 1)
    selected = job_dir / "job.inp"
    selected.write_text('! SP MORead\n%moinp "large.gbw"\n* xyz 0 1\nH 0 0 0\n*\n')

    with pytest.raises(ValueError, match="exceeds"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    assert not _visible_generations(job_dir)
    assert not (job_dir / ".orca_auto_orca_executions").exists()
    assert not (job_dir / ".orca_auto_input_snapshots").exists()
    assert not list((job_dir / ".orca_auto_snapshot_intents").glob("*.json"))


def test_orca_execution_snapshot_rejects_inline_geometry_above_atom_cap(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        "! SP\n* xyz 0 1\n" + "H 0 0 0\n" * (MAX_ADMISSION_ATOMS + 1) + "*\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="server atom-count limit"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


def test_orca_execution_snapshot_rejects_xyzfile_geometry_above_atom_cap(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "input.xyz").write_text(
        f"{MAX_ADMISSION_ATOMS + 1}\ninput\n",
        encoding="utf-8",
    )
    selected = job_dir / "job.inp"
    selected.write_text("! SP\n* xyzfile 0 1 input.xyz\n", encoding="utf-8")

    with pytest.raises(ValueError, match="server atom-count limit"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(job_dir / "input.xyz"),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


@pytest.mark.parametrize(
    "neb_key", ["Product", "TS", "Product_XYZFile", "NEB_End_XYZFile", "NEB_TS_XYZFile"]
)
def test_orca_execution_snapshot_rejects_neb_geometry_above_atom_cap(
    tmp_path: Path,
    neb_key: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "input.xyz").write_text("1\nreactant\nH 0 0 0\n", encoding="utf-8")
    (job_dir / "oversized.xyz").write_text(
        f"{MAX_ADMISSION_ATOMS + 1}\noversized\n",
        encoding="utf-8",
    )
    selected = job_dir / "job.inp"
    selected.write_text(
        f'! NEB-TS\n%neb\n  {neb_key} "oversized.xyz"\nend\n* xyzfile 0 1 input.xyz\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="server atom-count limit"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(job_dir / "input.xyz"),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


@pytest.mark.parametrize("route_line", ["! Freq", "# hidden # ! Freq"])
def test_orca_frequency_snapshot_uses_stricter_hessian_atom_cap(
    tmp_path: Path,
    route_line: str,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    atom_count = MAX_HESSIAN_ADMISSION_ATOMS + 1
    (job_dir / "input.xyz").write_text(
        f"{atom_count}\ninput\n" + "H 0 0 0\n" * atom_count,
        encoding="utf-8",
    )
    selected = job_dir / "job.inp"
    selected.write_text(f"{route_line}\n* xyzfile 0 1 input.xyz\n", encoding="utf-8")

    with pytest.raises(ValueError, match="server atom-count limit"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(job_dir / "input.xyz"),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


def test_orca_frequency_snapshot_ignores_comment_lines_inside_inline_geometry(
    tmp_path: Path,
) -> None:
    # A comment-only line inside ``* xyz ... *`` is not an atom: with exactly
    # MAX_HESSIAN_ADMISSION_ATOMS real rows the Hessian limit must not fire
    # because of the comment (it did when the raw-line counter was used), and
    # the trailing comment on a real row must not break it either.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    atom_rows = ["H 0 0 0"] * (MAX_HESSIAN_ADMISSION_ATOMS - 1) + ["H 0 0 0.74 # last"]
    selected.write_text(
        "! Freq\n* xyz 0 1 # neutral\n# fragment A\n"
        + "\n".join(atom_rows)
        + "\n  # fragment B #\n* # done\n",
        encoding="utf-8",
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["source_selected_inp"] == str(selected.resolve())
    assert (
        _inline_geometry_atom_count(parse_input(selected.read_text(encoding="utf-8").splitlines()))
        == MAX_HESSIAN_ADMISSION_ATOMS
    )


def test_orca_frequency_snapshot_rejects_inline_geometry_above_hessian_atom_cap(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        "! Freq\n* xyz 0 1\n" + "H 0 0 0\n" * (MAX_HESSIAN_ADMISSION_ATOMS + 1) + "*\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Hessian atom-count limit"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )


# Every spelling of an explicit frequency request: completion requires frequency
# evidence for each one, so admission must apply the Hessian limits to each one.
_FREQUENCY_REQUESTS = [
    "! HF STO-3G Freq",
    "! HF STO-3G NumFreq",
    "! HF STO-3G\n! AnFreq",
    "! HF STO-3G\n%freq AnFreq true end",
    "! HF STO-3G\n%freq NumFreq true end",
    "! HF STO-3G\n%freq\n  AnFreq false\n  AnFreq true\nend",
]
_NON_FREQUENCY_REQUESTS = [
    "! HF STO-3G",
    "! HF STO-3G\n%freq AnFreq false end",
    "! HF STO-3G\n%freq AnFreq true AnFreq false end",
    "! HF STO-3G\n# %freq AnFreq true end",
    '! HF STO-3G\n%freq AnFreq "true" end',
    "! HF STO-3G # Freq",
]


@pytest.mark.parametrize(
    ("request_text", "requested"),
    [(text, True) for text in _FREQUENCY_REQUESTS]
    + [(text, False) for text in _NON_FREQUENCY_REQUESTS],
)
def test_hessian_admission_reads_frequency_requests_like_completion(
    tmp_path: Path, request_text: str, requested: bool
) -> None:
    inp = tmp_path / "job.inp"
    inp.write_text(request_text + "\n* xyz 0 1\nH 0 0 0\n*\n", encoding="utf-8")
    lines = inp.read_text(encoding="utf-8").splitlines()

    assert route_facts(inp).requests_frequency is requested
    assert _route_outputs(lines).hessian_requested is requested


def _inline_hydrogen_input(request_text: str, atom_count: int) -> str:
    return request_text + "\n* xyz 0 1\n" + "H 0 0 0\n" * atom_count + "*\n"


@pytest.mark.parametrize("request_text", _FREQUENCY_REQUESTS)
def test_frequency_request_spellings_reject_inline_geometry_above_hessian_cap(
    tmp_path: Path, request_text: str
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        _inline_hydrogen_input(request_text, MAX_HESSIAN_ADMISSION_ATOMS + 1), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="Hessian atom-count limit"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )
    assert not _visible_generations(job_dir)


@pytest.mark.parametrize("request_text", _FREQUENCY_REQUESTS)
def test_frequency_request_spellings_admit_inline_geometry_at_hessian_cap(
    tmp_path: Path, request_text: str
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        _inline_hydrogen_input(request_text, MAX_HESSIAN_ADMISSION_ATOMS), encoding="utf-8"
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["source_selected_inp"] == str(selected.resolve())


@pytest.mark.parametrize("request_text", _NON_FREQUENCY_REQUESTS[1:])
def test_inactive_frequency_switches_keep_general_atom_cap(
    tmp_path: Path, request_text: str
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "job.inp"
    selected.write_text(
        _inline_hydrogen_input(request_text, MAX_HESSIAN_ADMISSION_ATOMS + 1), encoding="utf-8"
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["source_selected_inp"] == str(selected.resolve())


@pytest.mark.parametrize(
    ("request_text", "atom_count", "admitted"),
    [
        ("! HF STO-3G\n%freq AnFreq true end", MAX_HESSIAN_ADMISSION_ATOMS, True),
        ("! HF STO-3G\n%freq AnFreq true end", MAX_HESSIAN_ADMISSION_ATOMS + 1, False),
        ("! HF STO-3G\n%freq NumFreq true end", MAX_HESSIAN_ADMISSION_ATOMS + 1, False),
        ("! HF STO-3G\n%freq AnFreq false end", MAX_HESSIAN_ADMISSION_ATOMS + 1, True),
    ],
)
def test_frequency_block_request_applies_hessian_cap_to_external_xyz(
    tmp_path: Path, request_text: str, atom_count: int, admitted: bool
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    geometry = job_dir / "input.xyz"
    geometry.write_text(f"{atom_count}\ninput\n" + "H 0 0 0\n" * atom_count, encoding="utf-8")
    selected = job_dir / "job.inp"
    selected.write_text(f"{request_text}\n* xyzfile 0 1 input.xyz\n", encoding="utf-8")

    def build() -> dict[str, Any]:
        return build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(geometry),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )

    if admitted:
        assert build()["source_selected_inp"] == str(selected.resolve())
    else:
        with pytest.raises(
            ValueError, match=f"server atom-count limit of {MAX_HESSIAN_ADMISSION_ATOMS}"
        ):
            build()


def test_frequency_block_request_reserves_same_stem_hessian(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "h2.hess").write_text("$hessian\n1\n1.0\n$end\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(
        '! HF STO-3G\n%freq AnFreq true end\n%geom InHessName "h2.hess" end\n'
        "* xyz 0 1\nH 0 0 0\n*\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="runtime/output file: h2.hess"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )
    assert not _visible_generations(job_dir)


@pytest.mark.parametrize(
    "method_block",
    [
        "%method RunTyp Opt end",
        "%method\n  RunTyp = Geom\nend",
        "%method RunTyp Geometry end",
        "%METHOD runtyp geometryopt END",
        "%method RunTyp MD end",
        "%method RunTyp Scan end",
        '%method RunTyp "SP" end',
        "%method RunTyp end",
        "%method RunTyp SP RunTyp Opt end",
        "%method RunTyp Opt",
    ],
)
def test_unsupported_method_run_type_rejected_before_generation_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method_block: str
) -> None:
    # Admitted, these would be verified as a single point (no optimization
    # convergence evidence) and their mutable same-stem XYZ bound as immutable.
    from orca_auto.orca.execution_binding import _build

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "calc.xyz").write_text("2\nh2\nH 0 0 0\nH 0 0 0.74\n", encoding="utf-8")
    selected = job_dir / "calc.inp"
    selected.write_text(f"! HF STO-3G\n{method_block}\n* xyzfile 0 1 calc.xyz\n", encoding="utf-8")

    def unexpected_reservation(*args: object, **kwargs: object) -> None:
        raise AssertionError("Unsupported RunTyp reached generation reservation")

    monkeypatch.setattr(_build, "_reserve_execution_generation", unexpected_reservation)
    with pytest.raises(ValueError, match="%method RunTyp"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz=str(job_dir / "calc.xyz"),
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=tmp_path / "never-executed",
        )
    assert sorted(path.name for path in job_dir.iterdir()) == ["calc.inp", "calc.xyz"]


_HEADER_COMMENT_FORMS = {
    "plain": "{header}",
    "trailing": "{header} # singlet",
    "leading": "# geometry # {header}",
    "inner": "{inner}",
}


def _geometry_header(kind: str, form: str) -> str:
    header = "* xyz 0 1" if kind == "xyz" else "* xyzfile 0 1 h2.xyz"
    inner = "* xyz 0 # singlet # 1" if kind == "xyz" else "* xyzfile 0 # singlet # 1 h2.xyz"
    return _HEADER_COMMENT_FORMS[form].format(header=header, inner=inner)


def _build_with_header(tmp_path: Path, header: str) -> dict[str, Any]:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "h2.xyz").write_text("2\nh2\nH 0 0 0\nH 0 0 0.74\n", encoding="utf-8")
    selected = job_dir / "calc.inp"
    body = "" if "xyzfile" in header else "H 0 0 0\nH 0 0 0.74\n*\n"
    selected.write_text(f"! HF STO-3G\n{header}\n{body}", encoding="utf-8")
    xyzfile = "xyzfile" in header
    return build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz=str(job_dir / "h2.xyz") if xyzfile else "",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )


@pytest.mark.parametrize("form", sorted(_HEADER_COMMENT_FORMS))
@pytest.mark.parametrize("kind", ["xyz", "xyzfile"])
def test_geometry_header_comments_are_read_like_the_geometry_reader(
    tmp_path: Path, kind: str, form: str
) -> None:
    # The shared geometry reader accepts closed comments before, inside and
    # after a header; submission must not refuse what the binding then reads.
    header = _geometry_header(kind, form)
    block = input_blocks.find_geometry_block([header, "H 0 0 0", "*"])
    assert block is not None and block.kind == kind

    snapshot = _build_with_header(tmp_path, header)

    assert snapshot["selected_inp"]


@pytest.mark.parametrize(
    "header",
    ['* "xyz" 0 1', '* xyz "0" 1', '* xyz 0 "1"', '* xyzfile 0 "1" h2.xyz', '"*" xyz 0 1'],
)
def test_quoted_geometry_header_fields_stay_refused(tmp_path: Path, header: str) -> None:
    with pytest.raises(ValueError, match="geometry"):
        _build_with_header(tmp_path, header)


def test_a_quoted_xyzfile_path_stays_accepted(tmp_path: Path) -> None:
    assert _build_with_header(tmp_path, '* xyzfile 0 1 "h2.xyz"')["selected_inp"]


def _build_inline_h2(tmp_path: Path, settings: str) -> dict[str, Any]:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "h2.inp"
    selected.write_text(f"{settings}\n* xyz 0 1\nH 0 0 0\nH 0 0 0.74\n*\n", encoding="utf-8")
    return build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )


@pytest.mark.parametrize(
    "settings",
    [
        "! HF STO-3G Opt Freq\n%geom TS_search EF end",
        "! HF STO-3G Opt Freq\n%geom\n  TS_search = EF\nend",
        "%geom ts_search ef end\n! HF STO-3G Opt Freq",
        "! HF STO-3G Opt\n%geom TS_search end",
        "! HF STO-3G TightOpt\n%geom MaxIter 50 TS_search EF end",
        "! HF STO-3G\n! COpt Freq\n%geom TS_search EF end",
    ],
)
def test_ts_search_block_on_a_non_ts_optimization_route_is_rejected(
    tmp_path: Path, settings: str
) -> None:
    # Admitted, ``! Opt`` + TS_search would be verified as a minimum: an output
    # with zero imaginary modes completes with stationary_point "minimum".
    with pytest.raises(ValueError, match="TS_search on a non-TS optimization route"):
        _build_inline_h2(tmp_path, settings)


@pytest.mark.parametrize(
    "settings",
    [
        "! HF STO-3G OptTS Freq\n%geom TS_search EF end",
        "%geom TS_search EF end\n! HF STO-3G OptTS Freq",
        "! HF STO-3G Opt Freq\n%geom # TS_search EF # end",
        '! HF STO-3G Opt Freq\n%geom "TS_search" EF end',
        "! HF STO-3G Opt Freq\n%geom MaxIter 50 end TS_search EF",
        "! HF STO-3G Opt Freq\n%method TS_search EF end",
        # Nothing optimizes: completion expects a single point either way, and
        # the queue Detail records the block operation as before.
        "! HF STO-3G Freq\n%geom TS_search EF end",
        "! HF STO-3G\n%geom TS_search end",
    ],
)
def test_ts_search_with_a_ts_route_or_inactive_is_admitted(tmp_path: Path, settings: str) -> None:
    assert _build_inline_h2(tmp_path, settings)["selected_inp"]


@pytest.mark.parametrize(
    ("settings", "route_operation"),
    [
        ("! HF STO-3G Opt\n%method RunTyp Energy end", "optimization"),
        ("%method RunTyp Energy end\n! HF STO-3G Opt", "optimization"),
        ("! HF STO-3G\n%method RunTyp SP end\n! TightOpt", "optimization"),
        ("! HF STO-3G Opt\n%method RunTyp Gradient end", "optimization"),
        ("! HF STO-3G OptTS Freq\n%method RunTyp Energy end", "TS search"),
        ("! HF STO-3G IRC\n%method RunTyp SP end", "IRC"),
        ("! HF STO-3G Opt\n%method RunTyp SP RunTyp Energy end", "optimization"),
    ],
)
def test_method_run_type_overriding_the_route_operation_is_rejected(
    tmp_path: Path, settings: str, route_operation: str
) -> None:
    # Admitted, ``! Opt`` + ``RunTyp Energy`` would require optimization
    # evidence that ORCA's single point never prints.
    with pytest.raises(ValueError, match=f"overrides the route's {route_operation}"):
        _build_inline_h2(tmp_path, settings)


@pytest.mark.parametrize(
    "settings",
    [
        "! HF STO-3G\n%method RunTyp Energy end",
        "! HF STO-3G SP\n%method RunTyp SP end",
        "! HF STO-3G Freq\n%method RunTyp Energy end",
        "%method RunTyp Gradient end\n! HF STO-3G",
        "! HF STO-3G Opt\n%method # RunTyp Energy # end",
        '! HF STO-3G Opt\n%method "RunTyp" Energy end',
        "! HF STO-3G Opt\n%scf RunTyp Energy end",
    ],
)
def test_method_run_type_agreeing_with_the_route_is_admitted(tmp_path: Path, settings: str) -> None:
    assert _build_inline_h2(tmp_path, settings)["selected_inp"]


@pytest.mark.parametrize(
    "method_block",
    [
        "%method RunTyp Energy end",
        "%method RunTyp = SP end",
        "%method RunTyp Gradient end",
        "%method RunTyp NumGrad end",
        "%method # RunTyp Opt # end",
        '%method "RunTyp" Opt end',
        "%method end RunTyp Opt",
        "%scf RunTyp Opt end",
    ],
)
def test_single_point_method_run_types_and_inactive_keys_are_admitted(
    tmp_path: Path, method_block: str
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "h2.inp"
    selected.write_text(
        f"! HF STO-3G\n{method_block}\n* xyz 0 1\nH 0 0 0\nH 0 0 0.74\n*\n", encoding="utf-8"
    )

    snapshot = build_submitted_snapshot(
        job_dir,
        selected,
        selected_input_xyz="",
        resource_request={"max_cores": 1, "max_memory_gb": 1},
        orca_executable=write_fake_orca(tmp_path / "orca"),
    )

    assert snapshot["source_selected_inp"] == str(selected.resolve())


@pytest.mark.parametrize(
    ("method_block", "engrad_is_output"),
    [
        ("%method RunTyp Gradient end", True),
        ("%method RunTyp EnGrad end", True),
        ("%method RunTyp = energygrad end", True),
        ("%method RunTyp NumGrad end", True),
        ("%method RunTyp SP end", False),
        ('%method RunTyp "Gradient" end', False),
        ("%method # RunTyp Gradient # end", False),
    ],
)
def test_gradient_method_run_type_writes_engrad(method_block: str, engrad_is_output: bool) -> None:
    lines = f"! HF STO-3G\n{method_block}\n* xyz 0 1\nH 0 0 0\n*\n".splitlines()

    assert _route_outputs(lines).engrad_is_output is engrad_is_output


def test_gradient_method_run_type_reserves_same_stem_engrad(tmp_path: Path) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "h2.engrad").write_text("# synthetic gradient\n", encoding="utf-8")
    selected = job_dir / "h2.inp"
    selected.write_text(
        '! HF STO-3G\n%method RunTyp Gradient end\n%geom InHessName "h2.engrad" end\n'
        "* xyz 0 1\nH 0 0 0\nH 0 0 0.74\n*\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="runtime/output file: h2.engrad"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=write_fake_orca(tmp_path / "orca"),
        )
    assert not _visible_generations(job_dir)


@pytest.mark.parametrize("route", ["! ScanTS", "! HF\n! scants Freq", "! HF # note # SCANTS"])
def test_removed_route_rejected_before_generation_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    from orca_auto.orca.execution_binding import _build

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    selected = job_dir / "calc.inp"
    selected.write_text(route + "\n* xyz 0 1\nH 0 0 0\nH 0 0 0.74\n*\n")
    original = selected.read_bytes()

    def unexpected_reservation(*args: object, **kwargs: object) -> None:
        raise AssertionError("Unsupported route reached generation reservation")

    monkeypatch.setattr(_build, "_reserve_execution_generation", unexpected_reservation)
    with pytest.raises(ValueError, match="unsupported.*ScanTS"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request={"max_cores": 1, "max_memory_gb": 1},
            orca_executable=tmp_path / "never-executed",
        )
    assert selected.read_bytes() == original
    assert list(job_dir.iterdir()) == [selected]


@pytest.mark.parametrize("retired_version", [1, 2])
def test_retired_snapshot_is_never_executable(tmp_path: Path, retired_version: int) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    snapshot["version"] = retired_version
    with pytest.raises(ValueError, match="snapshot"):
        _verify(job_dir, selected, snapshot, resources)
    before = _visible_generations(job_dir)
    with pytest.raises(ValueError, match="current execution snapshot"):
        build_submitted_snapshot(
            job_dir,
            selected,
            selected_input_xyz="",
            resource_request=resources,
            orca_executable=tmp_path / "orca",
            recovery_from=snapshot,
        )
    assert _visible_generations(job_dir) == before


def test_new_snapshot_rejects_retired_policy_field(tmp_path: Path) -> None:
    job_dir, selected, snapshot, resources = _snapshot(tmp_path)
    assert "max_retries" not in snapshot
    snapshot["max_retries"] = 0
    with pytest.raises(ValueError, match="snapshot"):
        _verify(job_dir, selected, snapshot, resources)
