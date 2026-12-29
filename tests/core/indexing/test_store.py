from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orca_auto.core.indexing import store as indexing_store
from orca_auto.core.indexing.location import JobLocationRecord
from orca_auto.core.indexing.store import (
    JOB_LOCATION_INDEX_FILE_NAME,
    JobLocationIndexCorruptError,
    _normalize_resource_payload,
    _resolve_candidate_path,
    get_job_location,
    list_job_locations,
    merge_job_locations,
    prune_job_locations,
    upsert_job_location,
)
from orca_auto.core.utils import json_artifacts


def _record(
    job_id: str,
    *,
    app_name: str = "app",
    job_type: str = "type",
    status: str = "queued",
    original_run_dir: str = "",
    molecule_key: str = "",
    selected_input_xyz: str = "",
    latest_known_path: str = "",
) -> JobLocationRecord:
    return JobLocationRecord(
        job_id=job_id,
        app_name=app_name,
        job_type=job_type,
        status=status,
        original_run_dir=original_run_dir,
        molecule_key=molecule_key,
        selected_input_xyz=selected_input_xyz,
        latest_known_path=latest_known_path,
    )


def _index_path(root: Path) -> Path:
    return root / JOB_LOCATION_INDEX_FILE_NAME


def test_list_job_locations_missing_index_returns_empty_list(tmp_path: Path) -> None:
    assert list_job_locations(tmp_path) == []
    assert get_job_location(tmp_path, "missing") is None


def test_list_job_locations_invalid_json_raises_corrupt_error(tmp_path: Path) -> None:
    corrupt_text = "{not valid json"
    _index_path(tmp_path).write_text(corrupt_text, encoding="utf-8")

    with pytest.raises(JobLocationIndexCorruptError) as failure:
        list_job_locations(tmp_path)
    assert str(failure.value) == f"Job location index is not valid JSON: {_index_path(tmp_path)}"
    assert isinstance(failure.value.__cause__, json.JSONDecodeError)
    with pytest.raises(JobLocationIndexCorruptError):
        upsert_job_location(tmp_path, _record("job-1"))
    assert _index_path(tmp_path).read_text(encoding="utf-8") == corrupt_text


def test_list_job_locations_non_list_json_raises_corrupt_error(tmp_path: Path) -> None:
    corrupt_text = '{"job_id": "job-1"}'
    _index_path(tmp_path).write_text(corrupt_text, encoding="utf-8")

    with pytest.raises(JobLocationIndexCorruptError) as failure:
        list_job_locations(tmp_path)
    assert (
        str(failure.value)
        == f"Job location index must contain a JSON list: {_index_path(tmp_path)}"
    )
    assert failure.value.__cause__ is None
    with pytest.raises(JobLocationIndexCorruptError):
        upsert_job_location(tmp_path, _record("job-1"))
    assert _index_path(tmp_path).read_text(encoding="utf-8") == corrupt_text


@pytest.mark.parametrize("disappeared", [False, True])
def test_list_job_locations_preserves_read_error_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disappeared: bool
) -> None:
    path = _index_path(tmp_path)
    original_bytes = b'[{"job_id":"job-1"}]'
    path.write_bytes(original_bytes)
    original_stat = path.stat()
    error = FileNotFoundError("index disappeared") if disappeared else OSError("read failed")
    real_read = json_artifacts.read_stable_regular_file_at

    def failing_read(target: Any, **kwargs: Any) -> Any:
        if Path(target) == path:
            raise error
        return real_read(target, **kwargs)

    monkeypatch.setattr(json_artifacts, "read_stable_regular_file_at", failing_read)

    if disappeared:
        assert list_job_locations(tmp_path) == []
    else:
        with pytest.raises(JobLocationIndexCorruptError) as failure:
            list_job_locations(tmp_path)
        assert str(failure.value) == f"Job location index cannot be read: {path}"
        assert failure.value.__cause__ is error
    assert path.read_bytes() == original_bytes
    assert path.stat().st_mtime_ns == original_stat.st_mtime_ns


