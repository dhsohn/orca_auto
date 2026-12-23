"""Terminal ``job_state.json`` synthesis for runs that never wrote their own outcome.

These writers run under ``run.lock`` and fail closed whenever the state on disk
belongs to a different generation than the queue row being replayed.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..attempt.reporting import build_final_result, last_out_path_from_state
from ..attempt.resume import CRASHED_RECOVERY_REASON
from ..report.publication import write_report_files
from ..run_lock import acquire_run_lock
from ..state import finalize_state, new_state
from ..state_reading import (
    load_generation_state,
    read_run_state,
    state_path,
    verified_generation_artifact_target,
)
from ..statuses import TERMINAL_RUN_STATUS_VALUES, AnalyzerStatus, RunStatus
from ..types import RunState
from .models import TerminalReplayWorkItem
from .terminal_marker import (
    StateGenerationFingerprint,
    TerminalGenerationVerdict,
    run_state_read_fingerprint,
    terminal_generation_verdict,
    terminal_status_from_run_state,
)

logger = logging.getLogger(__name__)


def _load_state_for_terminal_generation(
    job_dir: Path,
    *,
    expected_job_id: str,
    observed_state: StateGenerationFingerprint | None = None,
) -> RunState | None:
    """The state to finalize, ``None`` to synthesize a fresh one, or a fail-closed error."""
    state_file = state_path(job_dir)
    # The read's own classification decides presence: a corrupt state (a
    # broken symlink included) is present and unreadable, never absent.
    read = read_run_state(job_dir)
    state = read.state
    current = run_state_read_fingerprint(read)
    observed_run_id = (
        observed_state.run_id
        if observed_state is not None
        and observed_state.readable
        and observed_state.job_id == expected_job_id
        else ""
    )
    verdict = terminal_generation_verdict(
        current,
        task_id=expected_job_id,
        observed=observed_state,
        expected_run_id=observed_run_id,
    )
    target = f"job_dir={job_dir} expected_job_id={expected_job_id}"
    state_job_id = current.job_id or "<missing>"
    if verdict is TerminalGenerationVerdict.OWNED:
        return state
    if verdict is TerminalGenerationVerdict.ABSENT:
        return None
    if verdict in (
        TerminalGenerationVerdict.PREVIOUS_TERMINAL,
        TerminalGenerationVerdict.UNOBSERVED_PREVIOUS_TERMINAL,
    ):
        # Synthesize a fresh state for the expected queue task instead of
        # relabeling the previous generation's result.
        logger.info(
            "Ignoring previous-generation terminal ORCA state: "
            "job_dir=%s expected_job_id=%s state_job_id=%s",
            job_dir,
            expected_job_id,
            current.job_id,
        )
        return None
    if verdict is TerminalGenerationVerdict.UNREADABLE:
        raise RuntimeError(f"ORCA run state is unreadable: {state_file}")
    if verdict in (
        TerminalGenerationVerdict.DISAPPEARED,
        TerminalGenerationVerdict.DISAPPEARED_UNVERIFIED,
    ):
        raise RuntimeError(f"ORCA terminal replay state disappeared after its queue mark: {target}")
    if verdict is TerminalGenerationVerdict.RESTARTED:
        assert observed_state is not None
        raise RuntimeError(
            "ORCA terminal replay observed a new run for the expected task "
            f"after marking a different state generation: {target} "
            f"observed_job_id={observed_state.job_id}"
        )
    if verdict is TerminalGenerationVerdict.NEWER_RUN:
        raise RuntimeError(f"ORCA terminal replay observed a newer run for the same task: {target}")
    if verdict in (
        TerminalGenerationVerdict.REPLACED,
        TerminalGenerationVerdict.REPLACED_UNVERIFIED,
    ):
        raise RuntimeError(
            "ORCA terminal replay was superseded by another state generation: "
            f"{target} state_job_id={state_job_id}"
        )
    if verdict is TerminalGenerationVerdict.OTHER_ACTIVE:
        raise RuntimeError(
            "ORCA terminal replay observed another active state generation: "
            f"{target} state_job_id={current.job_id}"
        )
    # UNIDENTIFIED_ACTIVE or UNOBSERVED_OTHER_ACTIVE: possibly the live generation.
    raise RuntimeError(
        f"ORCA run state belongs to a different active generation: {target} "
        f"state_job_id={state_job_id}"
    )


def _execution_result(state: RunState) -> dict[str, Any]:
    """Notification claims are root bookkeeping, not execution facts."""
    result = dict(state.get("final_result") or {})
    result.pop("finished_notification_claimed_at", None)
    result.pop("finished_notification_sent_at", None)
    return result


def generation_terminal_state(
    job_dir: Path, root: RunState, *, queue_id: str, queue_generation: str
) -> RunState | None:
    """Read an outcome committed before a crash interrupted the root refresh.

    A terminal result for a sibling, an older run, or an unverifiable directory
    must never be adopted or overwritten. Only current, bound runs have a queue
    generation. The caller must recheck under run.lock before writing.
    """
    if not root.get("queue_generation"):
        return None
    target = verified_generation_artifact_target(job_dir, root)
    if target is None:
        raise RuntimeError("Cannot verify ORCA execution generation for terminal replay")
    loaded = load_generation_state(target[0])
    if loaded is None:
        raise RuntimeError("Cannot read ORCA execution generation for terminal replay")
    _, execution = loaded
    if (
        not root.get("run_id")
        or root.get("reaction_dir") != str(job_dir)
        or root.get("queue_id") != queue_id
        or root.get("queue_generation") != queue_generation
        or any(
            execution.get(key) != root.get(key)
            for key in (
                "job_id",
                "run_id",
                "queue_id",
                "queue_generation",
                "reaction_dir",
                "selected_inp",
                "execution_provenance",
            )
        )
        or verified_generation_artifact_target(job_dir, execution) != target
    ):
        raise RuntimeError("ORCA execution generation identity conflicts with terminal replay")
    status = terminal_status_from_run_state(execution)
    root_status = terminal_status_from_run_state(root)
    if (
        (status and status != execution.get("status"))
        or (not status and execution.get("status") in TERMINAL_RUN_STATUS_VALUES)
        or (not root_status and root.get("status") in TERMINAL_RUN_STATUS_VALUES)
        or (
            root_status
            and (
                root_status != status
                or root_status != root.get("status")
                or _execution_result(root) != _execution_result(execution)
            )
        )
    ):
        raise RuntimeError("Conflicting ORCA terminal outcomes in root and generation")
    return execution if status else None


def _closed_predecessor(job_dir: Path, state: RunState, item: TerminalReplayWorkItem) -> bool:
    """Allow only a closed crash matching the claim or the replacement's lineage."""
    if (
        item.observed_status == RunStatus.COMPLETED.value
        or terminal_status_from_run_state(state) != RunStatus.FAILED.value
        or _execution_result(state).get("reason") != CRASHED_RECOVERY_REASON
        or not item.execution_provenance
    ):
        return False
    if item.claimed_generation:
        return (
            state.get("queue_generation") == item.claimed_generation
            and state.get("selected_inp") == item.selected_inp
            and state.get("execution_provenance") == item.execution_provenance
        )
    recovery = item.execution_provenance.get("recovery")
    if not isinstance(recovery, Mapping) or not recovery:
        return False
    previous = Path(str(state.get("selected_inp") or "")).parent
    target = verified_generation_artifact_target(
        job_dir,
        {"selected_inp": item.selected_inp, "execution_provenance": item.execution_provenance},
    )
    return (
        target is not None
        and previous != target[0]
        and recovery.get("previous_execution_dir") == str(previous)
        and recovery.get("previous_generation_name") == previous.name
        and read_run_state(target[0]).kind == "missing"
    )


