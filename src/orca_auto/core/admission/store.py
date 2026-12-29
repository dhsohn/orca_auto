"""Admission slot file: capacity reservations and engine-process ownership.

``admission_slots.json`` under one admission root records every reserved
slot; every read and write goes through :func:`admission_lock`.
:class:`AdmissionStore` is the lock/load/mutate/save primitive bound to one
root, and the module-level functions are the slot operations built on it
(reserve, activate, release, engine-process fencing, metadata updates and
the liveness-filtered reads).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self, TypeVar

from ..utils import process as process_utils
from ..utils.lock import file_lock
from ..utils.persistence import (
    now_utc_iso,
    resolve_root_path,
    unique_timestamped_token,
)
from . import persistence as _admission_persistence
from .records import (
    ENGINE_PROCESS_ACTIVE,
    ENGINE_PROCESS_IDLE,
    ENGINE_PROCESS_PENDING,
    SLOT_STATE_ACTIVE,
    AdmissionSlot,
)

ADMISSION_FILE_NAME = _admission_persistence.ADMISSION_FILE_NAME
ADMISSION_LOCK_NAME = _admission_persistence.ADMISSION_LOCK_NAME
_MutationResultT = TypeVar("_MutationResultT")
# Which records a caller may recover or drop when their owner is dead. ``None``
# means every record, the behavior of a store used by one runs root only.
SlotOwnership = Callable[[AdmissionSlot], bool]


def runs_root_ownership(runs_root: str | Path) -> SlotOwnership:
    """Slots whose work directory resolves inside ``runs_root``.

    Paths are compared after resolving both sides, never as text prefixes. A
    slot without a work directory, or with one that cannot be resolved, is not
    owned: a worker leaves it unchanged instead of guessing.
    """
    root = Path(runs_root).expanduser().resolve()

    def owned(slot: AdmissionSlot) -> bool:
        text = str(slot.work_dir or "").strip()
        if not text:
            return False
        try:
            work_dir = Path(text).expanduser().resolve()
        except (OSError, RuntimeError):
            return False
        return work_dir.is_relative_to(root)

    return owned


def _live_and_retained_slots(
    recorded: Iterable[AdmissionSlot], owned: SlotOwnership | None
) -> tuple[list[AdmissionSlot], list[AdmissionSlot]]:
    """Split records into live ones and dead-owner ones ``owned`` excludes.

    Each owner is observed once, so a record cannot count as dead and then be
    kept as live (or the reverse) within one locked pass. Any other record has
    a dead owner and may be dropped.
    """
    live: list[AdmissionSlot] = []
    retained: list[AdmissionSlot] = []
    for slot in recorded:
        if _slot_owner_alive(slot):
            live.append(slot)
        elif owned is not None and not owned(slot):
            retained.append(slot)
    return live, retained


class _ExpectationUnset:
    pass


_EXPECTATION_UNSET = _ExpectationUnset()


class AdmissionLimitReachedError(RuntimeError):
    """Raised when no additional admission slots are available."""


# The persistence layer raises this class directly; the store re-exports it so
# callers catch one class whether they import from here or from the package.
AdmissionStoreCorruptError = _admission_persistence.AdmissionStoreCorruptError


def _normalize_work_dir_lenient(value: str | Path | None) -> str:
    """Resolve a work_dir, keeping its stripped text when it cannot be resolved."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def _load_slots(root: Path) -> list[AdmissionSlot]:
    try:
        return _admission_persistence.load_slots(root)
    except (TypeError, ValueError) as exc:
        raise AdmissionStoreCorruptError(
            "Admission slot file contains an invalid process record: "
            f"{_admission_persistence.admission_path(root)}"
        ) from exc


def _inactive_engine_process_state(value: str) -> str:
    state = str(value or "").strip().lower()
    if state not in {ENGINE_PROCESS_PENDING, ENGINE_PROCESS_IDLE}:
        raise ValueError(
            "Engine process state can be made active only with set_slot_engine_process"
        )
    return state


def _updated_inactive_engine_process_state(
    slot: AdmissionSlot,
    value: str | None,
) -> str:
    if value is None:
        return slot.engine_process_state
    state = _inactive_engine_process_state(value)
    if slot.engine_process_state == ENGINE_PROCESS_ACTIVE:
        raise ValueError("Cannot discard an active engine identity through metadata update")
    return state


