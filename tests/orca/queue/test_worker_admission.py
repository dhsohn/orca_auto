"""``orca_auto.orca.queue.worker``: admission and child start."""

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orca_auto.core.admission import admission_dir, list_slots, release_slot, reserve_slot
from orca_auto.core.queue.persistence import save_entries as save_entries_core
from orca_auto.core.queue.store import QueueLockTimeoutError, mutate_entries
from orca_auto.core.queue.types import QueueEntry, QueueStatus
from orca_auto.orca.queue import worker as queue_worker_mod
from orca_auto.orca.queue.adapter import cancel, enqueue, list_queue
from orca_auto.orca.queue.entries import queue_entry_reaction_dir
from orca_auto.orca.queue.models import OrcaRunningJob
from orca_auto.orca.queue.worker import OrcaQueueWorker
from tests.conftest import claim_next_entry
from tests.queue_worker_helpers import (
    ChildStarter,
    FakeChildren,
    SpawnCall,
    admission_file_identity,
    current_orca_queue_metadata,
    job_record,
    queue_statuses,
    reserve_job_slot,
    running_job,
    write_completed_run_state,
)


def _command_arg(command: list[str], flag: str) -> str:
    return command[command.index(flag) + 1]


# ---------------------------------------------------------------------------
# Admission and child start
# ---------------------------------------------------------------------------


def test_fill_slots_empty_queue(worker: OrcaQueueWorker) -> None:
    worker._fill_slots()
    assert len(worker._running) == 0


