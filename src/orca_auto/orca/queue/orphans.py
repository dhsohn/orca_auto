"""Recovery for ORCA queue entries left running after worker loss."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from orca_auto.core.admission import (
    AdmissionStore,
    AdmissionStoreCorruptError,
    live_queue_slot_keys_for_slots,
)
from orca_auto.core.queue import store as _queue_store
from orca_auto.core.queue import transitions as _queue_transitions
from orca_auto.core.queue.types import TERMINAL_QUEUE_STATUSES, QueueEntry, QueueStatus
from orca_auto.core.queue.worker.pid_file import read_worker_pid_file
from orca_auto.core.utils.process_tracking import run_lock_is_held

from ..job_locations import payload_matches_queue_generation
from ..state_reading import load_state
from ..statuses import RunStatus
from .entries import is_orca_queue_entry, queue_entry_generation_token, queue_entry_reaction_dir
from .terminal_marker import (
    terminal_replay_marker_from_entry,
    terminal_replay_metadata_update_fn,
)
from .terminal_state import generation_terminal_state

logger = logging.getLogger(__name__)


def apply_terminal_reconciliation(
    entry: QueueEntry,
    *,
    status: str,
    run_id: str | None,
    finished_at: str | None,
    error: str | None = None,
) -> QueueEntry:
    """Orphan variant of the terminal row: the state file, not a worker, decides.

    The row itself comes from ``transitions.terminal_entry``; only the evidence
    mapping is orphan-specific: the state's ``run_id`` and ``completed_at``
    are authoritative when present, a COMPLETED row drops any stale error, and
    the other statuses keep the recorded error unless the state names one.
    """
    target = QueueStatus(status)
    metadata = dict(entry.metadata)
    if run_id is not None:
        metadata["run_id"] = run_id
    if error is not None:
        updated_error: str | None = error
    elif target == QueueStatus.COMPLETED:
        updated_error = ""
    else:
        updated_error = None
    updated = _queue_transitions.terminal_entry(
        entry,
        status=target,
        error=updated_error,
        finished_at=finished_at or entry.finished_at or None,
        metadata=metadata,
    )
    if terminal_replay_marker_from_entry(updated) is not None:
        return updated
    marker_update = terminal_replay_metadata_update_fn(
        status=target,
        error=error if error is not None else updated.error,
        allow_terminal_candidate=True,
    )(updated)
    if not marker_update:
        return updated
    return replace(updated, metadata={**updated.metadata, **marker_update})


@dataclass(frozen=True)
class _PriorTerminalGenerationEvidence:
    run_ids: frozenset[str]
    has_unidentified_run: bool = False


def _queue_generation_payload(entry: QueueEntry) -> dict[str, Any]:
    return {
        "task_id": entry.task_id,
        "metadata": dict(entry.metadata) if isinstance(entry.metadata, dict) else {},
    }


def payload_matches_entry_generation(entry: QueueEntry, payload: dict[str, Any]) -> bool:
    return payload_matches_queue_generation(_queue_generation_payload(entry), payload)


def _payload_run_id(payload: dict[str, Any]) -> str:
    engine_payload = payload.get("engine_payload")
    engine = engine_payload if isinstance(engine_payload, dict) else {}
    return str(payload.get("run_id") or engine.get("run_id") or "").strip()


def _entry_generation_key(entry: QueueEntry) -> tuple[str, str] | None:
    reaction_dir = queue_entry_reaction_dir(entry)
    task_id = entry.task_id
    if not reaction_dir or not task_id:
        return None
    return (str(Path(reaction_dir).expanduser().resolve()), task_id)


def _prior_terminal_generation_evidence(
    entries: list[QueueEntry],
) -> dict[tuple[str, str], _PriorTerminalGenerationEvidence]:
    run_ids_by_key: dict[tuple[str, str], set[str]] = {}
    unidentified_keys: set[tuple[str, str]] = set()
    for entry in entries:
        if entry.status not in TERMINAL_QUEUE_STATUSES:
            continue
        key = _entry_generation_key(entry)
        if key is None:
            continue
        run_id = str(entry.metadata.get("run_id") or "").strip()
        if run_id:
            run_ids_by_key.setdefault(key, set()).add(run_id)
        else:
            unidentified_keys.add(key)
    return {
        key: _PriorTerminalGenerationEvidence(
            run_ids=frozenset(run_ids_by_key.get(key, set())),
            has_unidentified_run=key in unidentified_keys,
        )
        for key in run_ids_by_key.keys() | unidentified_keys
    }


def _artifact_is_known_prior_generation(
    payload: dict[str, Any],
    evidence: _PriorTerminalGenerationEvidence | None,
) -> bool:
    if evidence is None:
        return False
    run_id = _payload_run_id(payload)
    return evidence.has_unidentified_run or not run_id or run_id in evidence.run_ids


def reconcile_orphaned_running_entries(
    allowed_root: Path,
    *,
    ignore_worker_pid: bool = False,
    protected_queue_keys: set[tuple[str, str]] | None = None,
    protected_queue_ids: set[str] | None = None,
    only_reaction_dirs: frozenset[str] | None = None,
) -> int:
    """Reconcile queue entries stuck as running after worker/process loss.

    ``only_reaction_dirs`` (resolved paths) narrows the pass to rows of those
    directories; every other running row is left untouched.
    """
    if not ignore_worker_pid and read_worker_pid_file(allowed_root) is not None:
        return 0

    def reconcile(entries: list[QueueEntry]) -> tuple[int, bool]:
        changed = 0
        owned_entries = [entry for entry in entries if is_orca_queue_entry(entry)]
        prior_evidence_by_key = _prior_terminal_generation_evidence(owned_entries)
        for index, entry in enumerate(entries):
            if not is_orca_queue_entry(entry):
                continue
            if entry.status != QueueStatus.RUNNING:
                continue
            queue_id = entry.queue_id
            reaction_dir = queue_entry_reaction_dir(entry)
            normalized_dir = str(Path(reaction_dir).expanduser().resolve()) if reaction_dir else ""
            if not normalized_dir or not Path(normalized_dir).is_relative_to(
                allowed_root.expanduser().resolve()
            ):
                continue
            if only_reaction_dirs is not None and normalized_dir not in only_reaction_dirs:
                continue
            # Admission slots persist ``work_dir`` stripped, so their keys can only
            # name a spaced directory in that form.
            if queue_id in (protected_queue_ids or set()) or (
                queue_id,
                normalized_dir.strip(),
            ) in (protected_queue_keys or set()):
                continue
            metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
            entry_key = _entry_generation_key(entry)
            prior_terminal_evidence = (
                prior_evidence_by_key.get(entry_key)
                if bool(metadata.get("force")) and entry_key is not None
                else None
            )
            updated = _reconcile_entry(
                entry,
                prior_terminal_evidence=prior_terminal_evidence,
            )
            if updated is None:
                continue
            entries[index] = updated
            changed += 1
        return changed, changed > 0

    return _queue_store.mutate_entries(allowed_root, reconcile)


class DeadRunningRowUnjudgeableError(ValueError):
    """The submitted directory has a dead RUNNING row whose slot protection cannot be read."""


def _has_running_row_for_dir(allowed_root: Path, normalized_dir: str) -> bool:
    for entry in _queue_store.list_queue(allowed_root):
        if not is_orca_queue_entry(entry):
            continue
        if entry.status != QueueStatus.RUNNING:
            continue
        reaction_dir = queue_entry_reaction_dir(entry)
        if reaction_dir and str(Path(reaction_dir).expanduser().resolve()) == normalized_dir:
            return True
    return False


def reconcile_dead_running_rows_for_dir(
    allowed_root: Path,
    reaction_dir: str,
    *,
    admission_root: Path,
) -> int:
    """Submitter-side fallback: recover *reaction_dir*'s running rows left by a dead worker.

    The worker is the owner of RUNNING-row reconciliation (its recovery pass,
    ``OrcaQueueWorker._reconcile_worker_state``); a submission does not sweep the
    queue. It is allowed to touch only the rows of the directory being
    submitted, and only when every protection the worker applies also holds
    here:

    * no queue worker is alive (``queue_worker.pid``) -- a live worker is already
      responsible for these rows and its child may hold a slot it has not yet
      attached to its row;
    * the row is not tied to an admission slot of a live owner (the worker's
      ``live_queue_slot_keys_for_slots`` predicate; read without normalising the
      admission file, so the submitter never mutates admission state and a slot
      the worker would first have to recover stays protective);
    * ``run.lock`` is not held and the run state belongs to this queue generation
      (``_reconcile_entry``).

    The queue is read first: a directory with no RUNNING row of its own has
    nothing to recover and never touches ``admission_slots.json``, so a damaged
    admission file cannot block a fresh submission. When the directory does
    have a RUNNING row and the admission file cannot be read, the row's
    protection cannot be judged and this submission fails closed with
    ``DeadRunningRowUnjudgeableError`` naming the file.

    Without this pass a directory whose worker died mid-run could not be
    resubmitted until a worker restarted, because its stale RUNNING row rejects
    the new submission as an active duplicate.
    """
    if read_worker_pid_file(allowed_root) is not None:
        return 0
    normalized_dir = str(Path(reaction_dir).expanduser().resolve())
    if not _has_running_row_for_dir(allowed_root, normalized_dir):
        return 0
    try:
        protected_queue_keys, protected_queue_ids = live_queue_slot_keys_for_slots(
            AdmissionStore.for_root(admission_root).list_slots(normalize_file=False)
        )
    except AdmissionStoreCorruptError as exc:
        raise DeadRunningRowUnjudgeableError(
            f"{reaction_dir} has a RUNNING queue row left by a dead worker, and whether a "
            f"live slot still protects it cannot be judged: {exc}. Repair or remove "
            f"{AdmissionStore.for_root(admission_root).path} before resubmitting."
        ) from exc
    return reconcile_orphaned_running_entries(
        allowed_root,
        protected_queue_keys=protected_queue_keys,
        protected_queue_ids=protected_queue_ids,
        only_reaction_dirs=frozenset({normalized_dir}),
    )


def _reconcile_entry(
    entry: QueueEntry,
    *,
    prior_terminal_evidence: _PriorTerminalGenerationEvidence | None = None,
) -> QueueEntry | None:
    rdir = queue_entry_reaction_dir(entry)
    if not rdir:
        return None
    reaction_dir = Path(rdir)

    if run_lock_is_held(reaction_dir, logger=logger):
        return None

    queue_id = entry.queue_id or "?"
    loaded_state = load_state(reaction_dir)
    state: dict[str, Any] | None = dict(loaded_state) if loaded_state is not None else None
    if state is not None and (
        not payload_matches_entry_generation(entry, state)
        or _artifact_is_known_prior_generation(state, prior_terminal_evidence)
    ):
        state = None
    run_status = str(state.get("status", "")).strip().lower() if state else ""

    # The worker as well as its child may have died between generation and
    # root writes. Do not requeue a committed result. This queue-locked read
    # only directs replay, which verifies the evidence again under run.lock.
    if (
        state is not None
        and loaded_state is not None
        and run_status == RunStatus.RUNNING.value
        and (generation := loaded_state.get("queue_generation"))
        and generation == queue_entry_generation_token(entry)
    ):
        try:
            committed = generation_terminal_state(
                reaction_dir,
                loaded_state,
                queue_id=entry.queue_id,
                queue_generation=generation,
            )
        except RuntimeError:
            logger.exception("Cannot verify orphaned execution evidence: %s", queue_id)
            return None
        if committed is not None:
            state = dict(committed)
            run_status = str(state["status"])

    if state is not None and run_status == RunStatus.COMPLETED.value:
        updated = _apply_state_terminal(
            entry,
            state,
            status=QueueStatus.COMPLETED.value,
            default_error=None,
        )
        logger.info("Reconciled orphaned entry %s -> completed", queue_id)
        return updated

    if state is not None and run_status == RunStatus.FAILED.value:
        updated = _apply_state_terminal(
            entry,
            state,
            status=QueueStatus.FAILED.value,
            default_error="orphaned_worker_crash",
        )
        logger.info("Reconciled orphaned entry %s -> failed", queue_id)
        return updated

    if entry.cancel_requested:
        # A cancel was requested while this entry was running, then the worker
        # process was lost before it could honor it. Re-queueing to PENDING would
        # strand the entry forever: dequeue skips cancel_requested entries, so it
        # would never be re-run, and no path transitions a PENDING+cancel_requested
        # entry to a terminal state. Honor the cancellation instead, mirroring
        # transitions.requeue_running_entry's cancel chokepoint, and clear the flag so the
        # terminal entry stops advertising a pending cancellation (the
        # CANCELLED row constructor clears it).
        updated = apply_terminal_reconciliation(
            entry,
            status=QueueStatus.CANCELLED.value,
            run_id=None,
            finished_at=None,
        )
        logger.info("Reconciled orphaned entry %s -> cancelled (cancel_requested)", queue_id)
        return updated

    updated = _queue_transitions.requeued_entry(entry, clear_error_and_cancel=False)
    logger.info("Reconciled orphaned entry %s -> pending (re-queue)", queue_id)
    return updated


def _apply_state_terminal(
    entry: QueueEntry,
    state: dict[str, Any],
    *,
    status: str,
    default_error: str | None,
) -> QueueEntry:
    final_result = state.get("final_result")
    final_dict = final_result if isinstance(final_result, dict) else {}
    error = None
    if default_error is not None:
        error = str(final_dict.get("reason", "")).strip() or default_error
    return apply_terminal_reconciliation(
        entry,
        status=status,
        run_id=str(state.get("run_id", "")).strip() or None,
        finished_at=str(final_dict.get("completed_at") or state.get("updated_at") or "").strip()
        or None,
        error=error,
    )