def _slot_owner_alive(slot: AdmissionSlot) -> bool:
    if process_utils.process_identity_alive(
        slot.owner_pid, slot.process_start_ticks, slot.owner_boot_id
    ):
        return True
    if slot.engine_process_state == ENGINE_PROCESS_PENDING:
        # A dead child with a pending marker may have died in the tiny
        # Popen-to-record interval.  Retain capacity instead of guessing.
        return True
    if slot.engine_process_state == ENGINE_PROCESS_ACTIVE:
        # Active identities are removed only by the child registrar or orphan
        # recovery. A generic capacity read must never race either path and
        # discard the sole durable record just because the group exited.
        return True
    return False


def _updated_slot_metadata(
    slot: AdmissionSlot,
    *,
    owner_pid: int,
    state: str,
    work_dir: str | Path | None,
    queue_id: str | None,
    app_name: str | None,
    task_id: str | None,
    engine_process_state: str | None,
    source: str | None = None,
) -> AdmissionSlot:
    """Apply metadata and owner changes together to the same locked record.

    Activation defaults to the caller's PID. A metadata update keeps the
    current owner by default. Both must verify any new owner and neither
    may transfer an active or pending engine.
    """
    if type(owner_pid) is not int or owner_pid <= 0:
        raise ValueError("Admission slot owner PID must be a positive integer")
    transfer = owner_pid != slot.owner_pid
    if transfer and slot.engine_process_state in {ENGINE_PROCESS_ACTIVE, ENGINE_PROCESS_PENDING}:
        raise ValueError("Cannot transfer ownership of an active or pending engine slot")
    owner_start_ticks = (
        process_utils.process_start_ticks(owner_pid) if transfer else slot.process_start_ticks
    )
    engine_state = _updated_inactive_engine_process_state(slot, engine_process_state)
    owner_boot_id = process_utils.linux_boot_id() if transfer else slot.owner_boot_id
    if owner_start_ticks is None or owner_boot_id is None:
        raise ValueError("Cannot verify admission slot owner process identity")
    return replace(
        slot,
        state=state,
        work_dir=slot.work_dir if work_dir is None else _normalize_work_dir_lenient(work_dir),
        queue_id=slot.queue_id if queue_id is None else queue_id.strip(),
        source=slot.source if source is None else source.strip(),
        app_name=slot.app_name if app_name is None else app_name.strip(),
        task_id=slot.task_id if task_id is None else task_id.strip(),
        owner_pid=owner_pid,
        process_start_ticks=owner_start_ticks,
        owner_boot_id=owner_boot_id,
        engine_process_state=engine_state,
    )


@contextmanager
def admission_lock(root: str | Path) -> Iterator[None]:
    resolved_root = resolve_root_path(root)
    # The store owns its directory (by default ``<runs_root>/.admission``)
    # beneath an already existing root; a missing runs root stays missing.
    resolved_root.mkdir(exist_ok=True)
    with file_lock(_admission_persistence.admission_lock_path(resolved_root)):
        yield