def confirm_completed_run_state(
    job_dir: Path, item: TerminalReplayWorkItem
) -> tuple[str | None, str | None]:
    """A zero child exit needs the run's own terminal evidence, never synthesis."""
    return _record_terminal_run_state(
        job_dir,
        status=RunStatus.COMPLETED,
        reason="",
        fallback_job_id=item.task_id,
        observed_state=item.observed_state,
        replay=item,
    )


def _record_terminal_run_state(
    job_dir: Path,
    *,
    status: RunStatus,
    reason: str,
    fallback_job_id: str | None = None,
    selected_inp: str | None = None,
    observed_state: StateGenerationFingerprint | None = None,
    execution_provenance: Mapping[str, Any] | None = None,
    replay: TerminalReplayWorkItem | None = None,
) -> tuple[str | None, str | None]:
    """Write a terminal run state for a run that never recorded its own outcome.

    A run stopped by a signal or an exited child never writes its terminal
    result, so the run state lingers as ``running``. That leaves a stale run
    snapshot in the activity list and starves the terminal notification
    (which requires ``final_result``). Persist the outcome here instead.

    Returns ``(run_id, terminal_status)``: the run_id when known (so the queue
    entry can be matched to this snapshot) and the terminal status now recorded
    in the run state -- ``status`` when we wrote it, or a pre-existing terminal
    status we refused to clobber. When no state exists yet, a minimal state is
    created from the queue identity so indexing cannot fall back to ``unknown``.
    """
    expected_job_id = str(fallback_job_id or "").strip()
    with acquire_run_lock(job_dir):
        state = _load_state_for_terminal_generation(
            job_dir,
            expected_job_id=expected_job_id,
            observed_state=observed_state,
        )
        if state is not None and replay is not None and state.get("queue_generation"):
            if state.get("job_id") != replay.task_id or (
                replay.recorded_run_id and replay.recorded_run_id != state.get("run_id")
            ):
                raise RuntimeError("ORCA terminal replay does not match the queued execution")
            predecessor = _closed_predecessor(job_dir, state, replay)
            if not predecessor and (
                state.get("selected_inp") != replay.selected_inp
                or state.get("execution_provenance") != replay.execution_provenance
            ):
                raise RuntimeError("ORCA terminal replay does not match the queued execution")
            execution = generation_terminal_state(
                job_dir,
                state,
                queue_id=replay.queue_id,
                queue_generation=state["queue_generation"]
                if predecessor
                else replay.queue_generation,
            )
            if execution is not None:
                if predecessor:
                    # The child stopped before starting another execution. The
                    # earlier crashed run stays frozen. The queue retains the
                    # precise rejection or exit error.
                    return execution.get("run_id"), RunStatus.FAILED.value
                root_terminal = terminal_status_from_run_state(state)
                if status != RunStatus.COMPLETED or not root_terminal:
                    # Failed and cancelled exits refresh the root before slot release.
                    # Keep its verified notification claims, which the generation omits.
                    result = (
                        state.get("final_result")
                        if root_terminal
                        else execution.get("final_result")
                    )
                    assert result is not None
                    finalize_state(
                        job_dir, execution, status=execution["status"], final_result=result
                    )
                # The publisher preserves an existing terminal report and its receipts.
                if not write_report_files(job_dir, execution).get("report_json"):
                    raise RuntimeError("ORCA terminal report publication is not ready")
                return execution.get("run_id"), execution["status"]
        elif replay is not None and replay.execution_provenance:
            # Never use a missing or unbound root to overwrite a bound generation.
            target = verified_generation_artifact_target(
                job_dir,
                {
                    "selected_inp": replay.selected_inp,
                    "execution_provenance": replay.execution_provenance,
                },
            )
            if target is not None:
                prior = read_run_state(target[0])
                if prior.state is not None and prior.state.get("queue_generation"):
                    raise RuntimeError("Bound ORCA execution lacks a matching root identity")
        if status == RunStatus.COMPLETED:
            if state is not None and terminal_status_from_run_state(state):
                return state.get("run_id") or None, terminal_status_from_run_state(state)
            raise RuntimeError("terminal run state is not ready for the completed queue entry")
        if state is None:
            selected_text = str(selected_inp or "").strip()
            selected_path = Path(selected_text).expanduser() if selected_text else job_dir / "-"
            if not selected_path.is_absolute():
                selected_path = job_dir / selected_path
            state = new_state(job_dir, selected_path)
            if expected_job_id:
                state["job_id"] = expected_job_id
        if execution_provenance and not (
            state.get("execution_provenance") and terminal_status_from_run_state(state) is not None
        ):
            # Published terminal evidence belongs to the execution that wrote it.
            # Replaying with a newer projection must not backfill old reports or
            # replace their captured source identities.
            state["execution_provenance"] = dict(execution_provenance)
        run_id = str(state.get("run_id") or "").strip() or None
        final_result = state.get("final_result")
        if isinstance(final_result, dict):
            existing_status = str(final_result.get("status") or "").strip()
            if existing_status in TERMINAL_RUN_STATUS_VALUES:
                # A real terminal outcome was already recorded (e.g. the run finished
                # just before cancellation landed); do not clobber it, and report the
                # real status so the queue entry is reconciled to what actually
                # happened instead of being mislabeled with the requested status.
                finalize_state(
                    job_dir,
                    state,
                    status=existing_status,
                    final_result=final_result,
                )
                write_report_files(job_dir, state)
                return run_id, existing_status
        terminal_result = build_final_result(
            status=status,
            analyzer_status=AnalyzerStatus.INCOMPLETE,
            reason=reason,
            last_out_path=last_out_path_from_state(state),
        )
        finalize_state(job_dir, state, status=status, final_result=terminal_result)
        write_report_files(job_dir, state)
        return run_id, status.value


