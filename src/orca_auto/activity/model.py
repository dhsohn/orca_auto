"""Activity catalog models: the ``ActivityRecord`` row and one page of it."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from heapq import nlargest
from pathlib import Path
from typing import Any

from orca_auto.core.statuses import ACTIVE_SIMULATION_STATUSES, normalize_status
from orca_auto.core.utils import normalize_text, parse_iso_utc


@dataclass(frozen=True)
class ActivityRecord:
    activity_id: str
    kind: str
    engine: str
    status: str
    label: str
    source: str
    submitted_at: str
    updated_at: str
    cancel_target: str
    aliases: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    #: The queue ID and run IDs among ``aliases``; a cancel target equal to one
    #: of them names this row before any job ID or directory alias. Not part
    #: of ``to_dict``.
    ids: tuple[str, ...] = ()
    #: The per-job worker log (``<runs_root>/logs/<queue_id>.log``) the queue
    #: row names; empty when it names none.
    worker_log: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "activity_id": self.activity_id,
            "kind": self.kind,
            "engine": self.engine,
            "status": self.status,
            "label": self.label,
            "source": self.source,
            "submitted_at": self.submitted_at,
            "updated_at": self.updated_at,
            "cancel_target": self.cancel_target,
            "worker_log": self.worker_log,
            "aliases": list(self.aliases),
            "metadata": dict(self.metadata),
        }


def sort_key(record: ActivityRecord) -> tuple[datetime, datetime, str]:
    return (
        parse_iso_utc(record.updated_at) or datetime.min.replace(tzinfo=UTC),
        parse_iso_utc(record.submitted_at) or datetime.min.replace(tzinfo=UTC),
        record.activity_id,
    )


@dataclass(frozen=True)
class ActivityListing:
    """One page of activities plus the catalog-wide summaries a list shows.

    ``records`` is already status-filtered, newest first and cut to the
    requested limit; nobody downstream filters or slices again. ``blockers``
    and ``active_count`` describe the whole catalog regardless of the page.
    ``blockers`` keeps the order the catalog is given in, which for the queue
    catalog is ``queue.json`` row order.
    """

    records: tuple[ActivityRecord, ...] = ()
    blockers: tuple[dict[str, Any], ...] = ()
    active_count: int = 0


def admission_blocker(
    *, queue_id: Any, allowed_root: Any, scope: Any, reason: Any, next_action: Any
) -> dict[str, Any]:
    """One ``admission_blockers`` entry of ``queue list``."""
    return {
        "queue_id": queue_id,
        "allowed_root": allowed_root,
        "scope": scope,
        "reason": reason,
        "next_action": next_action,
    }


def blocker_payload(record: ActivityRecord) -> dict[str, Any] | None:
    metadata = record.metadata
    reason = normalize_text(metadata.get("publication_blocked_reason"))
    if not reason:
        return None
    return admission_blocker(
        queue_id=metadata.get("queue_id", record.activity_id),
        allowed_root=metadata.get("allowed_root", ""),
        scope=metadata.get("publication_blocked_scope", ""),
        reason=reason,
        next_action=metadata.get("publication_blocked_action", ""),
    )


def is_active_simulation(record: ActivityRecord) -> bool:
    return (
        normalize_text(record.kind).lower() == "job"
        and normalize_status(record.status) in ACTIVE_SIMULATION_STATUSES
    )


def listing_from_records(
    records: Iterable[ActivityRecord],
    *,
    statuses: Sequence[str] = (),
    limit: int = 0,
) -> ActivityListing:
    """Filter, order and page an in-memory catalog exactly once."""
    wanted = {normalize_status(status) for status in statuses} - {""}
    matches: list[ActivityRecord] = []
    blockers: list[dict[str, Any]] = []
    active_count = 0
    for record in records:
        # Both summaries cover the entire catalog in its original queue order.
        if (blocker := blocker_payload(record)) is not None:
            blockers.append(blocker)
        if is_active_simulation(record):
            active_count += 1
        if not wanted or normalize_status(record.status) in wanted:
            matches.append(record)

    # A heap helps for small pages. When the page covers much of the queue,
    # sorting in place avoids building and sorting a second large collection.
    if 0 < limit <= len(matches) // 10:
        matches = nlargest(limit, matches, key=sort_key)
    else:
        matches.sort(key=sort_key, reverse=True)
        if limit > 0:
            del matches[limit:]
    return ActivityListing(
        records=tuple(matches), blockers=tuple(blockers), active_count=active_count
    )


def unique_texts(values: list[str]) -> tuple[str, ...]:
    ordered: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = normalize_text(value)
        if not text or text in seen:
            continue
        seen.add(text)
        ordered.append(text)
    return tuple(ordered)


def resolve_activity_path(path_text: str) -> Path | None:
    """A stale path or symlink loop must not prevent reading the rest of the queue."""
    try:
        return Path(path_text).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def directory_key(path_text: str) -> str:
    """Use the recorded spelling when a directory cannot be resolved."""
    if not path_text:
        return ""
    path = resolve_activity_path(path_text)
    return str(path) if path is not None else path_text


def path_aliases(path_text: str, *, root: Path | None = None) -> tuple[str, ...]:
    """Absolute, relative, and basename aliases of one directory.

    Names stay literal: stripping ``/water `` would alias it onto ``/water``.
    A path that cannot be resolved (a symlink loop is a ``RuntimeError`` before
    Python 3.13) stands for itself, so one stale row does not hide the others.
    """

    if not path_text:
        return ()
    path = resolve_activity_path(path_text)
    if path is None:
        return (path_text,)

    aliases = [str(path), path.name]
    if root is not None:
        try:
            relative = path.relative_to(root)
        except ValueError:
            relative = None
        if relative is not None:
            aliases.extend([str(relative), relative.as_posix()])
    return tuple(dict.fromkeys(alias for alias in aliases if alias))


def timestamp_metadata(
    *,
    enqueued_at: Any = "",
    started_at: Any = "",
    finished_at: Any = "",
    elapsed_started_at: Any = "",
) -> dict[str, str]:
    enqueued_at_text = normalize_text(enqueued_at)
    started_at_text = normalize_text(started_at)
    finished_at_text = normalize_text(finished_at)
    elapsed_started_at_text = (
        normalize_text(elapsed_started_at) or started_at_text or enqueued_at_text
    )
    metadata: dict[str, str] = {}
    if enqueued_at_text:
        metadata["enqueued_at"] = enqueued_at_text
    if started_at_text:
        metadata["started_at"] = started_at_text
    if finished_at_text:
        metadata["finished_at"] = finished_at_text
    if elapsed_started_at_text:
        metadata["elapsed_started_at"] = elapsed_started_at_text
    return metadata