@dataclass(frozen=True)
class AdmissionStore:
    """Lock/load/mutate/save primitive for one admission root.

    The module-level functions are the slot operations and the public API;
    every one of them runs through this object so the lock discipline and the
    liveness filter live in one place. Callers hold an instance only to reach
    ``path`` or a non-normalizing ``list_slots`` read.
    """

    root: Path

    @classmethod
    def for_root(cls, root: str | Path) -> Self:
        return cls(root=resolve_root_path(root))

    @property
    def path(self) -> Path:
        return _admission_persistence.admission_path(self.root)

    def list_slots(
        self, *, normalize_file: bool = False, owned: SlotOwnership | None = None
    ) -> list[AdmissionSlot]:
        return self._with_live_slots(
            lambda slots: (slots, False), owned, normalize_file=normalize_file
        )

    def mutate_live_slots(
        self,
        mutator: Callable[[list[AdmissionSlot]], tuple[_MutationResultT, bool]],
        *,
        owned: SlotOwnership | None = None,
    ) -> _MutationResultT:
        """Mutate the live records; dead records ``owned`` excludes are saved unchanged."""
        return self._with_live_slots(mutator, owned)

    def _with_live_slots(
        self,
        operation: Callable[[list[AdmissionSlot]], tuple[_MutationResultT, bool]],
        owned: SlotOwnership | None,
        *,
        normalize_file: bool = False,
    ) -> _MutationResultT:
        """Show only live slots to the operation and preserve excluded records on write."""
        with admission_lock(self.root):
            recorded = _load_slots(self.root)
            live, retained = _live_and_retained_slots(recorded, owned)
            # Decide before the operation can add or remove live records.
            dropped = len(recorded) != len(live) + len(retained)
            result, changed = operation(live)
            if changed or (normalize_file and dropped and self.path.exists()):
                _admission_persistence.save_slots(self.root, [*live, *retained])
            return result

    def mutate_all_slots(
        self,
        mutator: Callable[[list[AdmissionSlot]], tuple[_MutationResultT, bool]],
    ) -> _MutationResultT:
        """Mutate records without first discarding a dead process owner.

        Engine recovery must still be able to update a slot after its child
        owner has died and after the recorded engine group has just exited.
        """
        with admission_lock(self.root):
            slots = _load_slots(self.root)
            result, changed = mutator(slots)
            if changed:
                _admission_persistence.save_slots(self.root, slots)
            return result

    def mutate_slot_by_token(
        self,
        token: str,
        updater: Callable[[AdmissionSlot], tuple[_MutationResultT, AdmissionSlot | None]],
        *,
        missing_result: _MutationResultT,
        save_on_missing: bool = False,
        owned: SlotOwnership | None = None,
    ) -> _MutationResultT:
        def mutate(slots: list[AdmissionSlot]) -> tuple[_MutationResultT, bool]:
            for index, slot in enumerate(slots):
                if slot.token != token:
                    continue
                result, updated_slot = updater(slot)
                if updated_slot is None:
                    return result, False
                slots[index] = updated_slot
                return result, True
            return missing_result, save_on_missing

        return self.mutate_live_slots(mutate, owned=owned)


def reconcile_stale_slots(root: str | Path, *, owned: SlotOwnership | None = None) -> int:
    """Drop dead-owner slots (only those ``owned`` accepts); return how many were removed."""

    def reconcile(slots: list[AdmissionSlot]) -> tuple[int, bool]:
        kept = [
            slot
            for slot in slots
            if _slot_owner_alive(slot) or (owned is not None and not owned(slot))
        ]
        removed = len(slots) - len(kept)
        if removed:
            slots[:] = kept
        return removed, bool(removed)

    return AdmissionStore.for_root(root).mutate_all_slots(reconcile)


def list_slots(root: str | Path, *, owned: SlotOwnership | None = None) -> list[AdmissionSlot]:
    return AdmissionStore.for_root(root).list_slots(normalize_file=True, owned=owned)


def list_all_slots(root: str | Path) -> list[AdmissionSlot]:
    store = AdmissionStore.for_root(root)
    with admission_lock(store.root):
        return _load_slots(store.root)


def read_active_slot_count(root: str | Path) -> int:
    """Count live admission slots without locking or mutating the store.

    Passive observers need the same conservative liveness semantics as
    :func:`list_slots`, but must not prune or rewrite durable worker state.
    Pending and active engine-process records therefore remain counted until
    the explicit recovery path resolves them.
    """

    store = AdmissionStore.for_root(root)
    return sum(1 for slot in _load_slots(store.root) if _slot_owner_alive(slot))


def get_slot(root: str | Path, token: str) -> AdmissionSlot | None:
    return next((slot for slot in list_all_slots(root) if slot.token == token), None)


def live_queue_slot_keys_for_slots(
    slots: Iterable[AdmissionSlot],
) -> tuple[set[tuple[str, str]], set[str]]:
    scoped_keys: set[tuple[str, str]] = set()
    unscoped_ids: set[str] = set()
    for slot in slots:
        queue_id = str(slot.queue_id).strip()
        if not queue_id:
            continue
        work_dir = _normalize_work_dir_strict(slot.work_dir)
        if work_dir:
            scoped_keys.add((queue_id, work_dir))
        else:
            unscoped_ids.add(queue_id)
    return scoped_keys, unscoped_ids


