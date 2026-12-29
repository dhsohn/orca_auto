"""Terminal settlement of one ORCA queue generation, step by step.

A generation that became terminal is settled in this order: mark the row
terminal with its replay marker, prepare the terminal ``job_state.json`` and
reports (``prepare``), bind the row's outcome and run id to that state
(``bind_row``), release the execution slot (the worker's step), then
``finish``: the location record, the one notification claim and the marker
clear. The worker marks a completed or failed child's row with
``mark_terminal_row``. A cancelled row is marked by the child, whose
``requeue_running_entry`` on SIGTERM marks a row with a pending cancel
cancelled instead of requeueing it, or by the worker's ``mark_cancelled`` when
the child exited without doing so, for example because it was killed first.
Either way the worker then calls prepare, bind and finish around its slot
release; the restart pipeline in ``replay.py`` calls ``settle`` for a row
marked before its worker died. Every function takes one generation and its
state explicitly.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

from orca_auto.core.queue.types import QueueEntry, entry_status_is_running
from orca_auto.core.statuses import STATUS_CANCELLED, STATUS_COMPLETED, STATUS_FAILED

from ..config import AppConfig
from ..execution_binding import orca_execution_provenance
from ..recovery_rebind import (
    RECOVERY_REBIND_CLAIM_METADATA_KEY,
    RECOVERY_REBIND_COUNT_METADATA_KEY,
    _validated_recovery_rebind_claim,
)
from ..state_reading import get_run_id_from_state
from . import job_records, notifications
from .adapter import (
    get_cancel_requested,
    get_entry_by_id,
    mark_cancelled,
    mark_completed,
    mark_failed,
    update_metadata,
    update_terminal,
)
from .entries import (
    TERMINAL_REPLAY_METADATA_KEY,
    queue_entry_generation_token,
    queue_entry_metadata,
    queue_entry_reaction_dir,
)
from .models import TerminalReplayWorkItem
from .terminal_marker import (
    DecodedTerminalMarker,
    TerminalGenerationVerdict,
    decode_terminal_marker,
    load_state_generation_fingerprint,
    terminal_generation_verdict,
    terminal_replay_marker_from_entry,
)
from .terminal_state import (
    confirm_completed_run_state,
    record_cancelled_run_state,
    record_failed_run_state,
)

logger = logging.getLogger(__name__)


def reaction_key_for_dir(reaction_dir: str) -> str | None:
    if not reaction_dir:
        return None
    return str(Path(reaction_dir).expanduser().resolve())


def reaction_dir_key(entry: QueueEntry) -> str | None:
    return reaction_key_for_dir(queue_entry_reaction_dir(entry))


def mark_terminal_row(
    queue_root: Path,
    queue_id: str,
    *,
    task_id: str | None,
    reaction_dir: str,
    rc: int,
) -> bool:
    """Mark the running row of an exited child terminal, with its replay marker.

    The outcome is cancelled when cancellation was requested, else completed
    for exit code 0 and failed otherwise. Returns whether this call changed
    the row; a row that is no longer this generation's running row is left.
    """
    current = get_entry_by_id(queue_root, queue_id)
    current_task_id = current.task_id if current is not None else None
    expected_job_id = current_task_id or task_id
    if current is None or not entry_status_is_running(current):
        logger.info("Skipping terminal mark for %s; entry is no longer running", queue_id)
        return False
    if task_id and current_task_id and task_id != current_task_id:
        logger.error("Skipping terminal mark for %s; running queue generation changed", queue_id)
        return False
    run_id = get_run_id_from_state(reaction_dir, expected_job_id=expected_job_id)
    if get_cancel_requested(
        queue_root, queue_id, expected_entry=current, expected_task_id=expected_job_id
    ):
        logger.info("Job cancelled: %s (rc=%d)", queue_id, rc)
        marked = mark_cancelled(
            queue_root, queue_id, expected_entry=current, expected_task_id=expected_job_id
        )
    elif rc == 0:
        logger.info("Job completed: %s (rc=%d)", queue_id, rc)
        marked = mark_completed(
            queue_root,
            queue_id,
            run_id=run_id,
            expected_entry=current,
            expected_task_id=expected_job_id,
        )
    else:
        logger.warning("Job failed: %s (rc=%d)", queue_id, rc)
        marked = mark_failed(
            queue_root,
            queue_id,
            error=f"exit_code={rc}",
            run_id=run_id,
            expected_entry=current,
            expected_task_id=expected_job_id,
        )
    if not marked:
        logger.info(
            "Skipping terminal finalization for %s; terminal mark did not update the entry",
            queue_id,
        )
    return bool(marked)


def _claimed_generation(entry: QueueEntry) -> str:
    """Reconstruct the original row digest while its replacement is only reserved."""
    metadata = entry.metadata
    snapshot = metadata.get("execution_snapshot")
    if not isinstance(snapshot, dict) or not metadata.get(RECOVERY_REBIND_CLAIM_METADATA_KEY):
        return ""
    try:
        count, claim = _validated_recovery_rebind_claim(metadata, snapshot)
    except ValueError:
        return ""
    if claim is None:
        return ""
    previous = queue_entry_metadata(entry)
    # The first reservation adds both keys. Subsequent reservations replace
    # a counter and the null claim left by successful publication.
    if count == 1:
        del previous[RECOVERY_REBIND_COUNT_METADATA_KEY]
        del previous[RECOVERY_REBIND_CLAIM_METADATA_KEY]
    else:
        previous[RECOVERY_REBIND_COUNT_METADATA_KEY] = count - 1
        previous[RECOVERY_REBIND_CLAIM_METADATA_KEY] = None
    return queue_entry_generation_token(replace(entry, metadata=previous))


def new_work_item(
    queue_root: Path,
    entry: QueueEntry,
    *,
    reaction_dir: str,
    reaction_key: str,
) -> TerminalReplayWorkItem:
    """The immutable settlement snapshot of a terminal row, marker fields first."""
    return _build_work_item(
        queue_root,
        entry,
        decode_terminal_marker(entry),
        reaction_dir=reaction_dir,
        reaction_key=reaction_key,
    )


def _build_work_item(
    queue_root: Path,
    entry: QueueEntry,
    decoded: DecodedTerminalMarker | None,
    *,
    reaction_dir: str,
    reaction_key: str,
) -> TerminalReplayWorkItem:
    metadata = entry.metadata
    snapshot = metadata.get("execution_snapshot")
    try:
        execution_provenance = (
            orca_execution_provenance(snapshot) if isinstance(snapshot, Mapping) else None
        )
    except (TypeError, ValueError):
        execution_provenance = None
    marker = decoded.payload if decoded is not None else {}
    selected_inp = str(
        marker.get("selected_inp")
        or metadata.get("selected_inp")
        or metadata.get("selected_input_path")
        or ""
    ).strip()
    observed_state = (
        decoded.observed_state
        if decoded is not None
        else load_state_generation_fingerprint(Path(reaction_dir).expanduser().resolve())
    )
    return TerminalReplayWorkItem(
        queue_root=Path(queue_root).expanduser().resolve(),
        queue_id=entry.queue_id,
        reaction_dir=reaction_dir,
        reaction_key=reaction_key,
        task_id=str(marker.get("task_id") or entry.task_id or "").strip(),
        observed_status=entry.status.value,
        selected_inp=selected_inp,
        error=str(marker.get("error") or entry.error or "queue_failed"),
        execution_provenance=execution_provenance,
        recorded_run_id=str(metadata.get("run_id") or "").strip(),
        observed_state=observed_state,
        queue_generation=queue_entry_generation_token(entry),
        claimed_generation=_claimed_generation(entry),
    )


def work_item_for_row(queue_root: Path, entry: QueueEntry | None) -> TerminalReplayWorkItem | None:
    """The work item a marked terminal row still owes; ``None`` when no marker is left."""
    if entry is None:
        return None
    decoded = decode_terminal_marker(entry)
    if decoded is None:
        return None
    reaction_dir = queue_entry_reaction_dir(entry)
    reaction_key = reaction_key_for_dir(reaction_dir)
    if not reaction_dir or not reaction_key:
        raise RuntimeError(
            f"terminal replay marker has no durable reaction identity: {entry.queue_id}"
        )
    return _build_work_item(
        queue_root, entry, decoded, reaction_dir=reaction_dir, reaction_key=reaction_key
    )


# The verdicts that prove a newer generation owns the directory. An unreadable
# state, an unverifiable mark and an unidentified state are left to the writer
# under run.lock, which fails closed.
_SUPERSEDING_VERDICTS = frozenset(
    {
        TerminalGenerationVerdict.DISAPPEARED,
        TerminalGenerationVerdict.RESTARTED,
        TerminalGenerationVerdict.NEWER_RUN,
        TerminalGenerationVerdict.REPLACED,
        TerminalGenerationVerdict.OTHER_ACTIVE,
        TerminalGenerationVerdict.UNOBSERVED_PREVIOUS_TERMINAL,
        TerminalGenerationVerdict.UNOBSERVED_OTHER_ACTIVE,
    }
)


def is_superseded(item: TerminalReplayWorkItem) -> bool:
    """Whether the reaction directory's state now belongs to a newer generation."""
    if not str(item.reaction_dir or "").strip():
        return True
    if not item.task_id:
        return True
    expected_run_id = str(item.run_id or item.recorded_run_id or "").strip()
    if (
        not expected_run_id
        and item.observed_state is not None
        and item.observed_state.job_id == item.task_id
    ):
        expected_run_id = item.observed_state.run_id
    verdict = terminal_generation_verdict(
        load_state_generation_fingerprint(Path(item.reaction_dir).expanduser().resolve()),
        task_id=item.task_id,
        observed=item.observed_state,
        expected_run_id=expected_run_id,
    )
    return verdict in _SUPERSEDING_VERDICTS


