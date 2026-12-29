from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from orca_auto.core.paths import (
    iter_production_runs_artifacts,
    should_exclude_from_production_runs_scan,
)
from orca_auto.orca.run_dir_guard import validate_production_run_dir_target


def test_normal_runs_path_symlink_escape_fails_closed(tmp_path: Path) -> None:
    production_root = tmp_path / "runs"
    production_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    escaping_alias = production_root / "escaping-job"
    escaping_alias.symlink_to(outside, target_is_directory=True)

    assert should_exclude_from_production_runs_scan(escaping_alias, production_root) is True


def test_symlink_loop_fails_closed(tmp_path: Path) -> None:
    production_root = tmp_path / "runs"
    production_root.mkdir()
    looping_alias = production_root / "loop"
    looping_alias.symlink_to(looping_alias, target_is_directory=True)

    assert should_exclude_from_production_runs_scan(looping_alias, production_root) is True


def test_visible_execution_generation_is_not_indexed_as_a_second_job(tmp_path: Path) -> None:
    production_root = tmp_path / "runs"
    job_dir = production_root / "TS8(NEB-TS)"
    generation_dir = job_dir / "20260714-224054-959479f2"
    generation_dir.mkdir(parents=True)
    public_state = job_dir / "job_state.json"
    generation_state = generation_dir / "job_state.json"
    public_state.write_text("{}", encoding="utf-8")
    generation_state.write_text("{}", encoding="utf-8")

    assert should_exclude_from_production_runs_scan(generation_state, production_root) is True
    assert list(iter_production_runs_artifacts(production_root, "job_state.json")) == [public_state]
    with pytest.raises(ValueError, match="public parent job directory"):
        validate_production_run_dir_target(generation_dir, production_root)


def test_scan_never_enters_reserved_generations_or_directory_links(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    generation = "20260714-224054-959479f2"
    job = root / "group" / "job"
    similar = job / f"{generation}-extra"
    outside = tmp_path / "outside"
    for directory in (root / generation, job / generation, similar, outside):
        directory.mkdir(parents=True)
        (directory / "job_state.json").touch()
    (root / "alias").symlink_to(outside, target_is_directory=True)
    (job / "link").symlink_to(outside, target_is_directory=True)
    (root / "job_state.json").touch()

    with patch("os.scandir", wraps=os.scandir) as scan:
        found = list(iter_production_runs_artifacts(root, "job_state.json"))

    assert found == [root / "job_state.json", similar / "job_state.json"]
    visited = {Path(call.args[0]) for call in scan.call_args_list}
    assert visited - {root} == {root / "group", job, similar}


@pytest.mark.parametrize("filename", ["job_state.json", "*.json"])
def test_scan_filters_artifact_links_by_resolved_target(tmp_path: Path, filename: str) -> None:
    root = tmp_path / "runs"
    generation = root / "job" / "20260714-224054-959479f2"
    generation.mkdir(parents=True)
    targets = [root / "public", generation / "private", tmp_path / "outside"]
    for index, target in enumerate(targets):
        target.touch()
        directory = root / "group" / str(index)
        directory.mkdir(parents=True)
        (directory / "job_state.json").symlink_to(target)

    assert list(iter_production_runs_artifacts(root, filename)) == [
        root / "group" / "0" / "job_state.json"
    ]


def test_scan_preserves_rglob_order_for_nested_jobs(tmp_path: Path) -> None:
    group = tmp_path / "group"
    for sibling in ("first", "second", "third"):
        job = group / sibling
        nested = job / "nested"
        nested.mkdir(parents=True)
        (job / "job_state.json").touch()
        (nested / "job_state.json").touch()

    assert list(iter_production_runs_artifacts(tmp_path, "job_state.json")) == list(
        group.rglob("job_state.json")
    )