def _normalize_work_dir_strict(value: str) -> str:
    """Resolve a work_dir; an unresolvable path raises OSError instead of keeping its text."""
    text = str(value or "").strip()
    if not text:
        return ""
    return str(Path(text).expanduser().resolve())


def reserve_slot(
    root: str | Path,
    limit: int,
    *,
    source: str,
    app_name: str = "",
    task_id: str = "",
    state: str = SLOT_STATE_ACTIVE,
    work_dir: str | Path = "",
    queue_id: str = "",
    owner_pid: int | None = None,
    engine_process_state: str = ENGINE_PROCESS_IDLE,
    engine_launch_gated: bool = False,
    owned: SlotOwnership | None = None,
) -> str | None:
    store = AdmissionStore.for_root(root)

    def reserve(slots: list[AdmissionSlot]) -> tuple[str | None, bool]:
        if len(slots) >= max(1, int(limit)):
            # Nothing changed; do not rewrite the file for a refused reservation.
            return None, False
        token = unique_timestamped_token("slot", {slot.token for slot in slots})
        if type(engine_launch_gated) is not bool:
            raise ValueError("Admission engine launch-gated flag must be a boolean")
        resolved_owner_pid = owner_pid if owner_pid is not None else os.getpid()
        if type(resolved_owner_pid) is not int or resolved_owner_pid <= 0:
            raise ValueError("Admission slot owner PID must be a positive integer")
        inactive_engine_process_state = _inactive_engine_process_state(engine_process_state)
        owner_start_ticks = process_utils.process_start_ticks(resolved_owner_pid)
        owner_boot_id = process_utils.linux_boot_id()
        if owner_start_ticks is None or owner_boot_id is None:
            raise ValueError("Cannot verify admission slot owner process identity")
        slots.append(
            AdmissionSlot(
                token=token,
                owner_pid=resolved_owner_pid,
                process_start_ticks=owner_start_ticks,
                source=source.strip(),
                acquired_at=now_utc_iso(),
                owner_boot_id=owner_boot_id,
                app_name=app_name.strip(),
                task_id=task_id.strip(),
                state=state.strip() or SLOT_STATE_ACTIVE,
                work_dir=_normalize_work_dir_lenient(work_dir),
                queue_id=queue_id.strip(),
                engine_process_state=inactive_engine_process_state,
                engine_launch_gated=engine_launch_gated,
            )
        )
        return token, True

    return store.mutate_live_slots(reserve, owned=owned)


def activate_reserved_slot(
    root: str | Path,
    token: str,
    *,
    state: str = SLOT_STATE_ACTIVE,
    work_dir: str | Path | None = None,
    queue_id: str | None = None,
    owner_pid: int | None = None,
    source: str | None = None,
    app_name: str | None = None,
    task_id: str | None = None,
    engine_process_state: str | None = None,
    owned: SlotOwnership | None = None,
) -> AdmissionSlot | None:
    def activate(slot: AdmissionSlot) -> tuple[AdmissionSlot, AdmissionSlot]:
        updated = _updated_slot_metadata(
            slot,
            owner_pid=os.getpid() if owner_pid is None else owner_pid,
            state=state.strip() or slot.state or SLOT_STATE_ACTIVE,
            work_dir=work_dir,
            queue_id=queue_id,
            source=source,
            app_name=app_name,
            task_id=task_id,
            engine_process_state=engine_process_state,
        )
        return updated, updated

    return AdmissionStore.for_root(root).mutate_slot_by_token(
        token,
        activate,
        missing_result=None,
        owned=owned,
    )


def release_slot(root: str | Path, token: str) -> bool:
    def release(slots: list[AdmissionSlot]) -> tuple[bool, bool]:
        for index, slot in enumerate(slots):
            if slot.token != token:
                continue
            if slot.engine_process_state in {ENGINE_PROCESS_ACTIVE, ENGINE_PROCESS_PENDING}:
                raise RuntimeError(
                    f"Cannot release admission slot while an engine launch may be active: {token}"
                )
            del slots[index]
            return True, True
        return False, False

    return AdmissionStore.for_root(root).mutate_all_slots(release)