def prepare(item: TerminalReplayWorkItem) -> TerminalReplayWorkItem:
    """Resolve the terminal outcome and run identity, writing a missing terminal state.

    A completed row needs the child's own terminal state; a failed or
    cancelled row gets one synthesized under ``run.lock`` when the child left
    none. An already prepared item is returned as it is.
    """
    if item.state_prepared:
        return item
    run_id: str | None = None
    terminal_status: str | None = item.observed_status
    reaction_text = str(item.reaction_dir or "")
    if not reaction_text.strip():
        raise RuntimeError("terminal replay has no reaction directory")
    reaction_dir = Path(reaction_text).expanduser().resolve()
    if item.observed_status == STATUS_COMPLETED:
        # Exit code zero alone is not an execution result. Resolve the actual
        # outcome and run identity before the parent returns execution capacity.
        run_id, terminal_status = confirm_completed_run_state(reaction_dir, item)
    elif item.observed_status == STATUS_FAILED:
        run_id, terminal_status = record_failed_run_state(
            reaction_dir,
            fallback_job_id=item.task_id,
            selected_inp=item.selected_inp,
            reason=item.error,
            observed_state=item.observed_state,
            execution_provenance=item.execution_provenance,
            replay=item,
        )
    elif item.observed_status == STATUS_CANCELLED:
        run_id, terminal_status = record_cancelled_run_state(
            reaction_dir,
            fallback_job_id=item.task_id,
            selected_inp=item.selected_inp,
            observed_state=item.observed_state,
            execution_provenance=item.execution_provenance,
            replay=item,
        )
    resolved_status = (
        terminal_status
        if terminal_status in (STATUS_COMPLETED, STATUS_CANCELLED)
        else STATUS_FAILED
    )
    return replace(item, resolved_status=resolved_status, run_id=run_id, state_prepared=True)


