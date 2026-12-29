from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from orca_auto.orca import run_cleanup, run_snapshot
from orca_auto.orca.queue import adapter as queue_adapter
from orca_auto.orca.queue import entries as queue_entries
from orca_auto.orca.queue.terminal_marker import terminal_replay_marker_from_entry
from orca_auto.orca.run_snapshot import RunSnapshot
from orca_auto.orca.state import save_state
from orca_auto.orca.state_reading import load_state, state_path
from tests.conftest import claim_next_entry


def _snapshot(
    reaction_dir: Path,
    *,
    run_id: str = "run_1",
    name: str = "rxn",
    status: str = "running",
    selected_inp_name: str = "calc.inp",
) -> RunSnapshot:
    reaction_dir.mkdir(parents=True, exist_ok=True)
    directory_stat = reaction_dir.stat()
    return RunSnapshot(
        key=f"key-{name}",
        name=name,
        reaction_dir=reaction_dir,
        run_id=run_id,
        status=status,
        started_at="2026-03-10T00:00:00+00:00",
        updated_at="2026-03-10T01:00:00+00:00",
        completed_at="2026-03-10T01:00:00+00:00",
        selected_inp_name=selected_inp_name,
        attempts=2,
        reaction_dir_identity=(directory_stat.st_dev, directory_stat.st_ino),
    )


def _write_state(
    reaction_dir: Path,
    *,
    run_id: str,
    status: str,
    inp_name: str = "calc.inp",
) -> None:
    reaction_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "run_id": run_id,
        "reaction_dir": str(reaction_dir),
        "selected_inp": str(reaction_dir / inp_name),
        "status": status,
        "started_at": "2026-03-10T00:00:00+00:00",
        "updated_at": "2026-03-10T01:00:00+00:00",
        "attempts": [{"index": 1}],
        "final_result": {"status": status},
    }
    save_state(reaction_dir, state)


def test_resolved_path_text_handles_blank_and_resolve_failure(tmp_path: Path) -> None:
    assert run_cleanup._resolved_path_text("") == ""

    original = str(tmp_path / "job")
    with patch("pathlib.Path.resolve", side_effect=OSError("boom")):
        assert run_cleanup._resolved_path_text(original) == original