def _update_engine_slot(
    root: str | Path,
    token: str,
    update: Callable[[AdmissionSlot], AdmissionSlot | None],
) -> AdmissionSlot | None:
    """Update a single record even after its owner has died.

    Returning None refuses the update. Returning the original frozen slot
    acknowledges an already completed transition without rewriting the file.
    """

    def mutate(slots: list[AdmissionSlot]) -> tuple[AdmissionSlot | None, bool]:
        for index, slot in enumerate(slots):
            if slot.token != token:
                continue
            updated = update(slot)
            if updated is None or updated is slot:
                return updated, False
            slots[index] = updated
            return updated, True
        return None, False

    return AdmissionStore.for_root(root).mutate_all_slots(mutate)


def set_slot_engine_process(
    root: str | Path,
    token: str,
    *,
    pid: int,
    pgid: int,
    process_start_ticks: int,
    process_boot_id: str | None = None,
) -> AdmissionSlot | None:
    if any(type(value) is not int for value in (pid, pgid, process_start_ticks)):
        raise ValueError("Invalid engine process identity")
    boot_id = (
        process_boot_id.strip()
        if isinstance(process_boot_id, str)
        else process_utils.linux_boot_id() or ""
    )
    if pid <= 0 or pgid != pid or process_start_ticks <= 0 or not boot_id:
        raise ValueError("Invalid engine process identity")

    def update(slot: AdmissionSlot) -> AdmissionSlot:
        if slot.engine_process_state == ENGINE_PROCESS_ACTIVE and slot.engine_identity != (
            pid,
            pgid,
            process_start_ticks,
            boot_id,
        ):
            raise ValueError(f"Admission slot {token} already owns another engine process")
        if slot.engine_process_state not in {ENGINE_PROCESS_PENDING, ENGINE_PROCESS_ACTIVE}:
            raise ValueError(f"Admission slot {token} was not prepared before engine launch")
        if slot.owner_boot_id != boot_id:
            raise ValueError(
                f"Admission slot {token} owner and engine boot identities do not match"
            )
        return replace(
            slot,
            engine_process_state=ENGINE_PROCESS_ACTIVE,
            engine_pid=pid,
            engine_pgid=pgid,
            engine_process_start_ticks=process_start_ticks,
            engine_process_boot_id=boot_id,
        )

    return _update_engine_slot(root, token, update)


def _without_engine_identity(slot: AdmissionSlot, state: str) -> AdmissionSlot:
    return replace(
        slot,
        engine_process_state=state,
        engine_pid=None,
        engine_pgid=None,
        engine_process_start_ticks=None,
        engine_process_boot_id=None,
    )


def _undo_failed_prepare(root: Path, original: AdmissionSlot) -> None:
    """Under the same lock, undo only our pending marker, never an active engine."""
    slots = _load_slots(root)
    for index, slot in enumerate(slots):
        if slot.token != original.token:
            continue
        if (
            slot.owner_pid == original.owner_pid
            and slot.process_start_ticks == original.process_start_ticks
            and slot.owner_boot_id == original.owner_boot_id
            and slot.engine_process_state == ENGINE_PROCESS_PENDING
            and all(value is None for value in slot.engine_identity)
        ):
            slots[index] = replace(slot, engine_process_state=ENGINE_PROCESS_IDLE)
            _admission_persistence.save_slots(root, slots)
        return


def prepare_slot_engine_process(root: str | Path, token: str) -> AdmissionSlot | None:
    """Fence the interval immediately before one engine Popen."""
    admission_store = AdmissionStore.for_root(root)
    current_boot_id = process_utils.linux_boot_id()
    if current_boot_id is None:
        raise ValueError("Cannot verify the current boot identity before engine launch")

    with admission_lock(admission_store.root):
        slots = _load_slots(admission_store.root)
        for index, slot in enumerate(slots):
            if slot.token != token:
                continue
            if slot.engine_process_state != ENGINE_PROCESS_IDLE:
                raise ValueError(f"Admission slot {token} is not a managed idle engine slot")
            if slot.owner_boot_id is None or slot.owner_boot_id != current_boot_id:
                raise ValueError(
                    f"Admission slot {token} has an ambiguous or stale owner boot identity"
                )
            updated = _without_engine_identity(slot, ENGINE_PROCESS_PENDING)
            slots[index] = updated
            try:
                _admission_persistence.save_slots(admission_store.root, slots)
            except BaseException:
                # A directory fsync can fail after atomic replacement but before Popen.
                try:
                    _undo_failed_prepare(admission_store.root, slot)
                except BaseException:  # noqa: BLE001 - preserve the original save failure
                    pass
                raise
            return updated
        return None