def record_cancelled_run_state(
    job_dir: Path,
    *,
    fallback_job_id: str | None = None,
    selected_inp: str | None = None,
    observed_state: StateGenerationFingerprint | None = None,
    execution_provenance: Mapping[str, Any] | None = None,
    replay: TerminalReplayWorkItem | None = None,
) -> tuple[str | None, str | None]:
    """Record the terminal state a signal-interrupted run never wrote."""

    return _record_terminal_run_state(
        job_dir,
        status=RunStatus.CANCELLED,
        reason="cancel_requested",
        fallback_job_id=fallback_job_id,
        selected_inp=selected_inp,
        observed_state=observed_state,
        execution_provenance=execution_provenance,
        replay=replay,
    )


def record_failed_run_state(
    job_dir: Path,
    *,
    fallback_job_id: str | None = None,
    selected_inp: str | None = None,
    reason: str,
    observed_state: StateGenerationFingerprint | None = None,
    execution_provenance: Mapping[str, Any] | None = None,
    replay: TerminalReplayWorkItem | None = None,
) -> tuple[str | None, str | None]:
    """Ensure an exited child has a terminal state for its queue generation."""

    return _record_terminal_run_state(
        job_dir,
        status=RunStatus.FAILED,
        reason=reason,
        fallback_job_id=fallback_job_id,
        selected_inp=selected_inp,
        observed_state=observed_state,
        execution_provenance=execution_provenance,
        replay=replay,
    )


__all__ = [
    "confirm_completed_run_state",
    "generation_terminal_state",
    "record_cancelled_run_state",
    "record_failed_run_state",
]