def test_clear_terminal_run_states_clears_tracked_and_untracked_terminal_states(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    organized_dir = tmp_path / "organized" / "project" / "rxn_tracked"
    untracked_dir = allowed_root / "untracked" / "rxn_failed"
    running_dir = allowed_root / "live" / "rxn_running"
    allowed_root.mkdir()

    _write_state(organized_dir, run_id="run_tracked", status="completed", inp_name="tracked.inp")
    _write_state(untracked_dir, run_id="run_failed", status="failed")
    _write_state(running_dir, run_id="run_running", status="running")
    (allowed_root / "job_locations.json").write_text(
        json.dumps(
            [
                {
                    "job_id": "job_tracked",
                    "app_name": "orca_auto_orca",
                    "job_type": "orca_opt",
                    "status": "completed",
                    "original_run_dir": str(allowed_root / "project" / "rxn_tracked"),
                    "molecule_key": "rxn_tracked",
                    "selected_input_xyz": str(organized_dir / "tracked.inp"),
                    "latest_known_path": str(organized_dir),
                    "resource_request": {},
                    "resource_actual": {},
                }
            ],
            ensure_ascii=True,
            indent=2,
        ),
        encoding="utf-8",
    )

    cleared = run_cleanup.clear_terminal_run_states(allowed_root)

    assert cleared == 2
    assert not state_path(organized_dir).exists()
    assert not state_path(untracked_dir).exists()
    assert state_path(running_dir).exists()


def test_clear_terminal_run_states_skips_missing_files_and_warns_on_unlink_error(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    missing_snapshot = _snapshot(
        allowed_root / "missing", run_id="run_missing", name="missing", status="completed"
    )
    failed_dir = allowed_root / "failed"
    success_dir = allowed_root / "success"
    running_dir = allowed_root / "running"
    _write_state(failed_dir, run_id="run_failed", status="failed")
    _write_state(success_dir, run_id="run_success", status="completed")
    _write_state(running_dir, run_id="run_running", status="running")
    snapshots = {
        snapshot.reaction_dir: snapshot
        for snapshot in run_snapshot.collect_run_snapshots(allowed_root)
    }
    failed_snapshot = snapshots[failed_dir]
    success_snapshot = snapshots[success_dir]
    running_snapshot = snapshots[running_dir]

    failed_state = state_path(failed_dir)
    success_state = state_path(success_dir)
    running_state = state_path(running_dir)

    original_unlink = os.unlink

    def fake_unlink(path: str | bytes, *, dir_fd: int | None = None) -> None:
        if dir_fd is not None:
            parent = Path(os.readlink(f"/proc/self/fd/{dir_fd}"))
            candidate = parent / os.fsdecode(path)
        else:
            candidate = Path(os.fsdecode(path))
        if candidate == failed_state:
            raise OSError("cannot remove")
        return original_unlink(path, dir_fd=dir_fd)

    with (
        patch(
            "orca_auto.orca.run_cleanup.collect_run_snapshots",
            return_value=[missing_snapshot, failed_snapshot, success_snapshot, running_snapshot],
        ),
        patch(
            "orca_auto.orca.run_cleanup.os.unlink",
            new=fake_unlink,
        ),
        patch("orca_auto.orca.run_cleanup.logger.warning") as warning,
    ):
        cleared = run_cleanup.clear_terminal_run_states(allowed_root)

    assert cleared == 1
    warning.assert_called_once()
    assert failed_state.exists()
    assert not success_state.exists()
    assert running_state.exists()


def test_clear_terminal_run_states_preserves_new_atomic_state_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "runs"
    reaction_dir = allowed_root / "job"
    _write_state(reaction_dir, run_id="run-terminal", status="completed")
    original_collect = run_cleanup.collect_run_snapshots

    def _collect_then_publish_new_generation(root: Path) -> list[RunSnapshot]:
        snapshots = original_collect(root)
        _write_state(reaction_dir, run_id="run-running", status="running")
        return snapshots

    monkeypatch.setattr(
        run_cleanup,
        "collect_run_snapshots",
        _collect_then_publish_new_generation,
    )

    assert run_cleanup.clear_terminal_run_states(allowed_root) == 0
    current_state = load_state(reaction_dir)
    assert current_state is not None
    assert current_state["run_id"] == "run-running"
    assert current_state["status"] == "running"
    assert state_path(reaction_dir).exists()


def test_cleanup_serializes_atomic_state_publish_after_final_identity_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "runs"
    reaction_dir = allowed_root / "job"
    _write_state(reaction_dir, run_id="run-terminal", status="completed")
    identity_checked = threading.Event()
    writer_started = threading.Event()
    writer_finished = threading.Event()
    original_is_current = run_cleanup._snapshot_state_is_current

    def _publish_new_generation() -> None:
        assert identity_checked.wait(timeout=5)
        writer_started.set()
        _write_state(reaction_dir, run_id="run-running", status="running")
        writer_finished.set()

    writer = threading.Thread(target=_publish_new_generation)
    writer.start()

    def _checked_then_wait_for_writer(
        snapshot: RunSnapshot,
        directory_fd: int,
    ) -> bool:
        is_current = original_is_current(snapshot, directory_fd)
        identity_checked.set()
        assert writer_started.wait(timeout=5)
        assert not writer_finished.wait(timeout=0.2)
        return is_current

    monkeypatch.setattr(
        run_cleanup,
        "_snapshot_state_is_current",
        _checked_then_wait_for_writer,
    )
    try:
        assert run_cleanup.clear_terminal_run_states(allowed_root) == 1
    finally:
        writer.join(timeout=5)

    assert not writer.is_alive()
    assert writer_finished.is_set()
    current_state = load_state(reaction_dir)
    assert current_state is not None
    assert current_state["run_id"] == "run-running"
    assert current_state["status"] == "running"


@pytest.mark.parametrize("replacement", ["missing", "directory", "symlink"])
def test_cleanup_skips_a_directory_replaced_after_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    root = tmp_path / "runs"
    job = root / "job"
    moved = root / "moved"
    _write_state(job, run_id="original", status="completed")
    original = state_path(job).read_bytes()
    real_open = run_cleanup._open_stable_reaction_dir

    def open_then_replace(
        candidate: Path, allowed_root: Path, *, expected_identity: tuple[int, int] | None
    ) -> int:
        fd = real_open(candidate, allowed_root, expected_identity=expected_identity)
        assert fd is not None
        job.rename(moved)
        if replacement == "directory":
            _write_state(job, run_id="replacement", status="running")
        elif replacement == "symlink":
            job.symlink_to(moved, target_is_directory=True)
        return fd

    monkeypatch.setattr(run_cleanup, "_open_stable_reaction_dir", open_then_replace)
    assert run_cleanup.clear_terminal_run_states(root) == 0
    assert state_path(moved).read_bytes() == original
    if replacement == "directory":
        current = load_state(job)
        assert current is not None and current["run_id"] == "replacement"


def test_cleanup_and_renamed_state_writer_share_pinned_directory_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "runs"
    reaction_dir = allowed_root / "job"
    renamed_dir = allowed_root / "job-renamed"
    _write_state(reaction_dir, run_id="run-terminal", status="completed")
    identity_checked = threading.Event()
    writer_started = threading.Event()
    writer_finished = threading.Event()
    writer_errors: list[BaseException] = []
    original_is_current = run_cleanup._snapshot_state_is_current

    def _publish_after_rename() -> None:
        try:
            assert identity_checked.wait(timeout=5)
            writer_started.set()
            _write_state(renamed_dir, run_id="run-running", status="running")
        except BaseException as exc:  # noqa: BLE001
            writer_errors.append(exc)
        finally:
            writer_finished.set()

    writer = threading.Thread(target=_publish_after_rename)
    writer.start()

    def _checked_then_rename(
        snapshot: RunSnapshot,
        directory_fd: int,
    ) -> bool:
        is_current = original_is_current(snapshot, directory_fd)
        reaction_dir.rename(renamed_dir)
        identity_checked.set()
        assert writer_started.wait(timeout=5)
        assert not writer_finished.wait(timeout=0.2)
        return is_current

    monkeypatch.setattr(
        run_cleanup,
        "_snapshot_state_is_current",
        _checked_then_rename,
    )
    try:
        assert run_cleanup.clear_terminal_run_states(allowed_root) == 1
    finally:
        writer.join(timeout=5)

    assert not writer.is_alive()
    assert writer_finished.is_set()
    assert writer_errors == []
    assert not reaction_dir.exists()
    current_state = load_state(renamed_dir)
    assert current_state is not None
    assert current_state["run_id"] == "run-running"
    assert current_state["status"] == "running"


def test_clear_terminal_records_reports_queue_run_state_and_log_counts(tmp_path: Path) -> None:
    allowed_root = tmp_path / "orca_runs"
    allowed_root.mkdir()

    with (
        patch("orca_auto.orca.run_cleanup.clear_terminal_queue_entries", return_value=(2, 1)),
        patch(
            "orca_auto.orca.run_cleanup.clear_terminal_run_states",
            return_value=3,
        ),
    ):
        assert run_cleanup.clear_terminal_records(allowed_root) == (2, 3, 1)


def test_clear_removes_the_worker_log_of_every_cleared_row_and_keeps_retained_ones(
    queue_root: Path,
) -> None:
    from orca_auto.core.queue.types import QueueStatus
    from tests.conftest import enqueue_entry, make_queue_entry

    def enqueue(queue_id: str, status: QueueStatus) -> Path:
        entry = enqueue_entry(
            queue_root,
            make_queue_entry(queue_id=queue_id, reaction_dir=queue_root / queue_id, status=status),
        )
        log = Path(entry.metadata["worker_log"])
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("worker output\n", encoding="utf-8")
        return log

    completed_log = enqueue("q-completed", QueueStatus.COMPLETED)
    failed_log = enqueue("q-failed", QueueStatus.FAILED)
    running_log = enqueue("q-running", QueueStatus.RUNNING)
    # A cleared row whose log was already gone counts as a row, not a log.
    enqueue("q-cancelled", QueueStatus.CANCELLED).unlink()

    counts = run_cleanup.clear_terminal_records(queue_root)

    assert counts == (3, 0, 2)
    assert not completed_log.exists()
    assert not failed_log.exists()
    assert running_log.read_text(encoding="utf-8") == "worker output\n"
    assert [entry.queue_id for entry in queue_adapter.list_queue(queue_root)] == ["q-running"]


def test_clear_removes_logs_after_the_save_under_the_lock_and_never_restores_rows(
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from orca_auto.core.queue.persistence import load_entries, queue_lock_path
    from orca_auto.core.queue.types import QueueStatus
    from orca_auto.core.utils.lock import held_file_lock_payload
    from tests.conftest import enqueue_entry, make_queue_entry

    for queue_id, status in (("q-done", QueueStatus.COMPLETED), ("q-live", QueueStatus.RUNNING)):
        enqueue_entry(
            queue_root,
            make_queue_entry(queue_id=queue_id, reaction_dir=queue_root / queue_id, status=status),
        )
    seen: list[tuple[str, list[str], bool]] = []

    def failing_unlink(root: Path, queue_id: str) -> bool:
        on_disk = [entry.queue_id for entry in load_entries(root)]
        lock_held = held_file_lock_payload(queue_lock_path(root)) is not None
        seen.append((queue_id, on_disk, lock_held))
        raise RuntimeError("unlink interrupted")

    monkeypatch.setattr(run_cleanup, "_remove_worker_log", failing_unlink)

    with pytest.raises(RuntimeError, match="unlink interrupted"):
        run_cleanup.clear_terminal_queue_entries(queue_root)

    assert seen == [("q-done", ["q-live"], True)]
    assert [entry.queue_id for entry in queue_adapter.list_queue(queue_root)] == ["q-live"]


@pytest.mark.parametrize(
    ("status", "replay_marker", "protection"),
    [
        ("pending", False, "active"),
        ("running", False, "active"),
        ("completed", True, "pending_replay"),
        ("failed", False, "terminal"),
        ("cancelled", False, "terminal"),
    ],
)
def test_row_protection_drives_both_the_scan_and_the_locked_recheck(
    queue_root: Path,
    status: str,
    replay_marker: bool,
    protection: str,
) -> None:
    from orca_auto.core.queue.types import QueueStatus
    from tests.conftest import enqueue_entry, make_queue_entry

    reaction_dir = queue_root / "rxn"
    metadata = (
        {queue_entries.TERMINAL_REPLAY_METADATA_KEY: {"version": 1}} if replay_marker else None
    )
    entry = enqueue_entry(
        queue_root,
        make_queue_entry(
            queue_id="q-1",
            reaction_dir=reaction_dir,
            status=QueueStatus(status),
            metadata=metadata,
        ),
    )

    assert run_cleanup._row_protection(entry) == protection
    dirs = run_cleanup._queue_cleanup_reaction_dirs(queue_root)
    resolved = str(reaction_dir.resolve())
    assert (resolved in dirs.protected) is (protection != "terminal")
    assert (resolved in dirs.terminal_only) is (protection == "terminal")
    assert run_cleanup._queue_generation_blocks_state_cleanup(queue_root, resolved) is (
        protection != "terminal"
    )


@pytest.mark.parametrize("protected_first", [False, True])
@pytest.mark.parametrize("protected_status", ["pending", "running", "failed"])
@pytest.mark.parametrize("state_status", ["running", "completed"])
def test_protected_generation_keeps_shared_state_in_either_queue_order(
    queue_root: Path, protected_first: bool, protected_status: str, state_status: str
) -> None:
    from orca_auto.core.queue.types import QueueStatus
    from tests.conftest import enqueue_entry, make_queue_entry

    job = queue_root / "shared"
    _write_state(job, run_id="protected", status=state_status)
    original = state_path(job).read_bytes()
    terminal = make_queue_entry(queue_id="finished", reaction_dir=job, status=QueueStatus.COMPLETED)
    protected = make_queue_entry(
        queue_id="protected",
        reaction_dir=job,
        status=QueueStatus(protected_status),
        metadata=(
            {queue_entries.TERMINAL_REPLAY_METADATA_KEY: {"version": 1}}
            if protected_status == "failed"
            else None
        ),
    )
    for entry in (protected, terminal) if protected_first else (terminal, protected):
        enqueue_entry(queue_root, entry)

    with patch.object(run_cleanup, "_open_stable_reaction_dir") as open_dir:
        assert run_cleanup.clear_terminal_records(queue_root) == (1, 0, 0)
        open_dir.assert_not_called()
    assert state_path(job).read_bytes() == original
    assert [row.queue_id for row in queue_adapter.list_queue(queue_root)] == ["protected"]


def test_clear_terminal_state_preserves_active_queue_finalization_window(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_finalizing"
    allowed_root.mkdir()
    entry = queue_adapter.enqueue(allowed_root, str(reaction_dir))
    assert claim_next_entry(allowed_root) is not None
    _write_state(reaction_dir, run_id="run-finalizing", status="completed")

    assert run_cleanup.clear_terminal_run_states(allowed_root) == 0
    assert state_path(reaction_dir).exists()
    [running] = queue_adapter.list_queue(allowed_root)
    assert running.queue_id == entry.queue_id
    assert running.status.value == "running"


def test_clear_terminal_state_rechecks_queue_marker_before_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_cleanup_race"
    allowed_root.mkdir()
    _write_state(reaction_dir, run_id="run-cleanup-race", status="completed")
    real_open = run_cleanup._open_stable_reaction_dir
    transition_written = False

    def open_then_terminalize(
        candidate: Path,
        root: Path,
        *,
        expected_identity: tuple[int, int] | None,
    ) -> int | None:
        nonlocal transition_written
        directory_fd = real_open(
            candidate,
            root,
            expected_identity=expected_identity,
        )
        if directory_fd is not None and not transition_written:
            transition_written = True
            entry = queue_adapter.enqueue(
                allowed_root,
                str(reaction_dir),
                task_id="task-cleanup-race",
            )
            running = claim_next_entry(allowed_root)
            assert running is not None
            assert queue_adapter.mark_failed(
                allowed_root,
                entry.queue_id,
                error="worker_start_error",
                expected_entry=running,
            )
        return directory_fd

    monkeypatch.setattr(run_cleanup, "_open_stable_reaction_dir", open_then_terminalize)

    assert run_cleanup.clear_terminal_run_states(allowed_root) == 0
    assert transition_written
    assert state_path(reaction_dir).exists()
    [terminal] = queue_adapter.list_queue(allowed_root)
    assert terminal_replay_marker_from_entry(terminal) is not None


def test_clear_terminal_records_removes_cancelled_queue_stale_running_state(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_cancelled"
    allowed_root.mkdir()
    _write_state(reaction_dir, run_id="run_cancelled", status="running")

    entry = queue_adapter.enqueue(allowed_root, str(reaction_dir))
    claim_next_entry(allowed_root)
    queue_adapter.cancel(allowed_root, entry.queue_id)
    queue_adapter.requeue_running_entry(allowed_root, entry.queue_id)
    assert queue_adapter.update_metadata(
        allowed_root,
        entry.queue_id,
        {queue_entries.TERMINAL_REPLAY_METADATA_KEY: None},
    )

    assert state_path(reaction_dir).exists()

    assert run_cleanup.clear_terminal_records(allowed_root) == (1, 1, 0)

    assert queue_adapter.list_queue(allowed_root) == []
    assert not state_path(reaction_dir).exists()


def test_clear_terminal_records_removes_cancelled_queue_cancelled_run_state(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_cancelled_state"
    allowed_root.mkdir()
    _write_state(reaction_dir, run_id="run_cancelled", status="cancelled")

    entry = queue_adapter.enqueue(allowed_root, str(reaction_dir))
    claim_next_entry(allowed_root)
    assert queue_adapter.mark_cancelled(
        allowed_root,
        entry.queue_id,
        metadata_update={"run_id": "run_cancelled"},
    )
    assert run_cleanup.clear_terminal_records(allowed_root) == (0, 0, 0)
    assert len(queue_adapter.list_queue(allowed_root)) == 1
    assert state_path(reaction_dir).exists()

    assert queue_adapter.update_metadata(
        allowed_root,
        entry.queue_id,
        {queue_entries.TERMINAL_REPLAY_METADATA_KEY: None},
    )

    assert state_path(reaction_dir).exists()

    assert run_cleanup.clear_terminal_records(allowed_root) == (1, 1, 0)

    assert queue_adapter.list_queue(allowed_root) == []
    assert not state_path(reaction_dir).exists()


def test_clear_terminal_records_keeps_live_running_state_despite_terminal_queue(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_live_rerun"
    allowed_root.mkdir()
    _write_state(reaction_dir, run_id="run_live", status="running")

    entry = queue_adapter.enqueue(allowed_root, str(reaction_dir))
    claim_next_entry(allowed_root)
    queue_adapter.cancel(allowed_root, entry.queue_id)
    queue_adapter.requeue_running_entry(allowed_root, entry.queue_id)
    assert queue_adapter.update_metadata(
        allowed_root,
        entry.queue_id,
        {queue_entries.TERMINAL_REPLAY_METADATA_KEY: None},
    )

    with patch("orca_auto.orca.run_cleanup.run_lock_is_held", return_value=True):
        assert run_cleanup.clear_terminal_records(allowed_root) == (1, 0, 0)

    assert queue_adapter.list_queue(allowed_root) == []
    assert state_path(reaction_dir).exists()


def test_clear_terminal_records_keeps_state_when_same_dir_has_active_entry(
    tmp_path: Path,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_active_retry"
    allowed_root.mkdir()
    _write_state(reaction_dir, run_id="run_active", status="running")

    old_entry = queue_adapter.enqueue(allowed_root, str(reaction_dir))
    queue_adapter.mark_completed(allowed_root, old_entry.queue_id)
    assert queue_adapter.update_metadata(
        allowed_root,
        old_entry.queue_id,
        {queue_entries.TERMINAL_REPLAY_METADATA_KEY: None},
    )
    active_entry = queue_adapter.enqueue(allowed_root, str(reaction_dir), force=True)

    assert run_cleanup.clear_terminal_records(allowed_root) == (1, 0, 0)

    remaining = queue_adapter.list_queue(allowed_root)
    assert [entry.queue_id for entry in remaining] == [active_entry.queue_id]
    assert state_path(reaction_dir).exists()


def test_missing_worker_log_or_directory_is_quiet(
    queue_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert not run_cleanup._remove_worker_log(queue_root, "missing")
    (queue_root / "logs").mkdir()
    assert not run_cleanup._remove_worker_log(queue_root, "missing")
    assert not caplog.records


def test_invalid_worker_log_id_is_rejected_before_open(
    queue_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with patch.object(os, "open") as open_directory:
        assert not run_cleanup._remove_worker_log(queue_root, "../q1")
        open_directory.assert_not_called()
    assert len(caplog.messages) == 1
    assert "Queue id is not safe" in caplog.messages[0]


def test_unexpected_unlink_value_error_is_not_a_log_path_error(queue_root: Path) -> None:
    (queue_root / "logs").mkdir()
    with (
        patch.object(os, "unlink", side_effect=ValueError("unlink failed")),
        pytest.raises(ValueError, match="unlink failed"),
    ):
        run_cleanup._remove_worker_log(queue_root, "q1")


def test_worker_log_permission_failure_closes_directory_and_warns_once(
    queue_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    log = queue_adapter.worker_log_path(queue_root, "q1")
    log.parent.mkdir()
    log.write_text("worker output", encoding="utf-8")
    with patch.object(os, "unlink", side_effect=PermissionError("denied")) as unlink:
        assert not run_cleanup._remove_worker_log(queue_root, "q1")

    directory_fd = unlink.call_args.kwargs["dir_fd"]
    unlink.assert_called_once_with("q1.log", dir_fd=directory_fd)
    with pytest.raises(OSError):
        os.fstat(directory_fd)
    assert caplog.messages == ["Failed to remove worker log for q1: denied"]
    assert log.read_text(encoding="utf-8") == "worker output"


def test_clear_does_not_follow_a_symlinked_logs_directory(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "q1.log"
    victim.write_text("keep me", encoding="utf-8")
    (runs_root / "logs").symlink_to(outside)

    assert run_cleanup._remove_worker_log(runs_root, "q1") is False
    assert victim.read_text(encoding="utf-8") == "keep me"


@pytest.mark.parametrize("active_status", ["pending", "running"])
def test_clear_terminal_state_rechecks_active_queue_row_before_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active_status: str,
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_active_race"
    allowed_root.mkdir()
    _write_state(reaction_dir, run_id="run-active-race", status="completed")
    # An active row for another directory comes first, so the recheck must look past it.
    other_dir = allowed_root / "rxn_other"
    other_dir.mkdir()
    queue_adapter.enqueue(allowed_root, str(other_dir))
    assert claim_next_entry(allowed_root) is not None
    real_open = run_cleanup._open_stable_reaction_dir
    active_entry = None

    def open_then_enqueue(
        candidate: Path,
        root: Path,
        *,
        expected_identity: tuple[int, int] | None,
    ) -> int | None:
        nonlocal active_entry
        directory_fd = real_open(
            candidate,
            root,
            expected_identity=expected_identity,
        )
        if directory_fd is not None and active_entry is None:
            active_entry = queue_adapter.enqueue(allowed_root, str(reaction_dir))
            if active_status == "running":
                target_id = active_entry.queue_id
                running = claim_next_entry(allowed_root)
                assert running is not None and running.queue_id == target_id
        return directory_fd

    monkeypatch.setattr(run_cleanup, "_open_stable_reaction_dir", open_then_enqueue)

    assert run_cleanup.clear_terminal_records(allowed_root) == (0, 0, 0)
    assert active_entry is not None
    assert state_path(reaction_dir).exists()
    active = next(
        entry
        for entry in queue_adapter.list_queue(allowed_root)
        if entry.queue_id == active_entry.queue_id
    )
    assert active.status.value == active_status


@pytest.mark.parametrize("status", ["created", "unrecognized"])
def test_clear_terminal_records_keeps_a_state_that_is_not_terminal(
    tmp_path: Path, status: str
) -> None:
    allowed_root = tmp_path / "orca_runs"
    reaction_dir = allowed_root / "rxn_not_terminal"
    allowed_root.mkdir()
    _write_state(reaction_dir, run_id="run-not-terminal", status=status)

    assert run_cleanup.clear_terminal_records(allowed_root) == (0, 0, 0)
    assert state_path(reaction_dir).exists()


@pytest.mark.parametrize("active", ["water", "water "], ids=["plain-active", "spaced-active"])
def test_clear_protects_only_the_active_one_of_spaced_and_plain_siblings(
    queue_root: Path,
    active: str,
) -> None:
    from orca_auto.core.queue.types import QueueStatus
    from tests.conftest import enqueue_entry, make_queue_entry

    siblings = {"water": "q-plain", "water ": "q-spaced"}
    for name, queue_id in siblings.items():
        _write_state(queue_root / name, run_id=f"run-{queue_id}", status="completed")
        enqueue_entry(
            queue_root,
            make_queue_entry(
                queue_id=queue_id,
                reaction_dir=queue_root / name,
                status=QueueStatus.RUNNING if name == active else QueueStatus.COMPLETED,
            ),
        )

    assert run_cleanup.clear_terminal_records(queue_root) == (1, 1, 0)

    assert [entry.queue_id for entry in queue_adapter.list_queue(queue_root)] == [siblings[active]]
    assert {name: state_path(queue_root / name).exists() for name in siblings} == {
        name: name == active for name in siblings
    }
