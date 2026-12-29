"""Unit tests for the shared ``settlement.settle`` sequence (stages 1–2)."""

from __future__ import annotations

import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from orca_auto.core.queue.types import QueueStatus
from orca_auto.core.utils.persistence import timestamped_token
from orca_auto.orca.execution_binding import ORCA_EXECUTION_SNAPSHOT_VERSION
from orca_auto.orca.queue import settlement, terminal_marker
from orca_auto.orca.queue.entries import TERMINAL_REPLAY_METADATA_KEY, queue_entry_generation_token
from orca_auto.orca.queue.models import TerminalReplayWorkItem
from tests.conftest import make_app_cfg, make_queue_entry


def _item(queue_id: str = "q-1") -> TerminalReplayWorkItem:
    return TerminalReplayWorkItem(
        queue_root=Path("/q"),
        queue_id=queue_id,
        reaction_dir="/runs/job",
        reaction_key="job",
        task_id="task-1",
        observed_status="completed",
        selected_inp="h2.inp",
        error="",
    )


@pytest.mark.parametrize("ordinal", [1, 2, 3])
def test_reconstructing_claimed_generation_leaves_queue_metadata_intact(
    tmp_path: Path, ordinal: int
) -> None:
    generation = "20260714-224054-959479f2"
    previous = make_queue_entry(
        reaction_dir=tmp_path,
        metadata={
            "execution_snapshot": {
                "version": ORCA_EXECUTION_SNAPSHOT_VERSION,
                "generation_name": generation,
            },
            **(
                {"recovery_rebind_count": ordinal - 1, "recovery_rebind_claim": None}
                if ordinal > 1
                else {}
            ),
        },
    )
    claimed = replace(
        previous,
        metadata={
            **previous.metadata,
            "recovery_rebind_count": ordinal,
            "recovery_rebind_claim": {
                "ordinal": ordinal,
                "source_generation_name": generation,
                "target_generation_name": "20260715-011010-12345678",
                "intent_token": timestamped_token("snapshot_intent"),
            },
        },
    )
    before = deepcopy(claimed.metadata)
    assert settlement._claimed_generation(claimed) == queue_entry_generation_token(previous)
    assert claimed.metadata == before


def test_work_item_uses_the_recorded_state_and_marker_fields_once(tmp_path: Path) -> None:
    marker = terminal_marker.terminal_replay_marker(
        reaction_dir=str(tmp_path),
        task_id="task",
        selected_inp="recorded.inp",
        status="failed",
        error="recorded failure",
    )
    entry = make_queue_entry(
        task_id="task",
        reaction_dir=tmp_path,
        status=QueueStatus.FAILED,
        error="row failure",
        metadata={TERMINAL_REPLAY_METADATA_KEY: marker, "selected_inp": "row.inp"},
    )
    with (
        patch.object(
            terminal_marker,
            "state_fingerprint_from_payload",
            wraps=terminal_marker.state_fingerprint_from_payload,
        ) as decode,
        patch.object(settlement, "load_state_generation_fingerprint") as read,
    ):
        item = settlement.work_item_for_row(tmp_path, entry)
    assert item is not None
    assert item.selected_inp == "recorded.inp"
    assert item.error == "recorded failure"
    assert item.observed_state == terminal_marker.StateGenerationFingerprint(
        present=False, readable=True
    )
    read.assert_not_called()
    decode.assert_called_once_with(marker["observed_state"])


def test_invalid_marker_is_not_replayed_but_new_work_reads_current_state(tmp_path: Path) -> None:
    entry = make_queue_entry(
        reaction_dir=tmp_path,
        status=QueueStatus.FAILED,
        metadata={TERMINAL_REPLAY_METADATA_KEY: {"version": 999}, "selected_inp": "row.inp"},
    )
    current = terminal_marker.StateGenerationFingerprint(present=True, readable=False)
    with patch.object(
        settlement, "load_state_generation_fingerprint", return_value=current
    ) as read:
        assert settlement.work_item_for_row(tmp_path, entry) is None
        read.assert_not_called()
        item = settlement.new_work_item(
            tmp_path, entry, reaction_dir=str(tmp_path), reaction_key=str(tmp_path)
        )
    read.assert_called_once_with(tmp_path.resolve())
    assert item.observed_state == current
    assert item.selected_inp == "row.inp"


def test_settle_calls_steps_in_order() -> None:
    cfg = make_app_cfg(Path("/runs"))
    item = _item()
    steps: list[str] = []

    def track_row(name: str):
        def _inner(_item: TerminalReplayWorkItem) -> TerminalReplayWorkItem:
            steps.append(name)
            return _item

        return _inner

    def track_finish(_cfg: object, _item: TerminalReplayWorkItem) -> None:
        steps.append("finish")

    with (
        patch.object(settlement, "prepare", side_effect=track_row("prepare")),
        patch.object(settlement, "bind_row", side_effect=track_row("bind")),
        patch.object(settlement, "finish", side_effect=track_finish),
    ):
        settlement.settle(
            cfg,
            item,
            has_row=True,
            retain=lambda _it: steps.append("retain"),
            release=lambda _it: steps.append("release"),
        )

    assert steps == ["prepare", "retain", "bind", "retain", "release", "finish"]


