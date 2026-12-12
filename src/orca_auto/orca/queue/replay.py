"""The ORCA restart replay pipeline: which terminal generations to settle, and their owners.

``reconcile_terminal_replays`` collects durable replay markers, drops superseded
items, selects one owner generation per reaction directory, and settles each
observed terminal row through ``settlement.settle``. Callers pass ``cfg`` and
``replay_state`` explicitly; the worker that owns that state is ``queue/worker.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from orca_auto.core.queue.types import QueueEntry

from ..config import AppConfig
from . import roots, settlement
from .entries import ACTIVE_STATUSES, TERMINAL_STATUSES, queue_entry_reaction_dir
from .models import OrcaWorkerReplayState, TerminalReplayWorkItem
from .terminal_marker import (
    StateGenerationFingerprint,
    TerminalReplayMarkerKind,
    load_state_generation_fingerprint,
    terminal_replay_is_fence_only,
    terminal_replay_marker_kind,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReactionGenerationRow:
    owner: str
    task_id: str
    status: str
    transitioned_from_active: bool = False
    pending_replay: bool = False
    # Enqueued after every generation the previous poll saw had already closed.
    new_since_previous_poll: bool = False

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES


def _choose_owner(
    candidates: list[ReactionGenerationRow],
    *,
    previous_owner: str | None,
) -> str | None:
    """One agreeing owner, the previous owner if it is still a candidate, else the lowest id.

    A single candidate is that owner. Several candidates keep ``previous_owner``
    when it is one of them, otherwise the lowest owner id when they share one
    non-empty task id. Mixed or blank task ids are ambiguous.
    """
    if len(candidates) == 1:
        return candidates[0].owner
    if previous_owner is not None and any(row.owner == previous_owner for row in candidates):
        return previous_owner
    task_ids = {row.task_id for row in candidates}
    if len(task_ids) == 1 and "" not in task_ids:
        return min(row.owner for row in candidates)
    return None


def _owner_for_observed_transition(
    rows: list[ReactionGenerationRow],
    transition_rows: list[ReactionGenerationRow],
    *,
    previous_owner: str | None,
    artifacts: StateGenerationFingerprint,
) -> str | None:
    """An observed transition outranks a stale state left by the preceding generation.

    When the state names a job, a transition of that job wins. Otherwise a
    generation enqueued since the previous poll owns the artifacts. With no
    job id, the transition rows themselves decide.
    """
    job_id = artifacts.job_id
    if job_id:
        matching = [row for row in transition_rows if row.task_id == job_id]
        if matching:
            return _choose_owner(matching, previous_owner=previous_owner)
        newer = [row for row in rows if row.task_id == job_id and row.new_since_previous_poll]
        if newer:
            return _choose_owner(newer, previous_owner=previous_owner)
    return _choose_owner(transition_rows, previous_owner=previous_owner)


def _owner_without_job_id(
    rows: list[ReactionGenerationRow],
    *,
    previous_owner: str | None,
) -> str | None:
    """Pending replay, else the only row, else rows that share one non-empty task id."""
    pending_rows = [row for row in rows if row.pending_replay]
    if pending_rows:
        selected = _choose_owner(pending_rows, previous_owner=previous_owner)
        if selected is not None:
            return selected
    task_ids = {row.task_id for row in rows}
    if len(rows) == 1 or (len(task_ids) == 1 and "" not in task_ids):
        return _choose_owner(rows, previous_owner=previous_owner)
    return None


def _select_generation_owner(
    rows: list[ReactionGenerationRow],
    *,
    previous_owner: str | None,
    previous_owner_was_active: bool,
    artifacts: StateGenerationFingerprint,
) -> str | None:
    # A live generation fences the directory. Several live rows are ambiguous:
    # timestamps, the previous owner, and a shared task id do not break that tie.
    active_rows = [row for row in rows if row.active]
    if active_rows:
        return active_rows[0].owner if len(active_rows) == 1 else None

    transition_rows = [
        row
        for row in rows
        if row.transitioned_from_active
        or (row.owner == previous_owner and previous_owner_was_active)
    ]
    if transition_rows:
        return _owner_for_observed_transition(
            rows,
            transition_rows,
            previous_owner=previous_owner,
            artifacts=artifacts,
        )

    if not artifacts.readable:
        return None
    # State is authoritative. A mismatching job id means these rows do not own it.
    if artifacts.job_id:
        return _choose_owner(
            [row for row in rows if row.task_id == artifacts.job_id],
            previous_owner=previous_owner,
        )
    return _owner_without_job_id(rows, previous_owner=previous_owner)


def _same_terminal_generation(
    existing: TerminalReplayWorkItem,
    new_item: TerminalReplayWorkItem,
) -> bool:
    return existing.task_id == new_item.task_id and existing.reaction_key == new_item.reaction_key


def _terminal_marker_blocks_replay(entry: QueueEntry) -> bool:
    """Fence-only and invalid markers own no run generation and are not replayed."""
    return terminal_replay_is_fence_only(entry) or (
        terminal_replay_marker_kind(entry) is TerminalReplayMarkerKind.INVALID_OR_UNSUPPORTED
    )


def _collect_durable_terminal_replays(
    queue_root: Path,
    after_entries: list[QueueEntry],
    pending_replays: dict[str, TerminalReplayWorkItem],
    previously_blocked_markers: set[str],
) -> set[str]:
    blocked_marker_keys: set[str] = set()
    for entry in after_entries:
        if entry.status.value not in TERMINAL_STATUSES:
            continue
        queue_id = entry.queue_id
        marker_kind = terminal_replay_marker_kind(entry)
        if marker_kind is TerminalReplayMarkerKind.INVALID_OR_UNSUPPORTED:
            blocked_marker_keys.add(queue_id)
            if queue_id not in previously_blocked_markers:
                logger.error(
                    "ORCA terminal replay is repair-blocked by an invalid or unsupported "
                    "durable marker; retaining the queue generation from clear/force: "
                    "queue_id=%s queue_root=%s",
                    queue_id,
                    queue_root,
                )
            continue
        if marker_kind is not TerminalReplayMarkerKind.VALID:
            continue
        reaction_key = settlement.reaction_dir_key(entry)
        if reaction_key is None:
            continue
        durable_item = settlement.new_work_item(
            queue_root,
            entry,
            reaction_dir=queue_entry_reaction_dir(entry),
            reaction_key=reaction_key,
        )
        existing_item = pending_replays.get(queue_id)
        if existing_item is None or not _same_terminal_generation(existing_item, durable_item):
            pending_replays[queue_id] = durable_item
    return blocked_marker_keys


def _drop_superseded_terminal_replays(
    pending_replays: dict[str, TerminalReplayWorkItem],
) -> set[str]:
    superseded_replay_keys: set[str] = set()
    for key, item in list(pending_replays.items()):
        if not settlement.is_superseded(item):
            continue
        # Revalidate before owner selection, or a newer identity makes selection
        # return None and strands the prepared snapshot in the pending map.
        try:
            settlement.clear_marker(item)
        except Exception:
            logger.exception(
                "Failed to clear superseded ORCA terminal replay marker: %s",
                item.queue_id,
            )
            continue
        pending_replays.pop(key, None)
        superseded_replay_keys.add(key)
    return superseded_replay_keys


def _select_replay_generation_owners(
    after_entries: list[QueueEntry],
    before_statuses: Mapping[str, str],
    previous_statuses: Mapping[str, str],
    pending_replays: dict[str, TerminalReplayWorkItem],
    replay_state: OrcaWorkerReplayState,
) -> tuple[set[str], dict[str, str], set[str]]:
    generation_rows: dict[str, list[ReactionGenerationRow]] = {}
    current_generation_keys: set[str] = set()
    for entry in after_entries:
        reaction_key = settlement.reaction_dir_key(entry)
        if reaction_key is None:
            continue
        owner = entry.queue_id
        before_status = before_statuses.get(owner, "")
        pending_item = pending_replays.get(owner)
        current_generation_keys.add(owner)
        if entry.status.value in TERMINAL_STATUSES and _terminal_marker_blocks_replay(entry):
            # Fences and invalid markers own no generation and cannot be bypassed.
            pending_replays.pop(owner, None)
            continue
        generation_rows.setdefault(reaction_key, []).append(
            ReactionGenerationRow(
                owner=owner,
                task_id=entry.task_id,
                status=entry.status.value,
                # An unprepared snapshot keeps its active -> terminal edge. Once
                # preparation succeeds, state identity supersedes a mismatch.
                transitioned_from_active=(
                    before_status in ACTIVE_STATUSES
                    or (pending_item is not None and not pending_item.state_prepared)
                ),
                pending_replay=pending_item is not None,
                new_since_previous_poll=owner not in previous_statuses,
            )
        )
    for key, item in pending_replays.items():
        if key in current_generation_keys:
            continue
        generation_rows.setdefault(item.reaction_key, []).append(
            ReactionGenerationRow(
                owner=key,
                task_id=item.task_id,
                status=item.resolved_status or item.observed_status,
                pending_replay=True,
            )
        )

    previous_owners = replay_state.generation_owners
    previous_owner_active = replay_state.generation_owner_active
    latest_generation_by_reaction: dict[str, str] = {}
    latest_owner_active: dict[str, bool] = {}
    superseded_generation_keys: set[str] = set()
    for reaction_key, rows in generation_rows.items():
        previous_owner = previous_owners.get(reaction_key)
        artifacts = load_state_generation_fingerprint(Path(reaction_key))
        if not artifacts.readable:
            logger.warning("Failing closed on unreadable ORCA state generation: %s", reaction_key)
        selected_owner = _select_generation_owner(
            rows,
            previous_owner=previous_owner,
            previous_owner_was_active=bool(previous_owner_active.get(reaction_key, False)),
            artifacts=artifacts,
        )
        if selected_owner is None:
            continue
        latest_generation_by_reaction[reaction_key] = selected_owner
        selected_row = next(row for row in rows if row.owner == selected_owner)
        latest_owner_active[reaction_key] = selected_row.active
        if selected_row.new_since_previous_poll:
            # Generations already closed before this owner was enqueued cannot own the artifacts.
            superseded_generation_keys.update(
                row.owner for row in rows if not row.new_since_previous_poll
            )
    replay_state.generation_owners = latest_generation_by_reaction
    replay_state.generation_owner_active = latest_owner_active
    return current_generation_keys, latest_generation_by_reaction, superseded_generation_keys


def _replay_current_terminal_entries(
    cfg: AppConfig,
    queue_root: Path,
    after_entries: list[QueueEntry],
    before_statuses: Mapping[str, str],
    previous_statuses: Mapping[str, str],
    previous_retry_keys: set[str],
    pending_replays: dict[str, TerminalReplayWorkItem],
    superseded_replay_keys: set[str],
    latest_generation_by_reaction: Mapping[str, str],
    previously_stalled_keys: set[str],
) -> tuple[dict[str, str], set[str], set[str]]:
    """Replay each observed terminal row; return the new cursor, the rows to retry
    and the rows whose replay was skipped on consecutive passes."""
    after_statuses: dict[str, str] = {}
    retry_keys: set[str] = set()
    stalled_keys: set[str] = set()
    for entry in after_entries:
        queue_id = entry.queue_id
        status = entry.status.value
        after_statuses[queue_id] = status
        if (
            status not in TERMINAL_STATUSES
            or _terminal_marker_blocks_replay(entry)
            or queue_id in superseded_replay_keys
        ):
            # Not retried. A superseded row's newer generation identity is definitive.
            pending_replays.pop(queue_id, None)
            continue
        # A terminal row first seen at startup is closed history. Require a
        # snapshot, a prior retry, or an observed transition before replaying.
        if (
            queue_id not in pending_replays
            and queue_id not in previous_retry_keys
            and before_statuses.get(queue_id) not in ACTIVE_STATUSES
            and previous_statuses.get(queue_id) not in ACTIVE_STATUSES
        ):
            continue
        reaction_dir = queue_entry_reaction_dir(entry)
        if not reaction_dir:
            continue
        reaction_key = settlement.reaction_dir_key(entry) or ""
        selected_owner = latest_generation_by_reaction.get(reaction_key)
        if selected_owner != queue_id:
            if queue_id not in previous_retry_keys:
                logger.debug(
                    "Skipping terminal replay for superseded or ambiguous ORCA generation: "
                    "queue_id=%s reaction_dir=%s",
                    queue_id,
                    reaction_dir,
                )
            else:
                # Skipped on the previous pass too: warn once, then stay quiet.
                stalled_keys.add(queue_id)
                if queue_id not in previously_stalled_keys:
                    logger.warning(
                        "ORCA terminal replay remains unsettled: the row is not the "
                        "confirmed generation owner of its reaction dir, which stays fenced: "
                        "queue_id=%s task_id=%s reaction_dir=%s selected_owner=%s",
                        queue_id,
                        entry.task_id,
                        reaction_dir,
                        selected_owner or "<ambiguous>",
                    )
            # Ambiguity is retryable: identity may become durable without a new transition.
            retry_keys.add(queue_id)
            if reaction_key in latest_generation_by_reaction:
                pending_replays.pop(queue_id, None)
            continue

        new_item = settlement.new_work_item(
            queue_root,
            entry,
            reaction_dir=reaction_dir,
            reaction_key=reaction_key,
        )
        existing_item = pending_replays.get(queue_id)
        if existing_item is not None and settlement.is_superseded(existing_item):
            settlement.clear_marker(existing_item)
            pending_replays.pop(queue_id, None)
            continue
        item = (
            existing_item
            if existing_item is not None and _same_terminal_generation(existing_item, new_item)
            else new_item
        )
        pending_replays[queue_id] = item
        try:
            item = settlement.settle(
                cfg,
                item,
                has_row=True,
                retain=lambda it: pending_replays.__setitem__(it.queue_id, it),
            )
        except Exception:
            logger.exception(
                "Failed to replay terminal side effects for reconciled ORCA job %s",
                queue_id,
            )
            # Keep this transition pending so the next reconcile retries it.
            retry_keys.add(queue_id)
        else:
            pending_replays.pop(queue_id, None)
            after_statuses[queue_id] = item.resolved_status
    return after_statuses, retry_keys, stalled_keys


def _retry_terminal_replays_without_queue_entries(
    cfg: AppConfig,
    pending_replays: dict[str, TerminalReplayWorkItem],
    current_generation_keys: set[str],
    latest_generation_by_reaction: Mapping[str, str],
) -> None:
    # A queue clear can drop the entry after state synthesis but before the record
    # upsert. Retry the snapshot only after the owner and artifacts are revalidated.
    for key, item in list(pending_replays.items()):
        if key in current_generation_keys:
            continue
        if settlement.is_superseded(item):
            logger.info(
                "Dropping terminal replay superseded by a newer ORCA generation: "
                "queue_id=%s reaction_dir=%s",
                item.queue_id,
                item.reaction_dir,
            )
            pending_replays.pop(key, None)
            continue
        selected_owner = latest_generation_by_reaction.get(item.reaction_key)
        if selected_owner != key:
            if selected_owner is not None:
                pending_replays.pop(key, None)
            continue
        try:
            settlement.settle(
                cfg,
                item,
                has_row=False,
                retain=lambda it: pending_replays.__setitem__(it.queue_id, it),
            )
        except Exception:
            logger.exception(
                "Failed to retry terminal side effects after queue entry disappeared: %s",
                item.queue_id,
            )
        else:
            pending_replays.pop(key, None)


@dataclass(frozen=True)
class _FencedReplaySnapshot:
    pending_replays: dict[str, TerminalReplayWorkItem]
    reconcile_statuses: dict[str, str]
    retry_keys: set[str]
    stalled_replay_keys: set[str]
    blocked_marker_keys: set[str]
    generation_owners: dict[str, str]
    generation_owner_active: dict[str, bool]


def _fenced_queue_ids(
    after_entries: list[QueueEntry],
    pending_replays: Mapping[str, TerminalReplayWorkItem],
    fenced_reaction_keys: frozenset[str],
) -> set[str]:
    queue_ids: set[str] = set()
    for entry in after_entries:
        reaction_key = settlement.reaction_dir_key(entry)
        if reaction_key and reaction_key in fenced_reaction_keys:
            queue_ids.add(entry.queue_id)
    for queue_id, item in pending_replays.items():
        if item.reaction_key in fenced_reaction_keys:
            queue_ids.add(queue_id)
    return queue_ids


def _snapshot_fenced_replay_state(
    replay_state: OrcaWorkerReplayState,
    fenced_queue_ids: set[str],
    fenced_reaction_keys: frozenset[str],
) -> _FencedReplaySnapshot:
    cursor = replay_state.reconcile_statuses or {}
    return _FencedReplaySnapshot(
        pending_replays={
            queue_id: item
            for queue_id, item in replay_state.pending_replays.items()
            if queue_id in fenced_queue_ids or item.reaction_key in fenced_reaction_keys
        },
        reconcile_statuses={
            queue_id: cursor[queue_id] for queue_id in fenced_queue_ids if queue_id in cursor
        },
        retry_keys=fenced_queue_ids & replay_state.retry_keys,
        stalled_replay_keys=fenced_queue_ids & replay_state.stalled_replay_keys,
        blocked_marker_keys=fenced_queue_ids & replay_state.blocked_marker_keys,
        generation_owners={
            key: owner
            for key, owner in replay_state.generation_owners.items()
            if key in fenced_reaction_keys
        },
        generation_owner_active={
            key: active
            for key, active in replay_state.generation_owner_active.items()
            if key in fenced_reaction_keys
        },
    )


def _filter_unfenced_after_entries(
    after_entries: list[QueueEntry],
    fenced_reaction_keys: frozenset[str],
) -> list[QueueEntry]:
    unfenced: list[QueueEntry] = []
    for entry in after_entries:
        reaction_key = settlement.reaction_dir_key(entry)
        if reaction_key is not None and reaction_key in fenced_reaction_keys:
            continue
        unfenced.append(entry)
    return unfenced


def _restore_fenced_replay_state(
    replay_state: OrcaWorkerReplayState,
    snapshot: _FencedReplaySnapshot,
    fenced_queue_ids: set[str],
    before_statuses: Mapping[str, str],
    previous_statuses: Mapping[str, str],
    after_entries: list[QueueEntry],
    after_statuses: dict[str, str],
    retry_keys: set[str],
    pending_replays: dict[str, TerminalReplayWorkItem],
) -> None:
    after_by_id = {entry.queue_id: entry.status.value for entry in after_entries}
    merged_statuses = dict(after_statuses)
    for queue_id in fenced_queue_ids:
        carried = (
            snapshot.reconcile_statuses.get(queue_id)
            or previous_statuses.get(queue_id)
            or before_statuses.get(queue_id)
            or after_by_id.get(queue_id)
        )
        if carried is not None:
            merged_statuses[queue_id] = carried
    replay_state.reconcile_statuses = merged_statuses
    replay_state.retry_keys = (retry_keys - fenced_queue_ids) | snapshot.retry_keys
    replay_state.stalled_replay_keys = (replay_state.stalled_replay_keys - fenced_queue_ids) | (
        snapshot.stalled_replay_keys
    )
    replay_state.blocked_marker_keys = (replay_state.blocked_marker_keys - fenced_queue_ids) | (
        snapshot.blocked_marker_keys
    )
    for queue_id, item in snapshot.pending_replays.items():
        pending_replays[queue_id] = item
    replay_state.pending_replays = pending_replays
    for reaction_key, owner in snapshot.generation_owners.items():
        replay_state.generation_owners[reaction_key] = owner
    for reaction_key, active in snapshot.generation_owner_active.items():
        replay_state.generation_owner_active[reaction_key] = active


def reconcile_terminal_replays(
    cfg: AppConfig,
    replay_state: OrcaWorkerReplayState,
    before_rows: list[QueueEntry],
    *,
    fenced_reaction_keys: frozenset[str] = frozenset(),
) -> None:
    """Replay every observed terminal transition; the last step of the worker's recovery pass.

    ``before_rows`` is the queue as the pass read it before orphaned RUNNING
    rows were reconciled, so a row that reconciliation terminalized shows its
    active -> terminal edge here. ``replay_state`` is the worker's cursor and
    retry bookkeeping; it is mutated in place so the next pass sees this
    pass's outcome.
    """
    queue_root = roots.queue_root(cfg)
    before_statuses = {entry.queue_id: entry.status.value for entry in before_rows}
    # Startup has no observed edge, so the first snapshot is the cursor. Historical
    # terminal rows stay closed history; a durable marker can still replay them, and
    # this poll can still show an active -> terminal edge between the two reads.
    previous_statuses = (
        before_statuses
        if replay_state.reconcile_statuses is None
        else replay_state.reconcile_statuses
    )
    after_entries = roots.list_orca_rows(cfg)
    fenced_queue_ids = _fenced_queue_ids(
        after_entries, replay_state.pending_replays, fenced_reaction_keys
    )
    fenced_snapshot = (
        _snapshot_fenced_replay_state(replay_state, fenced_queue_ids, fenced_reaction_keys)
        if fenced_reaction_keys
        else None
    )
    after_entries_active = (
        _filter_unfenced_after_entries(after_entries, fenced_reaction_keys)
        if fenced_reaction_keys
        else after_entries
    )
    pending_replays = dict(replay_state.pending_replays)
    if fenced_reaction_keys:
        for queue_id in list(pending_replays):
            item = pending_replays[queue_id]
            if queue_id in fenced_queue_ids or item.reaction_key in fenced_reaction_keys:
                pending_replays.pop(queue_id)
    collected_blocked_marker_keys = _collect_durable_terminal_replays(
        queue_root,
        after_entries_active,
        pending_replays,
        replay_state.blocked_marker_keys,
    )
    if fenced_snapshot is not None:
        replay_state.blocked_marker_keys = (
            collected_blocked_marker_keys | fenced_snapshot.blocked_marker_keys
        )
    else:
        replay_state.blocked_marker_keys = collected_blocked_marker_keys
    superseded_replay_keys = _drop_superseded_terminal_replays(pending_replays)

    current_generation_keys, latest_generation_by_reaction, superseded_generation_keys = (
        _select_replay_generation_owners(
            after_entries_active,
            before_statuses,
            previous_statuses,
            pending_replays,
            replay_state,
        )
    )
    if fenced_snapshot is not None:
        for reaction_key, owner in fenced_snapshot.generation_owners.items():
            replay_state.generation_owners[reaction_key] = owner
        for reaction_key, active in fenced_snapshot.generation_owner_active.items():
            replay_state.generation_owner_active[reaction_key] = active

    after_statuses, retry_keys, replay_state.stalled_replay_keys = _replay_current_terminal_entries(
        cfg,
        queue_root,
        after_entries_active,
        before_statuses,
        previous_statuses,
        replay_state.retry_keys,
        pending_replays,
        superseded_replay_keys | superseded_generation_keys,
        latest_generation_by_reaction,
        replay_state.stalled_replay_keys,
    )

    _retry_terminal_replays_without_queue_entries(
        cfg,
        pending_replays,
        current_generation_keys,
        latest_generation_by_reaction,
    )

    if fenced_snapshot is not None:
        _restore_fenced_replay_state(
            replay_state,
            fenced_snapshot,
            fenced_queue_ids,
            before_statuses,
            previous_statuses,
            after_entries,
            after_statuses,
            retry_keys,
            pending_replays,
        )
    else:
        replay_state.pending_replays = pending_replays
        replay_state.reconcile_statuses = after_statuses
        replay_state.retry_keys = retry_keys


__all__ = ["reconcile_terminal_replays"]