def test_list_job_locations_preserves_invalid_utf8_error_and_bytes(tmp_path: Path) -> None:
    path = _index_path(tmp_path)
    original_bytes = b"\xff"
    path.write_bytes(original_bytes)
    original_stat = path.stat()

    # A non-UTF-8 index is a corrupt index, like any other unparseable one.
    with pytest.raises(JobLocationIndexCorruptError) as failure:
        list_job_locations(tmp_path)
    assert isinstance(failure.value.__cause__, UnicodeDecodeError)

    assert path.read_bytes() == original_bytes
    assert path.stat().st_mtime_ns == original_stat.st_mtime_ns


def test_list_job_locations_filters_non_records_without_rewriting_index(tmp_path: Path) -> None:
    path = _index_path(tmp_path)
    original_bytes = json.dumps(
        [
            None,
            7,
            "ignored",
            {"job_id": " job-1 ", "molecule_key": None},
            False,
            {"job_id": "job-2", "resource_request": {"cores": "8", "gpu": None}},
        ]
    ).encode("utf-8")
    path.write_bytes(original_bytes)
    original_stat = path.stat()

    records = list_job_locations(tmp_path)

    assert [record.job_id for record in records] == ["job-1", "job-2"]
    assert records[0].molecule_key == "None"
    assert records[1].resource_request == {"cores": 8, "gpu": 0}
    assert path.read_bytes() == original_bytes
    assert path.stat().st_mtime_ns == original_stat.st_mtime_ns


def test_get_job_location_blank_id_returns_none(tmp_path: Path) -> None:
    assert get_job_location(tmp_path, "   ") is None


def test_normalize_resource_payload_handles_non_dict_and_edge_values() -> None:
    assert _normalize_resource_payload(None) == {}
    assert _normalize_resource_payload([]) == {}
    assert _normalize_resource_payload(
        {
            "": 1,
            "   ": 2,
            "gpu": None,
            "threads": "8",
            "nodes": 3.2,
            "cores": True,
            "skip": "not-an-int",
        }
    ) == {
        "gpu": 0,
        "threads": 8,
        "nodes": 3,
        "cores": 1,
        "skip": 0,
    }


@pytest.mark.parametrize("path_text", ["", " \t "])
def test_resolve_candidate_path_blank_text_returns_none(path_text: str) -> None:
    assert _resolve_candidate_path(path_text) is None


def test_resolve_candidate_path_returns_none_when_resolve_raises_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExplodingPath:
        def __init__(self, value: str) -> None:
            self.value = value

        def expanduser(self) -> ExplodingPath:
            return self

        def is_absolute(self) -> bool:
            return True

        def resolve(self) -> Path:
            raise OSError("cannot resolve")

    monkeypatch.setattr(indexing_store, "Path", ExplodingPath)

    assert _resolve_candidate_path("  /tmp/example  ") is None


def test_upsert_and_reload_normalize_the_same_fields(tmp_path: Path) -> None:
    record = replace(
        _record(" job ", status=" completed ", latest_known_path=" /tmp/job "),
        resource_request={" cores ": 8, " ": 1},
        resource_actual={" memory ": 16},
    )
    expected = replace(
        _record("job", status="completed", latest_known_path="/tmp/job"),
        resource_request={"cores": 8},
        resource_actual={"memory": 16},
    )

    assert upsert_job_location(tmp_path, record) == expected
    assert list_job_locations(tmp_path) == [expected]
    assert record.resource_request == {" cores ": 8, " ": 1}


def test_upsert_replaces_existing_record_by_job_id(tmp_path: Path) -> None:
    initial = _record(
        " job-123 ",
        app_name="alpha",
        status="queued",
        original_run_dir=str(tmp_path / "runs" / "first"),
    )
    replacement = _record(
        "job-123",
        app_name="beta",
        job_type="analysis",
        status="complete",
        original_run_dir=str(tmp_path / "runs" / "second"),
        molecule_key="mol-7",
    )

    upsert_job_location(tmp_path, initial)
    result = upsert_job_location(tmp_path, replacement)

    assert result == replacement
    assert get_job_location(tmp_path, "job-123") == replacement
    assert list_job_locations(tmp_path) == [replacement]
    stored = json.loads(_index_path(tmp_path).read_text(encoding="utf-8"))
    assert len(stored) == 1
    assert stored[0]["job_id"] == "job-123"
    assert stored[0]["app_name"] == "beta"


