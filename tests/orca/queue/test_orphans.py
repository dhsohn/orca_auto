"""``orca_auto.orca.queue.orphans``: one locked queue write per reconciliation pass."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from orca_auto.core.admission import reserve_slot
from orca_auto.core.queue import store as queue_store
from orca_auto.core.queue.persistence import queue_lock_path
from orca_auto.core.queue.types import QueueEntry, QueueStatus
from orca_auto.core.utils.lock import held_file_lock_payload
from orca_auto.orca.queue import orphans
from orca_auto.orca.queue.orphans import (
    reconcile_dead_running_rows_for_dir,
    reconcile_orphaned_running_entries,
)
from orca_auto.orca.queue.terminal_marker import terminal_replay_marker_from_entry
from tests.conftest import enqueue_entry, make_queue_entry, write_run_state


def _record_saves(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> list[tuple[list[QueueEntry], bool]]:
    saves: list[tuple[list[QueueEntry], bool]] = []
    real_save = queue_store.save_entries

    def save(save_root: Path, entries: Sequence[QueueEntry]) -> None:
        saves.append((list(entries), held_file_lock_payload(queue_lock_path(root)) is not None))
        real_save(save_root, entries)

    monkeypatch.setattr(queue_store, "save_entries", save)
    return saves


def test_reconcile_requeues_every_orphan_in_one_locked_save(
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, error in (("q-a", "worker lost"), ("q-b", "")):
        enqueue_entry(
            queue_root,
            make_queue_entry(
                queue_id=name,
                reaction_dir=queue_root / name,
                status=QueueStatus.RUNNING,
                started_at="2026-03-10T00:00:00+00:00",
                error=error,
            ),
        )
    saves = _record_saves(monkeypatch, queue_root)

    assert reconcile_orphaned_running_entries(queue_root, ignore_worker_pid=True) == 2

    [(saved, lock_held)] = saves
    assert lock_held
    assert [(row.queue_id, row.status, row.started_at, row.error) for row in saved] == [
        ("q-a", QueueStatus.PENDING, "", "worker lost"),
        ("q-b", QueueStatus.PENDING, "", ""),
    ]
    assert queue_store.list_queue(queue_root) == saved


def test_reconcile_without_orphans_does_not_write(
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueue_entry(
        queue_root,
        make_queue_entry(queue_id="q-pending", reaction_dir=queue_root / "q-pending"),
    )
    saves = _record_saves(monkeypatch, queue_root)

    assert reconcile_orphaned_running_entries(queue_root, ignore_worker_pid=True) == 0
    assert saves == []


_SPACED_SIBLINGS = {"water": "q-plain", "water ": "q-spaced"}


def _enqueue_running_siblings(queue_root: Path, *, completed: str) -> None:
    """One dead RUNNING row per sibling; only ``completed`` finished its run."""
    for name, queue_id in _SPACED_SIBLINGS.items():
        reaction_dir = queue_root / name
        task_id = f"task-{queue_id}"
        write_run_state(
            reaction_dir,
            status="completed" if name == completed else "failed",
            job_id=task_id,
            run_id=f"run-{queue_id}",
        )
        enqueue_entry(
            queue_root,
            make_queue_entry(
                queue_id=queue_id,
                task_id=task_id,
                reaction_dir=reaction_dir,
                status=QueueStatus.RUNNING,
            ),
        )


@pytest.mark.parametrize("submitted", ["water", "water "], ids=["plain", "spaced"])
def test_dead_row_recovery_keeps_a_spaced_directory_apart_from_its_plain_sibling(
    queue_root: Path,
    tmp_path: Path,
    submitted: str,
) -> None:
    _enqueue_running_siblings(queue_root, completed=submitted)

    assert (
        reconcile_dead_running_rows_for_dir(
            queue_root,
            str(queue_root / submitted),
            admission_root=tmp_path / "admission",
        )
        == 1
    )

    assert {row.queue_id: row.status for row in queue_store.list_queue(queue_root)} == {
        queue_id: QueueStatus.COMPLETED if name == submitted else QueueStatus.RUNNING
        for name, queue_id in _SPACED_SIBLINGS.items()
    }


def test_dead_row_recovery_honors_a_live_slot_of_a_spaced_directory(
    queue_root: Path,
    tmp_path: Path,
) -> None:
    _enqueue_running_siblings(queue_root, completed="water ")
    admission_root = tmp_path / "admission"
    assert reserve_slot(
        admission_root,
        1,
        source="queue_worker",
        state="reserved",
        work_dir=str(queue_root / "water "),
        queue_id=_SPACED_SIBLINGS["water "],
    )

    assert (
        reconcile_dead_running_rows_for_dir(
            queue_root,
            str(queue_root / "water "),
            admission_root=admission_root,
        )
        == 0
    )


@pytest.mark.parametrize("history_first", [True, False])
@pytest.mark.parametrize(
    ("prior_run_id", "foreign", "expected"),
    [
        ("current", False, QueueStatus.PENDING),
        ("", False, QueueStatus.PENDING),
        ("earlier", False, QueueStatus.COMPLETED),
        ("current", True, QueueStatus.COMPLETED),
    ],
)
def test_forced_recovery_uses_only_own_terminal_history_in_either_order(
    queue_root: Path, history_first: bool, prior_run_id: str, foreign: bool, expected: QueueStatus
) -> None:
    job = queue_root / "job"
    write_run_state(job, job_id="shared", run_id="current", status="completed")
    current = make_queue_entry(
        queue_id="current",
        task_id="shared",
        reaction_dir=job,
        force=True,
        status=QueueStatus.RUNNING,
    )
    history = make_queue_entry(
        queue_id="history",
        task_id="shared",
        reaction_dir=job,
        status=QueueStatus.FAILED,
        metadata={"run_id": prior_run_id},
    )
    if foreign:
        history = replace(history, app_name="other")
    protected = make_queue_entry(
        queue_id="protected",
        task_id="shared",
        reaction_dir=job,
        status=QueueStatus.RUNNING,
    )
    rows = [history, current] if history_first else [current, history]
    queue_store.save_entries(queue_root, [*rows, protected])

    assert (
        reconcile_orphaned_running_entries(
            queue_root, ignore_worker_pid=True, protected_queue_ids={"protected"}
        )
        == 1
    )
    saved = {row.queue_id: row for row in queue_store.list_queue(queue_root)}
    assert saved["current"].status == expected
    assert saved["protected"] == protected
    assert saved["history"] == history


@pytest.mark.parametrize(
    ("status", "reason", "expected_error"),
    [
        (QueueStatus.COMPLETED, "normal_termination", ""),
        (QueueStatus.FAILED, "  input_error  ", "input_error"),
        (QueueStatus.FAILED, "   ", "orphaned_worker_crash"),
    ],
)
@pytest.mark.parametrize("has_completion_time", [True, False])
def test_matching_terminal_result_precedes_a_pending_cancellation(
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: QueueStatus,
    reason: str,
    expected_error: str,
    has_completion_time: bool,
) -> None:
    job = queue_root / "job"
    job.mkdir()
    entry = make_queue_entry(
        queue_id="q-orphan",
        task_id="task",
        reaction_dir=job,
        status=QueueStatus.RUNNING,
        cancel_requested=True,
        error="stale",
    )
    enqueue_entry(queue_root, entry)
    updated = "2026-03-10T03:00:00+00:00"
    completed = "2026-03-10T02:00:00+00:00"
    state = {
        "job_id": entry.task_id,
        "run_id": "run-current",
        "status": status.value,
        "updated_at": updated,
        "final_result": {
            "reason": reason,
            "completed_at": completed if has_completion_time else "",
        },
    }
    monkeypatch.setattr(orphans, "load_state", lambda _job: state)

    assert reconcile_orphaned_running_entries(queue_root, ignore_worker_pid=True) == 1
    [row] = queue_store.list_queue(queue_root)
    assert row.status == status
    assert row.cancel_requested
    assert row.finished_at == (completed if has_completion_time else updated)
    assert row.metadata["run_id"] == "run-current"
    assert row.error == expected_error
    marker = terminal_replay_marker_from_entry(row)
    assert marker is not None
    assert (marker["status"], marker["error"]) == (status.value, expected_error)