def test_fill_slots_idle_poll_leaves_admission_file_untouched(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(start=child_starter)
    # Capacity must remain: at the limit main also skips the write, which
    # would make the assertion vacuous. One live slot out of two stays.
    token = reserve_slot(worker.admission_root, 2, source="queue_worker", state="reserved")
    assert token is not None
    assert worker.max_concurrent == 2
    assert len(list_slots(worker.admission_root)) == 1
    before = admission_file_identity(admission_dir(queue_root))

    status = worker._fill_slots()

    assert status == "idle"
    assert admission_file_identity(admission_dir(queue_root)) == before
    slots = json.loads(
        (admission_dir(queue_root) / "admission_slots.json").read_text(encoding="utf-8")
    )
    assert [slot["token"] for slot in slots] == [token]
    assert len(worker._running) == 0
    assert child_starter.started == []


def test_admission_reservation_moves_the_admission_file_to_a_new_inode(
    worker: OrcaQueueWorker, queue_root: Path
) -> None:
    # Positive control for the idle-poll probe above: a real reservation
    # write replaces the admission file, so an unchanged inode is evidence
    # that no reservation happened.
    first = reserve_slot(worker.admission_root, 2, source="probe", state="reserved")
    assert first is not None
    before = admission_file_identity(admission_dir(queue_root))
    second = reserve_slot(worker.admission_root, 2, source="probe", state="reserved")
    assert second is not None
    # The atomic replace may reuse the freed inode number, so the probe
    # the idle-poll test relies on is the (inode, mtime_ns) pair.
    assert admission_file_identity(admission_dir(queue_root)) != before
    assert len(list_slots(worker.admission_root)) == 2


def _admission_pass(worker: OrcaQueueWorker) -> None:
    """One ``run_pass`` with the periodic reconcile not yet due."""
    worker._worker_state_last_reconcile = time.monotonic()
    worker.run_pass()


def _slots(queue_root: Path) -> list[dict[str, object]]:
    path = admission_dir(queue_root) / "admission_slots.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def _enqueue_ready(queue_root: Path, name: str) -> QueueEntry:
    rxn = queue_root / name
    return enqueue(queue_root, str(rxn), metadata=current_orca_queue_metadata(rxn))


def test_admission_pass_reserves_the_slot_before_it_claims_the_row(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = make_worker(start=child_starter, sleep=lambda _seconds: None)
    entry = _enqueue_ready(queue_root, "mol_A")
    calls: list[str] = []

    def recorded(name: str, call: Callable[..., Any]) -> Callable[..., Any]:
        def record(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return call(*args, **kwargs)

        return record

    roots = queue_worker_mod.roots
    monkeypatch.setattr(
        queue_worker_mod,
        "admission_has_capacity",
        recorded("capacity", queue_worker_mod.admission_has_capacity),
    )
    monkeypatch.setattr(roots, "peek_next_entry", recorded("preview", roots.peek_next_entry))
    monkeypatch.setattr(
        queue_worker_mod,
        "_try_reserve_admission_slot",
        recorded("reserve", queue_worker_mod._try_reserve_admission_slot),
    )
    monkeypatch.setattr(roots, "claim_entry", recorded("claim", roots.claim_entry))

    _admission_pass(worker)

    # The claim takes the previewed row without listing the queue again; the
    # second admission finds nothing claimable and writes nothing.
    assert calls == [
        "capacity",
        "preview",
        "reserve",
        "claim",
        "capacity",
        "preview",
    ]
    assert queue_statuses(queue_root) == {entry.queue_id: QueueStatus.RUNNING}
    [slot] = _slots(queue_root)
    assert (slot["state"], slot["queue_id"]) == ("active", entry.queue_id)


def test_admission_pass_with_a_full_store_does_not_preview_the_queue(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = make_worker(max_concurrent=1, start=child_starter, sleep=lambda _seconds: None)
    assert reserve_slot(worker.admission_root, 1, source="queue_worker", state="reserved")
    entry = _enqueue_ready(queue_root, "mol_A")
    before = admission_file_identity(worker.admission_root)
    monkeypatch.setattr(
        queue_worker_mod.roots,
        "peek_next_entry",
        lambda *_args, **_kwargs: pytest.fail("a full store must not preview the queue"),
    )

    _admission_pass(worker)

    assert queue_statuses(queue_root) == {entry.queue_id: QueueStatus.PENDING}
    assert admission_file_identity(worker.admission_root) == before
    assert child_starter.started == []


def test_shutdown_signal_after_the_first_start_claims_no_further_row(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
) -> None:
    worker = make_worker(max_concurrent=3, sleep=lambda _seconds: None)
    entries = [_enqueue_ready(queue_root, name) for name in ("mol_A", "mol_B", "mol_C")]

    def start_then_sigterm(**kwargs: Any) -> Any:
        process = child_starter(**kwargs)
        os.kill(os.getpid(), signal.SIGTERM)
        return process

    worker._start_background_process = start_then_sigterm  # type: ignore[method-assign]
    worker._install_signal_handlers()
    worker._worker_state_last_reconcile = time.monotonic()
    worker._fill_slots()

    assert worker._shutdown_requested is True
    assert [started.entry.queue_id for started in child_starter.started] == [entries[0].queue_id]
    assert queue_statuses(queue_root) == {
        entries[0].queue_id: QueueStatus.RUNNING,
        entries[1].queue_id: QueueStatus.PENDING,
        entries[2].queue_id: QueueStatus.PENDING,
    }
    assert [slot["queue_id"] for slot in _slots(queue_root)] == [entries[0].queue_id]


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_shutdown_during_admission_returns_the_claimed_row_and_its_slot(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_requested: bool,
) -> None:
    worker = make_worker(max_concurrent=2, start=child_starter, sleep=lambda _seconds: None)
    entry = _enqueue_ready(queue_root, "mol_A")
    real_dequeue = queue_worker_mod.roots.claim_entry

    def claim_then_shutdown(*args: Any, **kwargs: Any) -> Any:
        claimed = real_dequeue(*args, **kwargs)
        worker._shutdown_requested = True
        if cancel_requested:
            cancel(queue_root, entry.queue_id)
        return claimed

    monkeypatch.setattr(queue_worker_mod.roots, "claim_entry", claim_then_shutdown)
    worker._worker_state_last_reconcile = time.monotonic()

    assert worker._fill_slots() == "blocked"

    assert child_starter.started == []
    expected = QueueStatus.CANCELLED if cancel_requested else QueueStatus.PENDING
    assert queue_statuses(queue_root) == {entry.queue_id: expected}
    assert _slots(queue_root) == []


def test_shutdown_return_releases_the_slot_when_the_requeue_fails(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = make_worker(max_concurrent=2, start=child_starter, sleep=lambda _seconds: None)
    entry = _enqueue_ready(queue_root, "mol_A")
    real_dequeue = queue_worker_mod.roots.claim_entry

    def claim_then_shutdown(*args: Any, **kwargs: Any) -> Any:
        claimed = real_dequeue(*args, **kwargs)
        worker._shutdown_requested = True
        return claimed

    def failed_requeue(*_args: Any, **_kwargs: Any) -> bool:
        raise QueueLockTimeoutError("queue lock held past its deadline")

    monkeypatch.setattr(queue_worker_mod.roots, "claim_entry", claim_then_shutdown)
    monkeypatch.setattr(queue_worker_mod, "requeue_running_entry", failed_requeue)
    worker._worker_state_last_reconcile = time.monotonic()

    assert worker._fill_slots() == "blocked"

    assert child_starter.started == []
    # The row stays claimed for orphan reconciliation; the slot never leaks.
    assert queue_statuses(queue_root) == {entry.queue_id: QueueStatus.RUNNING}
    assert _slots(queue_root) == []


def test_a_fill_pass_validates_every_pending_row_once_and_each_claim_again(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # N pending rows and K free slots: one full repair (N checks) plus one
    # check of each later candidate (K - 1), instead of a full repair per slot.
    worker = make_worker(max_concurrent=3, start=child_starter, sleep=lambda _seconds: None)
    entries = [_enqueue_ready(queue_root, f"mol_{index}") for index in range(5)]
    repair = queue_worker_mod.publication_repair
    calls: list[str] = []
    real_check = repair.check_queue_publication

    def counted(cfg: Any, root: Path, entry: QueueEntry) -> Any:
        calls.append(entry.queue_id)
        return real_check(cfg, root, entry)

    monkeypatch.setattr(repair, "check_queue_publication", counted)
    worker._worker_state_last_reconcile = time.monotonic()

    assert worker._fill_slots() == "processed"

    assert len(child_starter.started) == 3
    assert len(calls) == len(entries) + (3 - 1)


def _replace_job_dir(reaction_dir: Path) -> None:
    """Move a bound job directory away and create a new one at the same path."""
    reaction_dir.rename(reaction_dir.with_name(f"{reaction_dir.name}.moved"))
    reaction_dir.mkdir()


def test_every_candidate_is_validated_after_it_is_selected(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
) -> None:
    # The full repair passes A, B and C; A starts. B and C then have their
    # job directories replaced. B's own check fences it terminally, and C,
    # the next candidate, must be checked again rather than claimed on the
    # strength of the check at the start of the pass.
    worker = make_worker(max_concurrent=2, start=child_starter, sleep=lambda _seconds: None)
    first, second, third = (_enqueue_ready(queue_root, f"mol_{name}") for name in "ABC")

    def start_then_replace(**kwargs: Any) -> Any:
        process = ChildStarter.__call__(child_starter, **kwargs)
        if len(child_starter.started) == 1:
            _replace_job_dir(queue_root / "mol_B")
            _replace_job_dir(queue_root / "mol_C")
        return process

    worker._start_background_process = start_then_replace  # type: ignore[method-assign]
    worker._worker_state_last_reconcile = time.monotonic()

    worker._fill_slots()

    assert [started.entry.queue_id for started in child_starter.started] == [first.queue_id]
    statuses = queue_statuses(queue_root)
    assert statuses[first.queue_id] == QueueStatus.RUNNING
    assert statuses[second.queue_id] == QueueStatus.FAILED
    assert statuses[third.queue_id] == QueueStatus.FAILED
    assert {entry.queue_id: entry.error for entry in list_queue(queue_root)}[third.queue_id] == (
        "queue_publication_job_dir_invalid:job_dir_namespace_or_identity_changed"
    )
    # The slot reserved for B is released; only A's slot remains.
    assert [slot["queue_id"] for slot in _slots(queue_root)] == [first.queue_id]


def test_a_refused_first_candidate_spends_the_full_repair_result(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The full repair passes A and B. Before the first candidate is selected,
    # A's row changes (so A is checked on its own) and both job directories
    # are replaced. A's check fences it; B, the next candidate, must be checked
    # on its own too, not claimed on the strength of the full repair.
    worker = make_worker(max_concurrent=1, start=child_starter, sleep=lambda _seconds: None)
    first, second = (_enqueue_ready(queue_root, f"mol_{name}") for name in "AB")
    repair = queue_worker_mod.publication_repair
    real_repair_all = repair.repair_queue_publications
    real_check = repair.check_queue_publication
    checked: list[str] = []

    def repair_then_change(cfg: Any) -> Any:
        result = real_repair_all(cfg)

        def touch_first(entries: list[QueueEntry]) -> tuple[None, bool]:
            for index, entry in enumerate(entries):
                if entry.queue_id == first.queue_id:
                    entries[index] = replace(entry, metadata={**entry.metadata, "touched": True})
            return None, True

        mutate_entries(queue_root, touch_first)
        _replace_job_dir(queue_root / "mol_A")
        _replace_job_dir(queue_root / "mol_B")
        return result

    def recorded_check(cfg: Any, root: Path, entry: QueueEntry) -> Any:
        checked.append(entry.queue_id)
        return real_check(cfg, root, entry)

    monkeypatch.setattr(repair, "repair_queue_publications", repair_then_change)
    monkeypatch.setattr(repair, "check_queue_publication", recorded_check)
    worker._worker_state_last_reconcile = time.monotonic()

    worker._fill_slots()

    assert child_starter.started == []
    # The full repair's own checks come first; then each candidate alone.
    assert checked[-2:] == [first.queue_id, second.queue_id]
    statuses = queue_statuses(queue_root)
    assert statuses == {first.queue_id: QueueStatus.FAILED, second.queue_id: QueueStatus.FAILED}
    assert _slots(queue_root) == []


def test_a_withheld_candidate_is_passed_over_for_the_rest_of_the_pass(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A candidate whose own check is withheld stays pending and is not offered
    # again in the same pass; the row behind it takes the slot.
    worker = make_worker(max_concurrent=2, start=child_starter, sleep=lambda _seconds: None)
    first, second, third = (_enqueue_ready(queue_root, f"mol_{name}") for name in "ABC")
    repair = queue_worker_mod.publication_repair
    real_check = repair.check_queue_publication
    real_repair_all = repair.repair_queue_publications
    full_repair_done: list[bool] = []
    checked: list[str] = []

    def repair_all(cfg: Any) -> Any:
        result = real_repair_all(cfg)
        full_repair_done.append(True)
        return result

    def check(cfg: Any, root: Path, entry: QueueEntry) -> Any:
        if full_repair_done:
            checked.append(entry.queue_id)
            if entry.queue_id == second.queue_id:
                return repair.PublicationVerdict.WITHHELD
        return real_check(cfg, root, entry)

    monkeypatch.setattr(repair, "repair_queue_publications", repair_all)
    monkeypatch.setattr(repair, "check_queue_publication", check)
    worker._worker_state_last_reconcile = time.monotonic()

    worker._fill_slots()

    assert [started.entry.queue_id for started in child_starter.started] == [
        first.queue_id,
        third.queue_id,
    ]
    assert checked == [second.queue_id, third.queue_id]
    assert queue_statuses(queue_root)[second.queue_id] == QueueStatus.PENDING


def test_a_lost_claim_validates_the_next_candidate_before_claiming_it(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first candidate of a pass relies on the full repair. When its claim
    # is lost, the next candidate is checked on its own before it is claimed.
    worker = make_worker(max_concurrent=1, start=child_starter, sleep=lambda _seconds: None)
    first, second = (_enqueue_ready(queue_root, f"mol_{name}") for name in "AB")
    repair = queue_worker_mod.publication_repair
    real_check = repair.check_queue_publication
    real_repair_all = repair.repair_queue_publications
    full_repair_done: list[bool] = []
    events: list[str] = []
    claim_tokens: list[object] = []
    real_claim = queue_worker_mod.roots.claim_entry

    def repair_all(cfg: Any) -> Any:
        result = real_repair_all(cfg)
        full_repair_done.append(True)
        return result

    def check(cfg: Any, root: Path, entry: QueueEntry) -> Any:
        if full_repair_done:
            events.append(f"check:{entry.queue_id}")
        return real_check(cfg, root, entry)

    def claim(cfg: Any, entry: QueueEntry) -> Any:
        [slot] = _slots(queue_root)
        claim_tokens.append(slot["token"])
        events.append(f"claim:{entry.queue_id}")
        if entry.queue_id == first.queue_id:
            cancel(queue_root, first.queue_id)
        return real_claim(cfg, entry)

    monkeypatch.setattr(repair, "repair_queue_publications", repair_all)
    monkeypatch.setattr(repair, "check_queue_publication", check)
    monkeypatch.setattr(queue_worker_mod.roots, "claim_entry", claim)
    worker._worker_state_last_reconcile = time.monotonic()

    worker._fill_slots()

    assert events == [
        f"claim:{first.queue_id}",
        f"check:{second.queue_id}",
        f"claim:{second.queue_id}",
    ]
    [active] = _slots(queue_root)
    assert claim_tokens == [active["token"], active["token"]]
    assert [started.entry.queue_id for started in child_starter.started] == [second.queue_id]


def test_lost_claim_releases_reservation_if_next_validation_raises(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = make_worker(max_concurrent=1, start=child_starter)
    first, second = (_enqueue_ready(queue_root, f"mol_{name}") for name in "AB")
    repair = queue_worker_mod.publication_repair

    def fail_validation(cfg: Any, root: Path, entry: QueueEntry) -> None:
        assert entry.queue_id == second.queue_id
        assert len(_slots(queue_root)) == 1
        raise QueueLockTimeoutError("validation timed out")

    def lose_claim(cfg: Any, entry: QueueEntry) -> None:
        assert entry.queue_id == first.queue_id
        monkeypatch.setattr(repair, "check_queue_publication", fail_validation)
        return None

    monkeypatch.setattr(queue_worker_mod.roots, "claim_entry", lose_claim)
    with pytest.raises(QueueLockTimeoutError, match="validation timed out"):
        worker._fill_slots()

    assert _slots(queue_root) == []
    assert child_starter.started == []
    assert queue_statuses(queue_root) == {
        first.queue_id: QueueStatus.PENDING,
        second.queue_id: QueueStatus.PENDING,
    }


def test_a_direct_admission_always_runs_the_full_repair(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = make_worker(max_concurrent=2, start=child_starter, sleep=lambda _seconds: None)
    _enqueue_ready(queue_root, "mol_A")
    full_repairs: list[bool] = []
    real_repair_all = queue_worker_mod.publication_repair.repair_queue_publications

    def repair_all(cfg: Any) -> Any:
        full_repairs.append(True)
        return real_repair_all(cfg)

    monkeypatch.setattr(
        queue_worker_mod.publication_repair, "repair_queue_publications", repair_all
    )
    worker._fill_slots(max_new_jobs=1)
    worker._admit_next()

    assert len(full_repairs) == 2


@pytest.mark.parametrize("claim", ["lost", "raises"])
def test_admission_pass_releases_the_slot_when_the_claim_fails(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    claim: str,
) -> None:
    worker = make_worker(start=child_starter, sleep=lambda _seconds: None)
    entry = _enqueue_ready(queue_root, "mol_A")

    released: list[str] = []
    release = worker._release_admission_slot

    def record_release(token: str) -> bool:
        released.append(token)
        return release(token)

    monkeypatch.setattr(worker, "_release_admission_slot", record_release)

    def failed_claim(*_args: Any, **_kwargs: Any) -> None:
        if claim == "raises":
            raise QueueLockTimeoutError("queue lock held past its deadline")
        return None

    monkeypatch.setattr(queue_worker_mod.roots, "claim_entry", failed_claim)

    if claim == "raises":
        with pytest.raises(QueueLockTimeoutError):
            _admission_pass(worker)
    else:
        _admission_pass(worker)

    assert queue_statuses(queue_root) == {entry.queue_id: QueueStatus.PENDING}
    assert len(released) == 1
    assert _slots(queue_root) == []
    assert child_starter.started == []


def test_start_job(worker: OrcaQueueWorker, fake_popen: list[SpawnCall], queue_root: Path) -> None:
    entry = QueueEntry(
        queue_id="q_test",
        app_name="orca_auto_orca",
        task_id="task_test_123",
        task_kind="orca_run_inp",
        engine="orca",
        metadata={
            "reaction_dir": str(queue_root / "mol_A"),
            "force": False,
            "worker_log": "/tmp/unsafe-worker.log",
        },
    )
    token = reserve_slot(
        admission_dir(queue_root), worker.max_concurrent, source="queue_worker", state="reserved"
    )
    assert token is not None

    worker._start_job(queue_root, entry, admission_token=token)

    assert "q_test" in worker._running
    [spawned] = fake_popen
    assert worker._running["q_test"].process is spawned.process
    log_path = (queue_root / "logs" / "q_test.log").resolve()
    assert spawned.log_path == log_path
    assert log_path.exists()
    command = spawned.args
    assert "orca_auto.orca.commands.worker_child" in command
    assert "--engine" not in command
    assert _command_arg(command, "--queue-root") == str(queue_root)
    assert _command_arg(command, "--queue-id") == "q_test"
    assert _command_arg(command, "--admission-token") == token
    assert "--reaction-dir" not in command


def test_start_job_prefers_queue_metadata_for_tracking(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(start=child_starter)
    reaction_dir = queue_root / "mol_meta"
    reaction_dir.mkdir()
    selected_inp = reaction_dir / "rxn.inp"
    # Derived from this input the job would be an "opt" of molecule "rxn";
    # the queue row carries a different identity, which must win.
    selected_inp.write_text("! Opt\n", encoding="utf-8")
    entry = QueueEntry(
        queue_id="q_meta",
        app_name="orca_auto_orca",
        task_id="task_meta_123",
        task_kind="orca_run_inp",
        engine="orca",
        metadata={
            "reaction_dir": str(reaction_dir),
            "force": False,
            "selected_inp": str(selected_inp),
            "selected_input_xyz": str(selected_inp),
            "job_type": "freq",
            "molecule_key": "queue-H2",
            "resource_request": {"max_cores": 4, "max_memory_gb": 12},
            "resource_actual": {"max_cores": 3, "max_memory_gb": 11},
        },
    )
    token = reserve_slot(
        admission_dir(queue_root), worker.max_concurrent, source="queue_worker", state="reserved"
    )
    assert token is not None

    worker._start_job(queue_root, entry, admission_token=token)

    record = job_record(queue_root, "task_meta_123")
    assert record is not None
    assert record["status"] == "running"
    assert Path(record["original_run_dir"]) == reaction_dir.resolve()
    assert record["job_type"] == "orca_freq"
    assert record["selected_input_xyz"] == str(selected_inp)
    assert record["molecule_key"] == "queue-H2"
    assert record["resource_request"] == {"max_cores": 4, "max_memory_gb": 12}
    assert record["resource_actual"] == {"max_cores": 3, "max_memory_gb": 11}


def test_start_job_oserror(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    child_starter.error = OSError("spawn failed")
    worker = make_worker(start=child_starter)
    rxn = queue_root / "mol_err"
    rxn.mkdir()
    entry = enqueue(queue_root, str(rxn))
    token = reserve_job_slot(admission_dir(queue_root), worker.max_concurrent, entry, rxn)
    claim_next_entry(queue_root)

    assert worker._start_job(queue_root, entry, admission_token=token) is False

    assert entry.queue_id not in worker._running
    assert len(list_slots(admission_dir(queue_root))) == 0
    [failed] = list_queue(queue_root)
    assert (failed.status, failed.error) == (QueueStatus.FAILED, "spawn failed")


def test_start_job_attach_error_releases_slot_and_terminates_process(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    fake_children: FakeChildren,
    queue_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The slot vanished between reservation and attach (an operator cleared
    # the admission file): the child must not run without admission.
    worker = make_worker(start=child_starter)
    rxn = queue_root / "mol_attach_err"
    rxn.mkdir()
    entry = enqueue(queue_root, str(rxn))
    token = reserve_job_slot(admission_dir(queue_root), worker.max_concurrent, entry, rxn)
    claim_next_entry(queue_root)
    release_slot(admission_dir(queue_root), token)
    release_calls: list[str] = []
    real_release = worker._release_admission_slot

    def counted_release(admission_token: str) -> object:
        release_calls.append(admission_token)
        return real_release(admission_token)

    monkeypatch.setattr(worker, "_release_admission_slot", counted_release)

    assert worker._start_job(queue_root, entry, admission_token=token) is False

    assert entry.queue_id not in worker._running
    [started] = child_starter.started
    assert fake_children.stopped(started.process)
    assert len(list_slots(admission_dir(queue_root))) == 0
    [updated] = list_queue(queue_root)
    assert updated.status == QueueStatus.FAILED
    # Handled exactly once: the specific refusal reason survives and the slot
    # is released once (a second release of the same token would return False).
    assert updated.error == "admission_slot_missing"
    assert release_calls == [token]


def test_start_error_does_not_fail_replacement_generation(
    worker: OrcaQueueWorker, queue_root: Path
) -> None:
    rxn = queue_root / "mol_start_error_replacement"
    rxn.mkdir()
    selected = enqueue(queue_root, str(rxn), task_id="task-a")
    running = claim_next_entry(queue_root)
    assert running is not None
    token = reserve_job_slot(admission_dir(queue_root), 2, selected, rxn)
    replacement = replace(running, task_id="task-b")
    save_entries_core(queue_root, [replacement])

    worker._mark_entry_failed_and_release(queue_root, running, token, error="worker start failed")

    [durable] = list_queue(queue_root)
    assert (durable.task_id, durable.status) == ("task-b", QueueStatus.RUNNING)
    assert len(list_slots(admission_dir(queue_root))) == 0


def test_fill_slots_starts_pending_jobs(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(start=child_starter)
    rxn = queue_root / "mol_A"
    rxn.mkdir()
    entry = enqueue(queue_root, str(rxn), metadata=current_orca_queue_metadata(rxn))

    worker._fill_slots()

    assert list(worker._running) == [entry.queue_id]
    assert queue_statuses(queue_root) == {entry.queue_id: QueueStatus.RUNNING}


def test_fill_slots_does_not_reclaim_a_row_whose_previous_job_is_still_tracked(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    # A child stopped by an external SIGTERM requeues its own row for resume
    # and only then exits; the requeue is applied directly here. Until the
    # parent has seen that exit and released the slot, the row must not start
    # a second job under the same queue id: that would replace the tracked
    # job and strand its admission slot.
    worker = make_worker(start=child_starter)
    rxn = queue_root / "mol_requeued"
    rxn.mkdir()
    entry = enqueue(queue_root, str(rxn), metadata=current_orca_queue_metadata(rxn))
    behind = queue_root / "mol_behind"
    behind.mkdir()

    worker._fill_slots()
    tracked = worker._running[entry.queue_id]
    assert queue_worker_mod.requeue_running_entry(queue_root, entry.queue_id)
    behind_entry = enqueue(queue_root, str(behind), metadata=current_orca_queue_metadata(behind))

    worker._fill_slots()

    assert len(child_starter.started) == 2
    assert worker._running[entry.queue_id] is tracked
    statuses = queue_statuses(queue_root)
    assert statuses[entry.queue_id] == QueueStatus.PENDING
    # The row behind it is unaffected and takes the free slot.
    assert statuses[behind_entry.queue_id] == QueueStatus.RUNNING
    assert worker._running[behind_entry.queue_id].process is child_starter.started[1].process


def test_fill_slots_with_only_a_tracked_pending_row_leaves_admission_untouched(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(start=child_starter)
    rxn = queue_root / "mol_requeued_only"
    rxn.mkdir()
    entry = enqueue(queue_root, str(rxn), metadata=current_orca_queue_metadata(rxn))
    worker._fill_slots()
    assert queue_worker_mod.requeue_running_entry(queue_root, entry.queue_id)
    before = admission_file_identity(admission_dir(queue_root))

    status = worker._fill_slots()

    assert status == "idle"
    assert admission_file_identity(admission_dir(queue_root)) == before
    assert len(child_starter.started) == 1
    [row] = list_queue(queue_root)
    assert row.status == QueueStatus.PENDING


def test_fill_slots_attaches_queue_identity_to_reserved_slot(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(max_concurrent=1, start=child_starter)
    rxn = queue_root / "mol_identity"
    rxn.mkdir()
    entry = enqueue(queue_root, str(rxn), metadata=current_orca_queue_metadata(rxn))

    worker._fill_slots()

    [slot] = list_slots(admission_dir(queue_root))
    [started] = child_starter.started
    assert slot.queue_id == entry.queue_id
    assert slot.app_name == entry.app_name
    assert slot.task_id == entry.task_id
    assert slot.state == "active"
    assert slot.owner_pid == started.process.pid
    assert slot.work_dir == str(rxn)


def test_fill_slots_preserves_task_id_across_slot_and_worker_handoff(
    make_worker: Callable[..., OrcaQueueWorker], fake_popen: list[SpawnCall], queue_root: Path
) -> None:
    worker = make_worker(max_concurrent=1)
    rxn = queue_root / "mol_task_identity"
    rxn.mkdir()
    entry = enqueue(
        queue_root,
        str(rxn),
        task_id="orca_task_preserved_123",
        metadata=current_orca_queue_metadata(rxn),
    )
    assert entry.queue_id != entry.task_id

    worker._fill_slots()

    [slot] = list_slots(admission_dir(queue_root))
    assert slot.queue_id == entry.queue_id
    assert slot.task_id == entry.task_id
    assert slot.queue_id != slot.task_id
    [spawned] = fake_popen
    assert spawned.log_path == (queue_root / "logs" / f"{entry.queue_id}.log").resolve()
    assert _command_arg(spawned.args, "--admission-token") == slot.token
    assert _command_arg(spawned.args, "--queue-id") == entry.queue_id
    assert "--admission-task-id" not in spawned.args
    assert "--admission-app-name" not in spawned.args


def test_fill_slots_respects_max_concurrent(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(max_concurrent=1, start=child_starter)
    for name in ("a", "b"):
        d = queue_root / name
        d.mkdir()
        enqueue(queue_root, str(d), metadata=current_orca_queue_metadata(d))

    worker._fill_slots()

    assert len(worker._running) == 1
    assert sorted(queue_statuses(queue_root).values(), key=str) == [
        QueueStatus.PENDING,
        QueueStatus.RUNNING,
    ]


def test_fill_slots_fills_all_available_capacity(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(max_concurrent=3, start=child_starter)
    for name in ("p1", "p2", "p3", "p4"):
        reaction_dir = queue_root / name
        reaction_dir.mkdir()
        enqueue(queue_root, str(reaction_dir), metadata=current_orca_queue_metadata(reaction_dir))

    worker._fill_slots()

    queue_by_name = {
        Path(queue_entry_reaction_dir(entry)).name: entry.status.value
        for entry in list_queue(queue_root)
    }
    assert len(worker._running) == 3
    assert len(child_starter.started) == 3
    assert queue_by_name == {"p1": "running", "p2": "running", "p3": "running", "p4": "pending"}


def test_fill_slots_refills_immediately_after_completion(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    fake_children: FakeChildren,
    queue_root: Path,
) -> None:
    worker = make_worker(max_concurrent=1, start=child_starter)
    first_dir = queue_root / "first"
    second_dir = queue_root / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    completed_entry = enqueue(
        queue_root,
        str(first_dir),
        task_id="task_terminal_123",
        metadata=current_orca_queue_metadata(first_dir),
    )
    pending_entry = enqueue(
        queue_root, str(second_dir), metadata=current_orca_queue_metadata(second_dir)
    )
    claim_next_entry(queue_root)
    write_completed_run_state(first_dir)
    token = reserve_job_slot(
        admission_dir(queue_root), worker.max_concurrent, completed_entry, first_dir
    )
    worker._running[completed_entry.queue_id] = running_job(
        worker, completed_entry, first_dir, fake_children.spawn(exited=0), token, task_id=None
    )

    worker._check_completed_jobs()
    worker._fill_slots()

    queue_by_name = {
        Path(queue_entry_reaction_dir(entry)).name: entry.status.value
        for entry in list_queue(queue_root)
    }
    assert len(child_starter.started) == 1
    assert list(worker._running) == [pending_entry.queue_id]
    assert queue_by_name == {"first": "completed", "second": "running"}


def test_fill_slots_respects_admission_slots_without_run_lock(
    make_worker: Callable[..., OrcaQueueWorker], child_starter: ChildStarter, queue_root: Path
) -> None:
    worker = make_worker(max_concurrent=1, start=child_starter)
    queued = queue_root / "queued_only"
    queued.mkdir()
    entry = enqueue(queue_root, str(queued), metadata=current_orca_queue_metadata(queued))
    token = reserve_slot(
        worker.admission_root,
        1,
        work_dir=str(queue_root / "reserved_hold"),
        source="queue_worker",
        state="reserved",
    )
    assert token is not None

    worker._fill_slots()

    assert len(worker._running) == 0
    assert child_starter.started == []
    assert queue_statuses(queue_root) == {entry.queue_id: QueueStatus.PENDING}


def test_fill_slots_counts_existing_worker_admission_slot_once(
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    fake_children: FakeChildren,
    queue_root: Path,
) -> None:
    worker = make_worker(max_concurrent=2, start=child_starter)
    active_dir = queue_root / "already_running"
    token = reserve_slot(
        admission_dir(queue_root),
        worker.max_concurrent,
        work_dir=str(active_dir),
        queue_id="q_existing",
        source="queue_worker",
        state="reserved",
    )
    assert token is not None
    worker._running["q_existing"] = OrcaRunningJob(
        queue_root=worker.queue_root,
        queue_id="q_existing",
        reaction_dir=str(active_dir),
        process=fake_children.spawn(),
        admission_token=token,
    )
    queued = queue_root / "queued_only"
    queued.mkdir()
    enqueue(queue_root, str(queued), metadata=current_orca_queue_metadata(queued))

    worker._fill_slots()

    assert len(worker._running) == 2
    assert len(child_starter.started) == 1