def test_prune_job_locations_dry_run_reports_without_writing(tmp_path: Path) -> None:
    live_dir = tmp_path / "runs" / "live"
    live_dir.mkdir(parents=True)
    live = _record("job-live", status="completed", latest_known_path=str(live_dir))
    gone = _record(
        "job-gone",
        status="running",
        original_run_dir=str(tmp_path / "runs" / "gone"),
        latest_known_path=str(tmp_path / "runs" / "gone" / "20260423-091429-ab9f5aea"),
    )
    pathless = _record("job-pathless", status="queued")
    for record in (live, gone, pathless):
        upsert_job_location(tmp_path, record)
    before = _index_path(tmp_path).read_bytes()

    result = prune_job_locations(tmp_path, apply=False)

    assert result.index_path == str(_index_path(tmp_path))
    assert result.total == 3
    assert result.pruned == (gone,)
    assert result.applied is False
    assert _index_path(tmp_path).read_bytes() == before


def test_prune_job_locations_apply_keeps_any_row_with_a_surviving_path(tmp_path: Path) -> None:
    surviving_xyz = tmp_path / "inputs" / "guess.xyz"
    surviving_xyz.parent.mkdir()
    surviving_xyz.write_text("1\n\nH 0.0 0.0 0.0\n", encoding="utf-8")
    only_xyz = _record(
        "job-xyz",
        status="running",
        original_run_dir=str(tmp_path / "missing"),
        selected_input_xyz=str(surviving_xyz),
    )
    gone = _record("job-gone", original_run_dir=str(tmp_path / "missing" / "run"))
    pathless = _record("job-pathless")
    for record in (only_xyz, gone, pathless):
        upsert_job_location(tmp_path, record)

    result = prune_job_locations(tmp_path, apply=True)

    assert result.pruned == (gone,)
    assert result.applied is True
    assert list_job_locations(tmp_path) == [only_xyz, pathless]


def test_prune_job_locations_keeps_rows_without_an_absolute_path(tmp_path: Path) -> None:
    # A JSON null loads as the text "None" and a relative value depends on the
    # working directory; neither can prove a row stale.
    rows = [
        {
            "job_id": "job-null",
            "app_name": "app",
            "job_type": "type",
            "status": "running",
            "original_run_dir": None,
            "latest_known_path": None,
        },
        {
            "job_id": "job-relative",
            "app_name": "app",
            "job_type": "type",
            "status": "queued",
            "original_run_dir": "runs/relative",
            "latest_known_path": "",
        },
        {
            "job_id": "job-gone",
            "app_name": "app",
            "job_type": "type",
            "status": "failed",
            "original_run_dir": str(tmp_path / "missing"),
            "latest_known_path": "",
        },
    ]
    _index_path(tmp_path).write_text(json.dumps(rows), encoding="utf-8")

    result = prune_job_locations(tmp_path, apply=True)

    assert [record.job_id for record in result.pruned] == ["job-gone"]
    assert [record.job_id for record in list_job_locations(tmp_path)] == [
        "job-null",
        "job-relative",
    ]


def test_prune_expands_home_but_ignores_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "live").mkdir()
    present = _record("present", original_run_dir="~/live")
    missing = _record("missing", original_run_dir="~/gone", latest_known_path="live")
    for record in (present, missing):
        upsert_job_location(tmp_path, record)

    result = prune_job_locations(tmp_path, apply=True)

    assert result.pruned == (missing,)
    assert list_job_locations(tmp_path) == [present]


def test_prune_job_locations_apply_without_prunable_rows_leaves_the_bytes(
    tmp_path: Path,
) -> None:
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    upsert_job_location(tmp_path, _record("job-live", latest_known_path=str(live_dir)))
    before = _index_path(tmp_path).read_bytes()

    result = prune_job_locations(tmp_path, apply=True)

    assert result.pruned == ()
    assert result.applied is False
    assert _index_path(tmp_path).read_bytes() == before


def test_prune_job_locations_missing_index_reports_nothing(tmp_path: Path) -> None:
    result = prune_job_locations(tmp_path, apply=True)

    assert result.total == 0
    assert result.pruned == ()
    assert result.applied is False
    assert not _index_path(tmp_path).exists()