def complete_slot_engine_process(
    root: str | Path,
    token: str,
    *,
    expected_owner_pid: int | _ExpectationUnset = _EXPECTATION_UNSET,
    expected_owner_process_start_ticks: int | None | _ExpectationUnset = _EXPECTATION_UNSET,
    expected_owner_boot_id: str | None | _ExpectationUnset = _EXPECTATION_UNSET,
    expected_engine_launch_gated: bool | _ExpectationUnset = _EXPECTATION_UNSET,
    require_pending_without_engine_identity: bool = False,
) -> AdmissionSlot | None:
    """Mark a normally completed child with no engine launch in flight."""

    if (
        expected_engine_launch_gated is not _EXPECTATION_UNSET
        and type(expected_engine_launch_gated) is not bool
    ):
        raise ValueError("Expected engine launch-gated flag must be a boolean")

    def update(slot: AdmissionSlot) -> AdmissionSlot | None:
        if slot.engine_process_state == ENGINE_PROCESS_ACTIVE:
            raise ValueError(f"Admission slot {token} still owns an active engine process")
        expectations = (
            (expected_owner_pid, slot.owner_pid),
            (expected_owner_process_start_ticks, slot.process_start_ticks),
            (expected_owner_boot_id, slot.owner_boot_id),
            (expected_engine_launch_gated, slot.engine_launch_gated),
        )
        if slot.engine_process_state != ENGINE_PROCESS_PENDING:
            if require_pending_without_engine_identity or any(
                expected is not _EXPECTATION_UNSET for expected, _ in expectations
            ):
                return None
            return slot
        if any(
            expected is not _EXPECTATION_UNSET and observed != expected
            for expected, observed in expectations
        ):
            return None
        if require_pending_without_engine_identity and any(
            value is not None for value in slot.engine_identity
        ):
            return None
        return replace(slot, engine_process_state=ENGINE_PROCESS_IDLE)

    return _update_engine_slot(root, token, update)


def clear_slot_engine_process(
    root: str | Path,
    token: str,
    *,
    expected_pid: int | None = None,
    expected_process_start_ticks: int | None = None,
    expected_process_boot_id: str | None | _ExpectationUnset = _EXPECTATION_UNSET,
    next_state: str = ENGINE_PROCESS_IDLE,
) -> AdmissionSlot | None:
    resolved_next_state = _inactive_engine_process_state(next_state)

    def update(slot: AdmissionSlot) -> AdmissionSlot | None:
        if expected_pid is not None and slot.engine_pid != int(expected_pid):
            return None
        if expected_process_start_ticks is not None and slot.engine_process_start_ticks != int(
            expected_process_start_ticks
        ):
            return None
        if (
            expected_process_boot_id is not _EXPECTATION_UNSET
            and slot.engine_process_boot_id != expected_process_boot_id
        ):
            return None
        return _without_engine_identity(slot, resolved_next_state)

    return _update_engine_slot(root, token, update)


def update_slot_metadata(
    root: str | Path,
    token: str,
    *,
    state: str | None = None,
    queue_id: str | None = None,
    app_name: str | None = None,
    task_id: str | None = None,
    work_dir: str | Path | None = None,
    owner_pid: int | None = None,
    engine_process_state: str | None = None,
    owned: SlotOwnership | None = None,
) -> AdmissionSlot | None:
    def update_metadata(slot: AdmissionSlot) -> tuple[AdmissionSlot, AdmissionSlot]:
        updated = _updated_slot_metadata(
            slot,
            owner_pid=slot.owner_pid if owner_pid is None else owner_pid,
            state=slot.state if state is None else state.strip() or slot.state,
            work_dir=work_dir,
            queue_id=queue_id,
            app_name=app_name,
            task_id=task_id,
            engine_process_state=engine_process_state,
        )
        return updated, updated

    return AdmissionStore.for_root(root).mutate_slot_by_token(
        token,
        update_metadata,
        missing_result=None,
        save_on_missing=True,
        owned=owned,
    )