def bind_row(item: TerminalReplayWorkItem) -> TerminalReplayWorkItem:
    """Bind the queue row to the prepared run's actual outcome and identity."""
    current = get_entry_by_id(item.queue_root, item.queue_id)
    current_status = current.status.value if current is not None else ""
    if item.resolved_status != current_status or (
        item.run_id and item.recorded_run_id != item.run_id
    ):
        updated = update_terminal(
            item.queue_root,
            item.queue_id,
            item.resolved_status,
            error="" if item.resolved_status == STATUS_COMPLETED else None,
            run_id=item.run_id,
            expected_task_id=item.task_id,
        )
        if not updated:
            logger.info(
                "Queue entry disappeared after terminal state preparation; "
                "continuing side effects: queue_id=%s",
                item.queue_id,
            )
        item = replace(item, recorded_run_id=item.run_id or item.recorded_run_id)
    return item


def clear_marker(item: TerminalReplayWorkItem) -> bool:
    return update_metadata(item.queue_root, item.queue_id, {TERMINAL_REPLAY_METADATA_KEY: None})


def retire_marker(item: TerminalReplayWorkItem) -> None:
    """Clear the row's replay marker, or confirm that no row still carries it."""
    if clear_marker(item):
        return
    current = get_entry_by_id(item.queue_root, item.queue_id)
    if current is None or terminal_replay_marker_from_entry(current) is None:
        return
    raise RuntimeError(
        f"terminal replay marker remained after successful side effects: queue_id={item.queue_id}"
    )


