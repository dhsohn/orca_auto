from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

from orca_auto.core.admission import read_active_slot_count

from ..priority import normalize_queue_priority
from ..store import claimable_pending
from ..types import QueueEntry


def admission_has_capacity(admission_root: Path, limit: int) -> bool:
    """Read-only check that the admission store could admit one more slot.

    Counts live slots without locking or rewriting the admission file, using
    the same limit the reservation itself enforces. A worker whose store is
    full stops here, before it lists the queue.
    """
    return read_active_slot_count(admission_root) < limit


def select_next_claimable_entry(
    entries: Iterable[QueueEntry],
    *,
    accept_entry_fn: Callable[[QueueEntry], bool] | None = None,
) -> QueueEntry | None:
    """Pick the row a by-id dequeue would claim from one queue listing.

    Only a pending, uncancelled, published row whose admission is not deferred
    and that ``accept_entry_fn`` admits is eligible; rows behind a skipped one
    stay eligible. Among eligible rows the lowest priority value wins and,
    within one priority, the row position: rows are only ever appended under
    the queue lock, so the position is the arrival order. The wall-clock
    ``enqueued_at`` is not monotonic (WSL2 skew corrections step it backwards),
    so it must not reorder same-priority dispatch.
    """
    eligible = (
        entry
        for entry in entries
        if claimable_pending(entry) and (accept_entry_fn is None or accept_entry_fn(entry))
    )
    # min keeps the first row on ties, preserving arrival order.
    return min(eligible, key=lambda entry: normalize_queue_priority(entry.priority), default=None)


__all__ = [
    "admission_has_capacity",
    "select_next_claimable_entry",
]