def test_prune_job_locations_corrupt_index_fails_closed(tmp_path: Path) -> None:
    corrupt_text = "{not valid json"
    _index_path(tmp_path).write_text(corrupt_text, encoding="utf-8")

    with pytest.raises(JobLocationIndexCorruptError):
        prune_job_locations(tmp_path, apply=True)

    assert _index_path(tmp_path).read_text(encoding="utf-8") == corrupt_text


def test_upsert_job_location_leaves_an_unchanged_index_untouched(tmp_path: Path) -> None:
    first = JobLocationRecord(
        job_id="a", app_name="orca", job_type="orca_sp", status="queued", original_run_dir="/a"
    )
    second = JobLocationRecord(
        job_id="b", app_name="orca", job_type="orca_sp", status="queued", original_run_dir="/b"
    )
    upsert_job_location(tmp_path, first)
    upsert_job_location(tmp_path, second)
    index_path = tmp_path / "job_locations.json"
    before = index_path.read_bytes()

    assert upsert_job_location(tmp_path, replace(second, job_id=" b ")) == second
    assert index_path.read_bytes() == before


def test_merge_job_locations_preview_reports_without_writing(tmp_path: Path) -> None:
    def row(job_id: str, status: str) -> JobLocationRecord:
        return JobLocationRecord(
            job_id=job_id,
            app_name="orca",
            job_type="orca_sp",
            status=status,
            original_run_dir=f"/{job_id}",
        )

    upsert_job_location(tmp_path, row("a", "queued"))
    upsert_job_location(tmp_path, row("b", "queued"))
    index_path = tmp_path / "job_locations.json"
    before = index_path.read_bytes()

    preview = merge_job_locations(
        tmp_path,
        {"a": row("a", "completed"), "b": row("b", "queued"), "c": row("c", "queued")},
        decide=lambda _existing, candidate: candidate,
        apply=False,
    )

    assert preview.applied is False
    assert [record.job_id for record in preview.updated] == ["a"]
    assert [record.job_id for record in preview.added] == ["c"]
    assert preview.unchanged == 1
    assert preview.total == 3
    assert index_path.read_bytes() == before


def test_merge_job_locations_decides_under_the_lock_against_the_current_row(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    from orca_auto.core.indexing.store import JobLocationIndexError

    def row(job_id: str, status: str) -> JobLocationRecord:
        return JobLocationRecord(
            job_id=job_id,
            app_name="orca",
            job_type="orca_sp",
            status=status,
            original_run_dir=f"/{job_id}",
        )

    upsert_job_location(tmp_path, row("a", "running"))
    seen: list[tuple[str, JobLocationRecord | None]] = []

    def decide(existing: JobLocationRecord | None, candidate: str) -> JobLocationRecord | None:
        seen.append((candidate, existing))
        if existing is not None and existing.status == "completed":
            return None  # the current row wins; leave it alone
        return row(candidate, "completed")

    # The decision is made against the row as it is now, not as a caller planned it.
    with patch.object(indexing_store, "file_lock", wraps=indexing_store.file_lock) as locked:
        result = merge_job_locations(tmp_path, {"a": "a", "b": "b"}, decide=decide)
    assert locked.call_count == 1
    assert [candidate for candidate, _existing in seen] == ["a", "b"]
    assert seen[0][1] is not None and seen[0][1].status == "running"
    assert seen[1][1] is None
    assert [record.job_id for record in result.updated] == ["a"]
    assert [record.job_id for record in result.added] == ["b"]
    assert result.applied is True

    # A row the decision leaves alone counts as unchanged and writes nothing.
    index_path = tmp_path / "job_locations.json"
    before = index_path.read_bytes()
    again = merge_job_locations(tmp_path, {"a": "a"}, decide=decide)
    assert (again.added, again.updated, again.unchanged, again.applied) == ((), (), 1, False)
    assert index_path.read_bytes() == before

    # A decision may not move a candidate to another job id.
    with pytest.raises(JobLocationIndexError):
        merge_job_locations(tmp_path, {"a": "zzz"}, decide=lambda _existing, _c: row("zzz", "x"))
    assert index_path.read_bytes() == before
