"""``orca.queue.roots``: the queue root, its ORCA listing and the fenced by-id claim."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orca_auto.core.queue import persistence as queue_persistence
from orca_auto.core.queue import store as queue_store
from orca_auto.core.queue.publication import (
    QUEUE_RECORD_SYNC_COMPLETE,
    QUEUE_RECORD_SYNC_KEY,
)
from orca_auto.core.queue.types import QueueEntry, QueueStatus
from orca_auto.orca.config import AppConfig
from orca_auto.orca.queue import roots
from tests.conftest import make_app_cfg


def _cfg(tmp_path: Path) -> AppConfig:
    return make_app_cfg(tmp_path)


def _internal_entry(engine: str, queue_id: str) -> QueueEntry:
    task_kind = {"orca": "orca_run_inp"}.get(engine, f"{engine}_run")
    return QueueEntry(
        queue_id=queue_id,
        app_name=f"orca_auto_{engine}",
        task_id=f"{engine}-task-{queue_id}",
        task_kind=task_kind,
        engine=engine,
        metadata={QUEUE_RECORD_SYNC_KEY: QUEUE_RECORD_SYNC_COMPLETE},
    )


def test_queue_root_is_the_resolved_runs_root(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    cfg = make_app_cfg(runs_root)

    assert roots.queue_root(cfg) == runs_root.resolve()
    # Listing and previewing never create a missing root.
    assert roots.list_orca_rows(cfg) == []
    assert roots.peek_next_entry(cfg) is None
    assert not runs_root.exists()


def test_listing_holds_only_orca_rows(tmp_path: Path) -> None:
    own_entry = _internal_entry("orca", "own")
    queue_persistence.save_entries(tmp_path, [_internal_entry("other", "foreign"), own_entry])

    assert roots.list_orca_rows(_cfg(tmp_path)) == [own_entry]


def test_pending_preview_keeps_running_and_terminal_rows_visible_to_recovery(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    running = replace(_internal_entry("orca", "active"), status=QueueStatus.RUNNING)
    failed = replace(_internal_entry("orca", "failed"), status=QueueStatus.FAILED)
    pending = _internal_entry("orca", "pending")
    queue_persistence.save_entries(
        tmp_path, [running, failed, _internal_entry("other", "foreign"), pending]
    )

    assert roots.list_orca_rows(cfg, status_filter="pending") == [pending]
    assert roots.peek_next_entry(cfg) == pending
    assert roots.list_orca_rows(cfg) == [running, failed, pending]


def test_peek_preserves_selection_without_dequeuing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own_entry = replace(_internal_entry("orca", "own"), priority=1)
    fallback_entry = replace(_internal_entry("orca", "fallback"), priority=5)
    foreign_entry = replace(_internal_entry("other", "foreign"), priority=0)
    queue_persistence.save_entries(tmp_path, [fallback_entry, foreign_entry, own_entry])

    def unexpected_dequeue(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("preview must not dequeue a row")

    monkeypatch.setattr(roots, "dequeue_entry_if_pending", unexpected_dequeue)

    assert roots.peek_next_entry(_cfg(tmp_path)) == own_entry
    assert [entry.status.value for entry in queue_store.list_queue(tmp_path)] == ["pending"] * 3


def test_dequeue_claims_the_previewed_row_by_id_fenced_on_that_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    winner = replace(_internal_entry("orca", "winner"), priority=1)
    later = replace(_internal_entry("orca", "later"), priority=9)
    foreign = replace(_internal_entry("other", "foreign"), priority=0)
    queue_persistence.save_entries(tmp_path, [foreign, later, winner])
    claimed: list[tuple[Path, str, Any]] = []

    def dequeue_by_id(claim_root: Path, queue_id: str, *, expected_entry: Any) -> Any:
        claimed.append((claim_root, queue_id, expected_entry))
        return expected_entry

    monkeypatch.setattr(roots, "dequeue_entry_if_pending", dequeue_by_id)

    assert roots.peek_next_entry(_cfg(tmp_path)) == winner
    assert roots.dequeue_next_entry(_cfg(tmp_path)) == (tmp_path, winner)
    assert claimed == [(tmp_path, "winner", winner)]


def test_dequeue_returns_none_when_the_previewed_row_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue_persistence.save_entries(tmp_path, [_internal_entry("orca", "pending")])
    monkeypatch.setattr(roots, "dequeue_entry_if_pending", lambda *_args, **_kwargs: None)

    assert roots.dequeue_next_entry(_cfg(tmp_path)) is None


def test_claim_entry_claims_the_row_without_listing_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview = _internal_entry("orca", "previewed")
    queue_persistence.save_entries(tmp_path, [preview])
    cfg = _cfg(tmp_path)
    assert roots.peek_next_entry(cfg) == preview
    monkeypatch.setattr(
        roots,
        "list_orca_rows",
        lambda *_args: pytest.fail("a claim by id must not list the queue"),
    )

    result = roots.claim_entry(cfg, preview)

    assert result is not None
    assert result[0] == tmp_path
    assert (result[1].queue_id, result[1].status.value) == ("previewed", "running")


def test_claim_entry_never_substitutes_another_row_for_a_lost_one(tmp_path: Path) -> None:
    # The caller validated ``lost``; the row behind it was not validated, so a
    # lost claim returns to the caller instead of claiming ``behind``.
    lost = replace(_internal_entry("orca", "lost"), priority=1)
    behind = replace(_internal_entry("orca", "behind"), priority=5)
    queue_persistence.save_entries(tmp_path, [lost, behind])
    cfg = _cfg(tmp_path)
    assert roots.peek_next_entry(cfg) == lost
    # Cancelled between the preview and the claim.
    queue_persistence.save_entries(tmp_path, [replace(lost, cancel_requested=True), behind])

    assert roots.claim_entry(cfg, lost) is None

    statuses = {entry.queue_id: entry.status.value for entry in queue_store.list_queue(tmp_path)}
    assert statuses == {"lost": "pending", "behind": "pending"}


def test_claim_entry_is_fenced_on_the_row_generation(tmp_path: Path) -> None:
    preview = _internal_entry("orca", "same-id")
    replacement = replace(preview, task_id="orca-task-replacement")
    queue_persistence.save_entries(tmp_path, [replacement])

    # The stale generation is refused under the lock, and the replacement
    # generation under the same id is not claimed in its place.
    assert roots.claim_entry(_cfg(tmp_path), preview) is None
    assert [entry.status.value for entry in queue_store.list_queue(tmp_path)] == ["pending"]


def test_skip_predicate_steers_both_the_preview_and_the_by_id_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tracked = _internal_entry("orca", "queue-tracked")
    behind = _internal_entry("orca", "queue-behind")
    foreign = _internal_entry("other", "queue-foreign")
    queue_persistence.save_entries(tmp_path, [foreign, tracked, behind])
    claimed: list[tuple[str, Any]] = []

    def dequeue_by_id(_root: Path, queue_id: str, *, expected_entry: Any) -> Any:
        claimed.append((queue_id, expected_entry))
        return expected_entry

    monkeypatch.setattr(roots, "dequeue_entry_if_pending", dequeue_by_id)

    def skip(entry: Any) -> bool:
        # The listing holds ORCA rows only, so a foreign row never reaches it.
        assert entry.queue_id != foreign.queue_id
        return bool(entry.queue_id == tracked.queue_id)

    cfg = _cfg(tmp_path)
    assert roots.peek_next_entry(cfg, skip_entry_fn=skip) == behind
    assert roots.dequeue_next_entry(cfg, skip_entry_fn=skip) == (tmp_path, behind)
    assert claimed == [("queue-behind", behind)]
    assert roots.peek_next_entry(cfg, skip_entry_fn=lambda _entry: True) is None
    assert roots.peek_next_entry(cfg) == tracked
