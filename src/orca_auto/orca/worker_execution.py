"""Worker-child execution of one claimed ORCA queue row.

``run_worker_child_job`` is the child process entry point: it looks up the
claimed row, lets ``recovery_rebind`` move a crash-interrupted claim into a
replacement generation, waits for the parent's admission hand-off, and then
runs the bound generation through ``execute_orca_run``, whose runner stops on a
shutdown or cancel request and re-verifies the immutable snapshot around the
engine launch. Pre-launch rejections are recorded on the queue row,
RAM-scratch capacity refusals return the row to the queue (exit
``ADMISSION_DEFERRED_EXIT_CODE``), and a shutdown or cancel during the run
returns the row to the queue, or marks it cancelled with its replay marker
when cancellation was requested; the parent writes the cancelled result.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from orca_auto.core.admission import admission_dir
from orca_auto.core.engine_scratch import EngineScratchCapacityError
from orca_auto.core.queue.child import ChildWorkerShutdownController, await_parent_admission_handoff
from orca_auto.core.queue.processes import install_shutdown_signal_handlers
from orca_auto.core.queue.store import QueueLockTimeoutError
from orca_auto.core.queue.types import QueueEntry, entry_status_is_running
from orca_auto.core.utils.process import python_interpreter_argv

from .config import AppConfig, load_config
from .execution import execute_orca_run
from .execution_binding import (
    orca_execution_provenance,
    validated_resource_request,
    verify_orca_execution_snapshot,
)
from .orca_runner import StopCause, WorkerShutdownInterrupt
from .output_adoption import completed_out_or_none
from .queue.adapter import (
    cancellation_probe,
    get_entry_by_id,
    mark_failed,
    requeue_running_entry,
)
from .queue.entries import queue_entry_generation_token, queue_entry_reaction_dir
from .recovery_rebind import maybe_rebind_recovery_generation
from .run_context import RunExecutionContext

logger = logging.getLogger(__name__)

# EX_TEMPFAIL: the child returned its row to the queue before ORCA started.
ADMISSION_DEFERRED_EXIT_CODE = 75
WORKER_JOB_MODULE = "orca_auto.orca.commands.worker_child"


def build_worker_child_command(
    *,
    config_path: str,
    queue_root: str | Path,
    queue_id: str,
    admission_token: str | None = None,
    python: Path | None = None,
) -> list[str]:
    """Argv for the child job process (``python -m orca_auto.orca.commands.worker_child``).

    The worker's isolation flags (``-I`` under an installed unit) are carried.
    """
    command = [
        *([str(python), "-I", "-B"] if python else python_interpreter_argv()),
        "-m",
        WORKER_JOB_MODULE,
        "--config",
        str(config_path),
        "--queue-root",
        str(queue_root),
        "--queue-id",
        str(queue_id),
    ]
    if admission_token:
        command.extend(["--admission-token", str(admission_token)])
    return command


def _build_execution_context(
    cfg: AppConfig,
    entry: QueueEntry,
    *,
    admission_token: str,
) -> RunExecutionContext:
    metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
    raw_reaction_dir = Path(queue_entry_reaction_dir(entry)).expanduser()
    reaction_dir = raw_reaction_dir.resolve()
    allowed_root = Path(cfg.runtime.allowed_root).expanduser().resolve()
    if (
        raw_reaction_dir.is_symlink()
        or not reaction_dir.is_relative_to(allowed_root)
        or not reaction_dir.is_dir()
    ):
        raise ValueError("Queued ORCA reaction directory is outside the configured root")
    selected_inp = str(metadata.get("selected_inp") or "").strip()
    source_selected_inp = str(metadata.get("source_selected_inp") or "").strip()
    selected_input_xyz = str(metadata.get("selected_input_xyz") or "").strip()
    snapshot = metadata.get("execution_snapshot")
    if not isinstance(snapshot, dict):
        raise ValueError(
            "Queued ORCA entry predates immutable execution snapshots; drain or resubmit it"
        )
    resource_request = validated_resource_request(
        metadata.get("resource_request"), error="Queued ORCA entry has no resource request"
    )
    # A generation whose bound input already has a completed, analyzer-verified
    # output legitimately carries runtime files: allow them so the run can
    # settle the finished generation in place instead of dying on the pristine
    # check (the crash landed after ORCA finished but before the queue row
    # turned terminal). The run settles from a recorded attempt verdict when
    # one exists, which may be a failure, and adopts the output otherwise.
    selected_inp_path = Path(selected_inp) if selected_inp else None
    completed_adoption = bool(
        selected_inp_path is not None
        and selected_inp_path.is_file()
        and completed_out_or_none(selected_inp_path) is not None
    )
    verified_selected, orca_executable = verify_orca_execution_snapshot(
        reaction_dir,
        snapshot,
        expected_selected_inp=selected_inp,
        expected_source_selected_inp=source_selected_inp,
        expected_selected_input_xyz=selected_input_xyz,
        expected_resource_request=resource_request,
        allow_runtime_outputs=completed_adoption,
    )
    return RunExecutionContext(
        cfg=cfg,
        reaction_dir=reaction_dir,
        selected_inp=verified_selected.expanduser().resolve(),
        source_selected_inp=source_selected_inp,
        selected_input_xyz=selected_input_xyz,
        resource_request=dict(resource_request),
        execution_snapshot=snapshot,
        execution_provenance=orca_execution_provenance(snapshot),
        orca_executable=orca_executable,
        admission_root=admission_dir(cfg.runtime.allowed_root),
        admission_token=admission_token,
        admission_app_name=entry.app_name or None,
        admission_task_id=entry.task_id or None,
        queue_id=entry.queue_id or None,
        queue_generation=queue_entry_generation_token(entry) or None,
    )


def _defer_admission(
    entry: QueueEntry,
    queue_root: Path,
    *,
    reason: str,
) -> int:
    """Return a job that never started to the queue instead of failing it.

    The refusal was raised before the run wrote any state, so the generation is
    still pristine and the next claim reuses it without a recovery rebind. This
    re-asks for a resource; it never reruns a calculation.
    """
    queue_id = entry.queue_id
    requeued = requeue_running_entry(
        queue_root,
        queue_id,
        expected_entry=entry,
        admission_deferral_reason=reason,
    )
    if requeued:
        logger.warning("ORCA job %s waits for RAM scratch capacity: %s", queue_id, reason)
    else:
        logger.error(
            "ORCA job %s could not be returned to the queue after a RAM scratch "
            "capacity refusal: %s",
            queue_id,
            reason,
        )
    # Never zero: if the requeue was fenced out the row is still running, and
    # the parent must mark it failed rather than completed.
    return ADMISSION_DEFERRED_EXIT_CODE


def _record_worker_rejection(
    queue_root: Path,
    entry: QueueEntry,
    *,
    reason: str,
    expected_entry: QueueEntry | None = None,
) -> None:
    """Leave a fail-closed prelaunch rejection on the queue row before the child exits.

    The rejection ends the child before any engine runs, so without this the
    parent would only record ``exit_code=1``; the reason itself would survive in
    the journal alone. The rebind may already have written its durable claim
    onto the row, so recovery uses the row as it stands now. A fresh claim
    supplies its original publication generation instead. In both cases the
    mark is additionally fenced under the queue lock to the dequeue this child
    was handed: ``started_at`` is cleared by a requeue and re-stamped by every
    re-dequeue, while the rebind never touches it. ``mark_failed`` also refuses
    a row whose cancellation has already been requested, so a racing
    cancellation still wins.
    """

    queue_id = entry.queue_id
    current = get_entry_by_id(queue_root, queue_id)
    recorded = current is not None and mark_failed(
        queue_root,
        queue_id,
        error=reason,
        expected_entry=current if expected_entry is None else expected_entry,
        require_running_started_at=str(entry.started_at),
    )
    if not recorded:
        logger.info(
            "Worker rejection for %s left to the parent finalizer: %s",
            queue_id,
            reason,
        )


def _cancellation_requested(probe: Callable[[], bool]) -> bool:
    try:
        return probe()
    except QueueLockTimeoutError:
        return False


def process_dequeued_entry(
    cfg: AppConfig,
    entry: QueueEntry,
    *,
    queue_root: Path,
    admission_token: str,
    shutdown_requested: Callable[[], bool] | None = None,
) -> int:
    probe = cancellation_probe(queue_root, entry)
    try:
        context = _build_execution_context(cfg, entry, admission_token=admission_token)
    except (ValueError, OSError) as exc:
        _record_worker_rejection(
            queue_root,
            entry,
            reason=f"execution rejected: {exc}",
            expected_entry=entry,
        )
        raise
    if shutdown_requested is not None and shutdown_requested():
        raise WorkerShutdownInterrupt(cause=StopCause.WORKER_SHUTDOWN)

    cancel_observed_at_stop = False

    def stop_requested() -> bool:
        nonlocal cancel_observed_at_stop
        if _cancellation_requested(probe):
            cancel_observed_at_stop = True
            return True
        if shutdown_requested is not None and shutdown_requested():
            return True
        return False

    def classify_stop_cause() -> StopCause:
        if cancel_observed_at_stop:
            return StopCause.CANCEL_REQUESTED
        try:
            if probe():
                return StopCause.CANCEL_REQUESTED
        except QueueLockTimeoutError:
            pass
        return StopCause.WORKER_SHUTDOWN

    try:
        return execute_orca_run(
            context, stop_requested=stop_requested, stop_cause=classify_stop_cause
        )
    except EngineScratchCapacityError as exc:
        return _defer_admission(entry, queue_root, reason=str(exc))


def run_worker_child_job(
    *,
    config_path: str,
    queue_root: str | Path,
    queue_id: str,
    admission_token: str,
    await_parent_admission_handoff_fn: Callable[
        [str | Path, str], bool
    ] = await_parent_admission_handoff,
) -> int:
    controller = ChildWorkerShutdownController()
    cfg = load_config(config_path)
    resolved_queue_root = Path(queue_root).expanduser().resolve()
    entry = get_entry_by_id(resolved_queue_root, queue_id)
    if entry is not None:
        try:
            entry = maybe_rebind_recovery_generation(entry, queue_root=resolved_queue_root, cfg=cfg)
        except (ValueError, FileExistsError) as exc:
            _record_worker_rejection(
                resolved_queue_root,
                entry,
                reason=f"crash recovery rejected: {exc}",
            )
            raise
    if entry is None or not entry_status_is_running(entry):
        return 1
    if admission_token and not await_parent_admission_handoff_fn(
        admission_dir(cfg.runtime.allowed_root),
        admission_token,
    ):
        return 1
    install_shutdown_signal_handlers(controller.request)
    # The child's slot mutations follow execution._child_admission_slot; the
    # parent releases the slot after this process exits, however it exits.
    try:
        return process_dequeued_entry(
            cfg,
            entry,
            queue_root=resolved_queue_root,
            admission_token=admission_token,
            shutdown_requested=controller.is_requested,
        )
    except WorkerShutdownInterrupt:
        # The child leaves only attempt and scratch evidence. The parent's
        # settlement (terminal_state.record_cancelled_run_state) is the one
        # writer of a cancelled final_result, also for a child killed before
        # it could write anything (ADR 0008).
        requeue_running_entry(
            resolved_queue_root,
            queue_id,
            expected_entry=entry,
            expected_task_id=entry.task_id or None,
        )
        return 0


__all__ = [
    "WORKER_JOB_MODULE",
    "build_worker_child_command",
    "process_dequeued_entry",
    "run_worker_child_job",
]