def test_settle_finish_failure_raises_publication_pending_with_cause() -> None:
    cfg = make_app_cfg(Path("/runs"))
    item = _item()
    root_exc = RuntimeError("publish failed")

    with (
        patch.object(settlement, "prepare", return_value=item),
        patch.object(settlement, "bind_row", return_value=item),
        patch.object(settlement, "finish", side_effect=root_exc),
    ):
        with pytest.raises(settlement.PublicationPending) as pending:
            settlement.settle(cfg, item, has_row=True, retain=lambda _it: None)
    assert pending.value.item is item
    assert pending.value.__cause__ is root_exc


def test_settle_release_failure_propagates_unwrapped() -> None:
    cfg = make_app_cfg(Path("/runs"))
    item = _item()
    release_exc = OSError("slot write failed")

    with (
        patch.object(settlement, "prepare", return_value=item),
        patch.object(settlement, "bind_row", return_value=item),
        patch.object(settlement, "finish") as finish,
    ):
        with pytest.raises(OSError, match="slot write failed") as caught:
            settlement.settle(
                cfg,
                item,
                has_row=True,
                retain=lambda _it: None,
                release=lambda _it: (_ for _ in ()).throw(release_exc),
            )
    assert caught.value is release_exc
    finish.assert_not_called()


def test_settle_without_row_skips_bind_and_release() -> None:
    cfg = make_app_cfg(Path("/runs"))
    item = _item()
    calls: list[str] = []

    def track_publish(_cfg: object, _item: TerminalReplayWorkItem) -> None:
        calls.append("publish")

    with (
        patch.object(settlement, "prepare", return_value=item),
        patch.object(settlement, "bind_row", side_effect=AssertionError("bind_row")),
        patch.object(settlement, "_publish", side_effect=track_publish),
        patch.object(settlement, "finish", side_effect=AssertionError("finish")),
    ):
        settlement.settle(cfg, item, has_row=False, retain=lambda _it: None)

    assert calls == ["publish"]


@pytest.mark.skipif(sys.platform == "darwin", reason="admission owner identity needs Linux boot_id")
def test_live_owner_keeps_item_on_job_until_release_succeeds(
    worker,
    fake_children,
    queue_root: Path,
) -> None:
    from orca_auto.core.admission import admission_dir
    from orca_auto.orca.queue.adapter import enqueue
    from orca_auto.orca.statuses import RunStatus
    from tests.conftest import claim_next_entry, write_run_state
    from tests.queue_worker_helpers import reserve_job_slot, running_job

    rxn = queue_root / "single_owner"
    rxn.mkdir()
    entry = enqueue(queue_root, str(rxn), task_id="task-single-owner")
    claim_next_entry(queue_root)
    write_run_state(rxn, status=RunStatus.COMPLETED, job_id=entry.task_id)
    token = reserve_job_slot(admission_dir(queue_root), worker.max_concurrent, entry, rxn)
    job = running_job(worker, entry, rxn, fake_children.spawn(exited=0), token)
    worker._running[entry.queue_id] = job
    replay = worker.replay_state.pending_replays

    with patch.object(worker, "_release_admission_slot", side_effect=OSError("slot write failed")):
        worker._check_completed_jobs()

    assert worker._running[entry.queue_id] is job
    assert job.finalization is not None and job.finalization.item is not None
    assert entry.queue_id not in replay

    with patch.object(settlement, "finish", side_effect=RuntimeError("publish failed")):
        worker._check_completed_jobs()

    assert entry.queue_id not in worker._running
    assert job.finalization is None
    assert entry.queue_id in replay


@pytest.mark.skipif(sys.platform == "win32", reason="trailing-space directory names need POSIX")
def test_cancelled_replay_of_trailing_space_legacy_dir_leaves_plain_sibling(
    tmp_path: Path,
) -> None:
    from orca_auto.orca.queue.terminal_marker import terminal_replay_marker
    from orca_auto.orca.statuses import RunStatus
    from tests.conftest import write_run_state

    plain = tmp_path / "rxn"
    legacy = tmp_path / "rxn "
    write_run_state(plain, status=RunStatus.RUNNING, job_id="task-plain")
    legacy.mkdir()
    state_file = plain / "job_state.json"
    before = state_file.read_bytes()
    marker = terminal_replay_marker(
        reaction_dir=str(legacy),
        task_id="task-legacy",
        selected_inp="",
        status="cancelled",
        error="",
    )
    assert marker["observed_state"]["present"] is False

    item = TerminalReplayWorkItem(
        queue_root=tmp_path,
        queue_id="q-legacy",
        reaction_dir=str(legacy),
        reaction_key="rxn ",
        task_id="task-legacy",
        observed_status="cancelled",
        selected_inp="",
        error="",
    )
    prepared = settlement.prepare(item)

    assert prepared.state_prepared
    assert state_file.read_bytes() == before
    assert (legacy / "job_state.json").is_file()