def _publish(cfg: AppConfig, item: TerminalReplayWorkItem) -> None:
    if not str(item.reaction_dir or "").strip():
        raise RuntimeError("terminal replay has no reaction directory")
    record_upserted = job_records.upsert_terminal_job_record(
        cfg,
        item.reaction_dir,
        fallback_job_id=item.task_id,
        expected_job_id=item.task_id,
    )
    if not record_upserted:
        raise RuntimeError("terminal job record artifacts are not ready")
    # The notification is advisory, as it is at submission: a delivery failure
    # is logged (redacted) by the notifier and does not retain the replay.
    # Retaining it would unnecessarily fence the next generation in this
    # directory even though execution capacity has already been returned.
    # The notifier durably claims one attempt before background delivery; it
    # never writes state after sending, when a successor may already own it.
    # A failed dispatch or delivery is one missed message, not a retry loop.
    # An exception out of the notifier is the same missed message:
    # only the record upsert above and the marker may retain the publication.
    try:
        notifications.claim_and_send_terminal(
            cfg,
            item.reaction_dir,
            expected_job_id=item.task_id,
            expected_run_id=item.run_id or item.recorded_run_id or None,
        )
    except Exception as exc:  # noqa: BLE001 - advisory boundary
        logger.warning(
            "Terminal notification raised and is not retried: reaction_dir=%s error=%s",
            item.reaction_dir,
            type(exc).__name__,
        )


class PublicationPending(RuntimeError):
    """Prepare and bind (and the release, when given) succeeded; only publication is left."""

    def __init__(self, item: TerminalReplayWorkItem) -> None:
        super().__init__(f"terminal publication pending: queue_id={item.queue_id}")
        self.item = item


def finish(cfg: AppConfig, item: TerminalReplayWorkItem) -> None:
    """Publish the location record and the advisory notification, then retire the marker.

    Failure leaves the durable generation pending; it needs no execution slot.
    """
    _publish(cfg, item)
    retire_marker(item)


def settle(
    cfg: AppConfig,
    item: TerminalReplayWorkItem,
    *,
    has_row: bool,
    retain: Callable[[TerminalReplayWorkItem], None],
    release: Callable[[TerminalReplayWorkItem], None] | None = None,
) -> TerminalReplayWorkItem:
    """Prepare, bind, optionally release capacity, then finish one terminal generation.

    Each successful step replaces the item via ``retain``. The live worker passes
    ``release`` between bind and finish; replay callers omit it. A failure during
    ``finish`` (or ``_publish`` when ``has_row=False``) raises ``PublicationPending``.
    """
    item = prepare(item)
    retain(item)
    if not has_row:
        try:
            _publish(cfg, item)
        except Exception as exc:
            raise PublicationPending(item) from exc
        return item
    item = bind_row(item)
    retain(item)
    if release is not None:
        release(item)
    try:
        finish(cfg, item)
    except Exception as exc:
        raise PublicationPending(item) from exc
    return item


__all__ = [
    "bind_row",
    "clear_marker",
    "finish",
    "is_superseded",
    "mark_terminal_row",
    "new_work_item",
    "prepare",
    "PublicationPending",
    "reaction_dir_key",
    "reaction_key_for_dir",
    "retire_marker",
    "settle",
    "work_item_for_row",
]
