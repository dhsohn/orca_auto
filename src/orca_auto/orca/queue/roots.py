"""The ORCA worker's one queue root and the row selection it claims from.

The queue root is the resolved ``runtime.allowed_root``. Rows are listed
through the ORCA adapter, which returns only rows with the complete ORCA
identity. Rows are claimed by id with the previewed row as the
``expected_entry`` fence, never by head-of-queue position.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from orca_auto.core.queue.types import QueueEntry, QueueStatus
from orca_auto.core.queue.worker.admission import select_next_claimable_entry

from ..config import AppConfig
from .adapter import dequeue_entry_if_pending, list_queue


def queue_root(cfg: AppConfig) -> Path:
    return Path(cfg.runtime.allowed_root).expanduser().resolve()


def list_orca_rows(cfg: AppConfig, *, status_filter: str | None = None) -> list[QueueEntry]:
    """ORCA rows at the queue root; a missing root lists nothing and is not created."""
    root = queue_root(cfg)
    if not root.exists():
        return []
    return list_queue(root, status_filter=status_filter)


def peek_next_entry(
    cfg: AppConfig,
    *,
    skip_entry_fn: Callable[[QueueEntry], bool] | None = None,
) -> QueueEntry | None:
    """Read-only preview of what ``dequeue_next_entry`` would claim.

    The worker consults this before reserving an admission slot so an idle
    poll never rewrites the admission file. The preview is never stricter than
    the dequeue: a row it selects may still be lost to a concurrent claim or
    cancellation, and the dequeue then reports that.
    """
    # The listing holds ORCA rows only, so a foreign row never reaches the skip predicate.
    return select_next_claimable_entry(
        list_orca_rows(cfg, status_filter=QueueStatus.PENDING.value),
        accept_entry_fn=(None if skip_entry_fn is None else lambda entry: not skip_entry_fn(entry)),
    )


def claim_entry(cfg: AppConfig, entry: QueueEntry) -> tuple[Path, QueueEntry] | None:
    """Claim exactly ``entry`` by id, fenced on its generation, or nothing.

    The claim never substitutes another row: when ``entry`` was cancelled,
    replaced or claimed meanwhile it returns ``None`` and the caller selects,
    validates and claims the next candidate itself. The claim re-validates the
    row under the queue lock.
    """
    root = queue_root(cfg)
    claimed = _claim_previewed(root, entry)
    return None if claimed is None else (root, claimed)


def dequeue_next_entry(
    cfg: AppConfig,
    *,
    skip_entry_fn: Callable[[QueueEntry], bool] | None = None,
) -> tuple[Path, QueueEntry] | None:
    """Preview the next claimable row and claim exactly that row.

    No publication check runs here; the worker's admission validates each
    candidate between the preview and :func:`claim_entry`.
    """
    entry = peek_next_entry(cfg, skip_entry_fn=skip_entry_fn)
    if entry is None:
        return None
    return claim_entry(cfg, entry)


def _claim_previewed(root: Path, entry: QueueEntry) -> QueueEntry | None:
    queue_id = str(getattr(entry, "queue_id", "")).strip()
    if not queue_id:
        return None
    return dequeue_entry_if_pending(root, queue_id, expected_entry=entry)


__all__ = [
    "claim_entry",
    "dequeue_next_entry",
    "list_orca_rows",
    "peek_next_entry",
    "queue_root",
]
