"""Exercise both crash windows between terminal execution and publication."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from orca_auto.orca import state
from orca_auto.orca.attempt.reporting import build_final_result
from orca_auto.orca.queue import adapter, settlement, terminal_state
from orca_auto.orca.queue.models import OrcaRunningJob
from orca_auto.orca.queue.terminal_marker import terminal_replay_marker_from_entry
from orca_auto.orca.queue.worker import OrcaQueueWorker
from orca_auto.orca.recovery_rebind import maybe_rebind_recovery_generation
from orca_auto.orca.report.publication import write_report_files
from orca_auto.orca.run_context import bind_queue_identity
from orca_auto.orca.state_reading import load_state, state_path
from orca_auto.orca.worker_execution import _build_execution_context, _record_worker_rejection
from tests.conftest import claim_next_entry
from tests.machine_contract_helpers import validate_common_machine
from tests.process_helpers import FakeManagedProcess
from tests.queue_worker_helpers import queued_submission


@pytest.fixture
def running_sp(tmp_path: Path):
    cfg, config, queued, _ = queued_submission(tmp_path.resolve())
    root = Path(cfg.runtime.allowed_root)
    entry = claim_next_entry(root)
    assert entry is not None and entry.queue_id == queued.queue_id
    ctx = _build_execution_context(cfg, entry, admission_token="unused")
    current = state.new_state(ctx.reaction_dir, ctx.selected_inp)
    bind_queue_identity(current, ctx)
    out = ctx.selected_inp.with_suffix(".out")
    out.write_bytes((Path(__file__).parents[2] / "fixtures/orca_6_1_1/h2_sp.out").read_bytes())
    current["status"] = "running"
    current["attempts"].append(
        {
            "index": 1,
            "inp_path": str(ctx.selected_inp),
            "out_path": str(out),
            "return_code": 0,
            "analyzer_status": "completed",
            "analyzer_reason": "normal_termination",
        }
    )
    state.save_state(ctx.reaction_dir, current)
    result = build_final_result(
        status="completed",
        analyzer_status="completed",
        reason="normal_termination",
        last_out_path=str(out),
        resumed=False,
    )
    return OrcaQueueWorker(cfg, str(config)), entry, ctx.reaction_dir, current, result, out


@pytest.mark.parametrize(
    "path", ["child_error", "cancel", "shutdown", "host_loss", "before_reports", "published"]
)
def test_worker_preserves_committed_result_and_finishes_publication(running_sp, path):
    worker, entry, job_dir, current, result, out = running_sp
    generation = out.parent
    machine = generation / "machine.json"
    output = out.read_bytes()
    if path in ("child_error", "cancel", "shutdown", "host_loss"):
        write = state.atomic_write_confined_bytes

        def fail_root(root, target, *args, **kwargs):
            if target == state_path(job_dir):
                raise OSError("root refresh failed")
            return write(root, target, *args, **kwargs)

        with patch.object(state, "atomic_write_confined_bytes", fail_root):
            with pytest.raises(OSError, match="root refresh failed"):
                state.finalize_state(job_dir, current, status="completed", final_result=result)
        assert load_state(job_dir)["status"] == "running"
    else:
        state.finalize_state(job_dir, current, status="completed", final_result=result)
    assert load_state(generation)["status"] == "completed"
    if path == "published":
        write_report_files(job_dir, current)
    before = {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in generation.iterdir() if p.is_file()
    }
    if path in ("child_error", "cancel", "shutdown"):
        if path == "cancel":
            assert adapter.cancel(worker.queue_root, entry.queue_id)
        job = OrcaRunningJob(
            queue_root=worker.queue_root,
            queue_id=entry.queue_id,
            reaction_dir=str(job_dir),
            process=FakeManagedProcess(poll_result=1),
            admission_token="absent",
            task_id=entry.task_id,
        )
        if path == "shutdown":
            with patch.object(worker, "_stop_child_and_recover_engine", return_value=True):
                worker._shutdown_running_job(job.queue_id, job)
        else:
            worker._finalize_completed_job(job.queue_id, job, 1)
    else:
        if path == "before_reports":
            with patch.object(terminal_state, "write_report_files", side_effect=OSError("busy")):
                worker._reconcile_worker_state()
            pending = adapter.get_entry_by_id(worker.queue_root, entry.queue_id)
            assert terminal_replay_marker_from_entry(pending) is not None
            assert not machine.exists()
            worker = OrcaQueueWorker(worker.cfg, str(worker.queue_root / "orca_auto.yaml"))
        worker._reconcile_worker_state()
    row = adapter.get_entry_by_id(worker.queue_root, entry.queue_id)
    assert row.status.value == "completed" and not row.error
    assert terminal_replay_marker_from_entry(row) is None
    assert row.metadata["run_id"] == current["run_id"]
    assert load_state(job_dir)["final_result"]["reason"] == "normal_termination"
    for p, evidence in before.items():
        assert (p.read_bytes(), p.stat().st_mtime_ns) == evidence
    assert out.read_bytes() == output
    validate_common_machine(machine)


@pytest.mark.parametrize("field", ["run_id", "queue_generation", "status", "owner", "reason"])
def test_replay_refuses_conflicting_generation_without_rewriting_evidence(running_sp, field):
    worker, entry, job_dir, current, result, out = running_sp
    state.finalize_state(job_dir, current, status="completed", final_result=result)
    generation = state_path(out.parent)
    payload = json.loads(generation.read_text())
    if field == "run_id":
        payload["engine_payload"]["run_id"] = "different-run"
    elif field == "queue_generation":
        payload["job"]["generation"] = "different-generation"
    elif field == "reason":
        payload["engine_payload"]["final_result"]["reason"] = "different-reason"
    elif field == "owner":
        payload["engine_payload"]["execution_provenance"]["generation_owner_token"] = (
            "other-owner-token"
        )
    else:
        payload["status"]["state"] = "failed"
        payload["engine_payload"]["final_result"]["status"] = "failed"
    generation.write_text(json.dumps(payload))
    before = generation.read_bytes(), state_path(job_dir).read_bytes()
    assert adapter.mark_failed(worker.queue_root, entry.queue_id, error="exit_code=1")
    row = adapter.get_entry_by_id(worker.queue_root, entry.queue_id)
    item = settlement.work_item_for_row(worker.queue_root, row)
    with pytest.raises(RuntimeError, match="conflicts|Conflicting"):
        settlement.prepare(item)
    assert before == (generation.read_bytes(), state_path(job_dir).read_bytes())
    assert not (out.parent / "machine.json").exists()


@pytest.mark.parametrize(
    "mismatch",
    [
        {"recorded_run_id": "different-run"},
        {"selected_inp": "other.inp"},
        {"execution_provenance": None},
    ],
)
def test_replay_checks_queue_identity_before_republishing_a_committed_result(running_sp, mismatch):
    worker, entry, job_dir, current, result, out = running_sp
    state.finalize_state(job_dir, current, status="completed", final_result=result)
    assert adapter.mark_failed(worker.queue_root, entry.queue_id, error="exit_code=1")
    row = adapter.get_entry_by_id(worker.queue_root, entry.queue_id)
    item = settlement.work_item_for_row(worker.queue_root, row)
    files = (state_path(job_dir), state_path(out.parent))
    before = [path.read_bytes() for path in files]

    with pytest.raises(RuntimeError, match="does not match the queued execution"):
        settlement.prepare(replace(item, **mismatch))

    assert [path.read_bytes() for path in files] == before
    assert not (out.parent / "machine.json").exists()


@pytest.mark.parametrize("reject", [False, True], ids=["after_rebind", "rebind_rejected"])
def test_rebind_failure_settles_and_releases(running_sp, reject):
    worker, entry, job_dir, _, _, out = running_sp
    root = worker.queue_root
    out.write_text("interrupted mid-run\n", encoding="utf-8")
    if reject:
        Path(entry.metadata["source_selected_inp"]).write_text("!Changed\n", encoding="utf-8")
        with pytest.raises(ValueError, match="source input changed") as caught:
            maybe_rebind_recovery_generation(entry, queue_root=root, cfg=worker.cfg)
        _record_worker_rejection(root, entry, reason=f"crash recovery rejected: {caught.value}")
    else:
        new_entry = maybe_rebind_recovery_generation(entry, queue_root=root, cfg=worker.cfg)
        assert new_entry.metadata["selected_inp"] != entry.metadata["selected_inp"]
    assert load_state(job_dir)["final_result"]["reason"] == "crashed_recovery"
    before = {p: p.read_bytes() for p in out.parent.iterdir() if p.is_file()}
    # The child exits before the replacement execution can write any state.
    job = OrcaRunningJob(
        queue_root=root,
        queue_id=entry.queue_id,
        reaction_dir=str(job_dir),
        process=FakeManagedProcess(poll_result=1),
        admission_token="absent",
        task_id=entry.task_id,
    )
    with patch.object(
        worker, "_release_admission_slot", wraps=worker._release_admission_slot
    ) as release:
        worker._finalize_completed_job(job.queue_id, job, 1)
        release.assert_called_once_with(job.admission_token)
    row = adapter.get_entry_by_id(root, entry.queue_id)
    assert row.status.value == "failed"
    assert terminal_replay_marker_from_entry(row) is None
    assert job.finalization is None
    assert out.read_text(encoding="utf-8") == "interrupted mid-run\n"
    assert before == {p: p.read_bytes() for p in out.parent.iterdir() if p.is_file()}


@pytest.mark.parametrize("missing", [False, True], ids=["unbound", "absent"])
def test_replay_does_not_synthesize_over_bound_result_without_root_identity(running_sp, missing):
    worker, entry, job_dir, current, result, out = running_sp
    state.finalize_state(job_dir, current, status="completed", final_result=result)
    root = state_path(job_dir)
    generation = state_path(out.parent)
    original = generation.read_bytes()
    if missing:
        root.unlink()
    else:
        payload = json.loads(root.read_text())
        del payload["job"]["generation"]
        root.write_text(json.dumps(payload))
    assert adapter.mark_failed(worker.queue_root, entry.queue_id, error="exit_code=1")
    row = adapter.get_entry_by_id(worker.queue_root, entry.queue_id)
    item = settlement.work_item_for_row(worker.queue_root, row)
    with pytest.raises(RuntimeError, match="matching root identity"):
        settlement.prepare(item)
    assert generation.read_bytes() == original
    assert not (out.parent / "machine.json").exists()


def test_failed_replay_refreshes_root_without_losing_notification_claim(running_sp):
    worker, entry, job_dir, current, _, out = running_sp
    out.write_text("ORCA finished by error termination\n", encoding="utf-8")
    current["attempts"][0].update(
        return_code=1, analyzer_status="failed", analyzer_reason="error_termination"
    )
    result = build_final_result(
        status="failed",
        analyzer_status="failed",
        reason="error_termination",
        last_out_path=str(out),
        resumed=False,
    )
    claim = "2026-12-01T03:04:05Z"
    result["finished_notification_claimed_at"] = claim
    state.finalize_state(job_dir, current, status="failed", final_result=result)
    generation = state_path(out.parent)
    before = generation.read_bytes(), generation.stat().st_mtime_ns
    assert adapter.mark_failed(worker.queue_root, entry.queue_id, error="exit_code=1")
    row = adapter.get_entry_by_id(worker.queue_root, entry.queue_id)
    item = settlement.work_item_for_row(worker.queue_root, row)
    with patch.object(
        state, "atomic_write_confined_bytes", wraps=state.atomic_write_confined_bytes
    ) as writes:
        assert settlement.prepare(item).resolved_status == "failed"
    targets = [call.args[1] for call in writes.call_args_list]
    assert targets.count(state_path(job_dir)) == 1
    assert load_state(job_dir)["final_result"]["finished_notification_claimed_at"] == claim
    assert (generation.read_bytes(), generation.stat().st_mtime_ns) == before
