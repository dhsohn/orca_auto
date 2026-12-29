from __future__ import annotations

import fcntl
import json
import multiprocessing
import subprocess
from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from orca_auto import cli_systemd_restart, cli_systemd_restart_guard
from orca_auto.core.admission import store
from orca_auto.core.utils import process as process_utils
from tests.runtime_helpers import (
    WORKER,
    RestartEvidence,
    admission_site,
    assert_admission_locked,
    proc_stat_bytes,
    reserve_admission_slot,
)


def _assert_unlocked(root: Path) -> None:
    with (root / "admission.lock").open("r+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def test_idle_guard_holds_existing_lock_without_rewriting_slots(tmp_path: Path) -> None:
    site = admission_site(tmp_path)
    evidence = RestartEvidence({WORKER: site})
    before = (site.admission / "admission_slots.json").read_bytes()
    with evidence.guard():
        assert_admission_locked(site.admission)
    _assert_unlocked(site.admission)
    assert (site.admission / "admission_slots.json").read_bytes() == before


def test_existing_lock_with_absent_slots_file_is_idle_without_initializing_it(
    tmp_path: Path,
) -> None:
    site = admission_site(tmp_path, slots=False)
    with RestartEvidence({WORKER: site}).guard():
        assert_admission_locked(site.admission)
    _assert_unlocked(site.admission)
    assert not (site.admission / "admission_slots.json").exists()


@pytest.mark.parametrize("engine", ["orca", "other"])
def test_active_cross_engine_reservation_blocks_restart(tmp_path: Path, engine: str) -> None:
    site = admission_site(tmp_path)
    reserve_admission_slot(site, source=f"orca_auto.{engine}.queue_worker")
    before = (site.admission / "admission_slots.json").read_bytes()
    with (
        pytest.raises(ValueError, match="1 active or reserved"),
        RestartEvidence({WORKER: site}).guard(),
    ):
        pytest.fail("an admitted calculation must block restart")
    assert (site.admission / "admission_slots.json").read_bytes() == before
    _assert_unlocked(site.admission)


@pytest.mark.parametrize("engine_state", ["pending", "active", "idle"])
def test_dead_owner_keeps_unresolved_engine_evidence(tmp_path: Path, engine_state: str) -> None:
    site = admission_site(tmp_path)
    reserve_admission_slot(site)
    slots_path = site.admission / "admission_slots.json"
    records = json.loads(slots_path.read_text())
    records[0]["owner_pid"] = 999999999
    records[0]["engine_process_state"] = engine_state
    if engine_state == "active":
        records[0].update(
            engine_pid=999999998,
            engine_pgid=999999998,
            engine_process_start_ticks=123,
            engine_process_boot_id=records[0]["owner_boot_id"],
        )
    slots_path.write_text(json.dumps(records))
    before = slots_path.read_bytes()
    if engine_state == "idle":
        with RestartEvidence({WORKER: site}).guard():
            assert_admission_locked(site.admission)
    else:
        with (
            pytest.raises(ValueError, match="1 active or reserved"),
            RestartEvidence({WORKER: site}).guard(),
        ):
            pytest.fail("a dead owner cannot clear unresolved engine ownership")
    assert slots_path.read_bytes() == before


@pytest.mark.parametrize("unknown", ["boot", "process_ticks"])
def test_unknown_slot_liveness_blocks_without_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unknown: str
) -> None:
    site = admission_site(tmp_path)
    reserve_admission_slot(site)
    if unknown == "boot":
        monkeypatch.setattr(process_utils, "linux_boot_id", lambda **_kwargs: None)
    else:
        monkeypatch.setattr(process_utils, "process_start_ticks", lambda _pid, **_kwargs: None)
    with (
        pytest.raises(ValueError, match="1 active or reserved"),
        RestartEvidence({WORKER: site}).guard(),
    ):
        pytest.fail("unreadable process identity must not look idle")


@pytest.mark.parametrize("payload", ["{broken", "{}", "[{}]"])
def test_corrupt_admission_never_falls_back_to_zero(tmp_path: Path, payload: str) -> None:
    site = admission_site(tmp_path)
    slots = site.admission / "admission_slots.json"
    slots.write_text(payload)
    with (
        pytest.raises(ValueError, match="Cannot read service admission state"),
        RestartEvidence({WORKER: site}).guard(),
    ):
        pytest.fail("corrupt admission cannot authorize restart")
    assert slots.read_text() == payload


def test_missing_lock_is_not_created_by_restart(tmp_path: Path) -> None:
    site = admission_site(tmp_path, lock=False)
    with (
        pytest.raises(ValueError, match="Cannot lock existing service admission"),
        RestartEvidence({WORKER: site}).guard(),
    ):
        pytest.fail("restart must not initialize service-owned admission state")
    assert not (site.admission / "admission.lock").exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory"])
def test_nonregular_or_shared_lock_is_rejected(tmp_path: Path, kind: str) -> None:
    site = admission_site(tmp_path, lock=False)
    lock = site.admission / "admission.lock"
    if kind == "directory":
        lock.mkdir()
    else:
        target = site.admission / "other.lock"
        target.touch(mode=0o600)
        if kind == "symlink":
            lock.symlink_to(target)
        else:
            lock.hardlink_to(target)
    with (
        pytest.raises(ValueError, match="Cannot lock existing service admission"),
        RestartEvidence({WORKER: site}).guard(),
    ):
        pytest.fail("restart requires a stable existing single-link regular lock")


@pytest.mark.parametrize("reserved", [False, True])
def test_stopped_worker_still_requires_idle_admission(tmp_path: Path, reserved: bool) -> None:
    site = admission_site(tmp_path)
    evidence = RestartEvidence({WORKER: site})
    evidence.units[WORKER]["MainPID"] = "0"
    evidence.environ.clear()
    if reserved:
        reserve_admission_slot(site)
        with pytest.raises(ValueError, match="1 active or reserved"), evidence.guard():
            pytest.fail("a stopped worker does not clear admitted calculations")
    else:
        with evidence.guard():
            assert_admission_locked(site.admission)
    _assert_unlocked(site.admission)


@pytest.mark.parametrize("failure", ["returncode", "stderr", "exception"])
@pytest.mark.parametrize(
    ("property_name", "error"),
    [
        ("Environment", "Cannot inspect Environment"),
        ("ExecMainStartTimestamp", "Cannot verify unchanged running configuration"),
    ],
)
def test_unreadable_systemd_evidence_refuses_restart(
    tmp_path: Path, failure: str, property_name: str, error: str
) -> None:
    evidence = RestartEvidence({WORKER: admission_site(tmp_path)})

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = evidence.run(argv, **kwargs)
        if f"--property={property_name}" in argv:
            if failure == "exception":
                raise OSError("injected bus error")
            if failure == "returncode":
                result.returncode = 1
            else:
                result.stderr = "injected bus warning"
        return result

    with (
        pytest.raises(ValueError, match=error),
        cli_systemd_restart_guard.guard_service_restart(
            WORKER, run=run, read_process_file=evidence.read_process_file
        ),
    ):
        pytest.fail("a successful-looking property value cannot hide a failed query")


def test_caller_config_cannot_hide_service_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = admission_site(tmp_path, "actual-service")
    caller = admission_site(tmp_path, "caller-empty")
    reserve_admission_slot(service)
    monkeypatch.setenv("ORCA_AUTO_CONFIG", str(caller.config))
    monkeypatch.chdir(caller.config.parent)
    with (
        pytest.raises(ValueError, match="1 active or reserved"),
        RestartEvidence({WORKER: service}).guard(),
    ):
        pytest.fail("the running service configuration must be authoritative")


def test_config_written_after_worker_start_is_not_trusted(tmp_path: Path) -> None:
    site = admission_site(tmp_path)
    evidence = RestartEvidence({WORKER: site})
    evidence.units[WORKER]["ExecMainStartTimestamp"] = "Mon 2000-01-03 00:00:00 UTC"
    with (
        pytest.raises(ValueError, match="Cannot verify unchanged running configuration"),
        evidence.guard(),
    ):
        pytest.fail("a worker may still be using the previous admission root")


def test_process_environment_must_match_unit_config(tmp_path: Path) -> None:
    site = admission_site(tmp_path)
    alternate = admission_site(tmp_path, "other")
    evidence = RestartEvidence({WORKER: site})
    evidence.environ[4242] = f"ORCA_AUTO_CONFIG={alternate.config}\0".encode()
    with (
        pytest.raises(ValueError, match="Cannot verify unchanged running configuration"),
        evidence.guard(),
    ):
        pytest.fail("unit and process roots disagree")


@pytest.mark.parametrize("target", ["MainPID", "stat"])
def test_process_identity_changes_during_check_refuse_restart(tmp_path: Path, target: str) -> None:
    evidence = RestartEvidence({WORKER: admission_site(tmp_path)})
    evidence.environ[4243] = evidence.environ[4242]
    reads = 0

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal reads
        result = evidence.run(argv, **kwargs)
        if target == "MainPID" and "--property=MainPID" in argv:
            reads += 1
            if reads > 1:
                result.stdout = "4243\n"
        return result

    def read_process_file(path: str) -> bytes:
        nonlocal reads
        result = evidence.read_process_file(path)
        if target == "stat" and path.endswith("/stat"):
            reads += 1
            return proc_stat_bytes(12345 + reads)
        return result

    with (
        pytest.raises(ValueError, match="Cannot verify unchanged running configuration"),
        cli_systemd_restart_guard.guard_service_restart(
            WORKER, run=run, read_process_file=read_process_file
        ),
    ):
        pytest.fail("changing process identity is not trustworthy idle evidence")


@pytest.mark.parametrize(
    ("property_name", "value", "diagnostic"),
    [
        (
            "EnvironmentFiles",
            "/tmp/another-environment-file (ignore_errors=no)",
            "overridden service configuration",
        ),
        ("UnsetEnvironment", "ORCA_AUTO_CONFIG", "overridden service configuration"),
        ("Environment", "ORCA_AUTO_CONFIG=relative.yaml", "existing absolute regular file"),
        (
            "ExecStart",
            "{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 custom_worker.py ; }",
            "Unsupported worker command",
        ),
        (
            # A unit installed before the ``--app`` selector was retired must be
            # reinstalled (``orca_auto systemd install``) before a guarded restart.
            "ExecStart",
            "{ path=/fixture/.venv/bin/python ; argv[]=/fixture/.venv/bin/python -m orca_auto.cli "
            "queue worker --app orca ; ignore_errors=no ; }",
            "Unsupported worker command",
        ),
    ],
)
def test_unresolved_unit_configuration_is_rejected(
    tmp_path: Path, property_name: str, value: str, diagnostic: str
) -> None:
    evidence = RestartEvidence({WORKER: admission_site(tmp_path)})
    evidence.units[WORKER][property_name] = value
    with pytest.raises(ValueError, match=diagnostic), evidence.guard():
        pytest.fail("an unsupported launch cannot use a guessed admission root")


def test_unreadable_process_environment_is_not_silently_ignored(tmp_path: Path) -> None:
    evidence = RestartEvidence({WORKER: admission_site(tmp_path)})

    def read_process_file(path: str) -> bytes:
        if path.endswith("/environ"):
            raise PermissionError("injected process inspection denial")
        return evidence.read_process_file(path)

    with (
        pytest.raises(ValueError, match="Cannot verify unchanged running configuration"),
        cli_systemd_restart_guard.guard_service_restart(
            WORKER, run=evidence.run, read_process_file=read_process_file
        ),
    ):
        pytest.fail("unreadable process evidence cannot authorize restart")


def test_config_is_rechecked_after_lock_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = admission_site(tmp_path)
    original_lock = cli_systemd_restart_guard.admission_lock

    @contextmanager
    def change_config(root: str | Path) -> Iterator[None]:
        with original_lock(root):
            site.config.write_text(site.config.read_text() + "\n")
            yield

    monkeypatch.setattr(cli_systemd_restart_guard, "admission_lock", change_config)
    with (
        pytest.raises(ValueError, match="Service configuration or process changed"),
        RestartEvidence({WORKER: site}).guard(),
    ):
        pytest.fail("a configuration race must be caught before restart")
    _assert_unlocked(site.admission)


def test_guard_releases_lock_when_guarded_operation_raises(tmp_path: Path) -> None:
    site = admission_site(tmp_path)
    with (
        pytest.raises(RuntimeError, match="operation failed"),
        RestartEvidence({WORKER: site}).guard(),
    ):
        raise RuntimeError("operation failed")
    _assert_unlocked(site.admission)


def _reserve_in_process(root: str, connection: Any) -> None:
    try:
        connection.send("attempting-reservation")
        token = store.reserve_slot(Path(root), 4, source="test.concurrent-restart")
        connection.send(("reserved", token))
    except (OSError, RuntimeError, ValueError) as exc:
        connection.send(("error", type(exc).__name__))
    finally:
        connection.close()


@pytest.mark.parametrize("failure_index", [None, 0, 1, 2])
def test_reservation_waits_through_entire_restart_and_resumes_after_exit(
    tmp_path: Path, failure_index: int | None
) -> None:
    site = admission_site(tmp_path)
    evidence = RestartEvidence({WORKER: site})
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_reserve_in_process, args=(str(site.admission), child))
    mutations: list[str] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "show":
            return evidence.run(argv, **kwargs)
        if argv[1] == "is-active":
            return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
        assert argv[1] in {"restart", "reset-failed"}
        assert_admission_locked(site.admission)
        if not mutations:
            process.start()
            child.close()
            assert parent.poll(5), "reservation process did not start"
            assert parent.recv() == "attempting-reservation"
        assert not parent.poll(0.1), "a calculation was admitted between restart commands"
        mutations.append(argv[1])
        return subprocess.CompletedProcess(argv, 5 if len(mutations) - 1 == failure_index else 0)

    def guard(worker_unit: str, *, run: Any) -> Any:
        return cli_systemd_restart_guard.guard_service_restart(
            worker_unit, run=run, read_process_file=evidence.read_process_file
        )

    try:
        result = cli_systemd_restart.cmd_service_restart(
            Namespace(target_user="alice"),
            deps=cli_systemd_restart.ServiceRestartDeps(
                run=run,
                is_root=lambda: True,
                which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
                restart_unit_for_user=lambda target_user, run: (
                    f"orca_auto-runtime@{target_user}.target"
                ),
                restart_guard=guard,
            ),
        )
        # A failed systemctl step exits 1; its raw code is reported, not returned.
        assert result == (0 if failure_index is None else 1)
        assert len(mutations) == (3 if failure_index is None else failure_index + 1)
        assert parent.poll(5), "reservation stayed blocked after restart returned"
        outcome, token = parent.recv()
        assert outcome == "reserved" and token
        process.join(5)
        assert process.exitcode == 0
        _assert_unlocked(site.admission)
    finally:
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
            process.join(5)
        parent.close()
        child.close()


@pytest.mark.parametrize("changed_field", ["mtime", "ctime"])
@pytest.mark.parametrize(
    ("offset_ns", "allowed"),
    [
        (-34_888_968, True),  # Observed config ctime 07:03:44.525884032 UTC.
        (-1, True),
        (0, True),
        (1, False),
        (34_888_968, False),
        (-1_000_000_000, True),
        (1_000_000_000, False),
    ],
    ids=["observed", "before_1ns", "equal", "after_1ns", "reversed", "older", "newer"],
)
def test_guard_compares_config_times_to_exact_subsecond_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_field: str,
    offset_ns: int,
    allowed: bool,
) -> None:
    site = admission_site(tmp_path)
    evidence = RestartEvidence({WORKER: site})
    # Literal UTC epoch of the observed systemd record, independently pinned.
    started_ns = 1_791_615_824_560_773_000
    original_identity = cli_systemd_restart_guard._config_identity

    def identity(config: Path) -> tuple[int, int, int, int, int]:
        dev, ino, size, _mtime, _ctime = original_identity(config)
        modified = started_ns + offset_ns
        older = started_ns - 2_000_000_000
        return (
            dev,
            ino,
            size,
            modified if changed_field == "mtime" else older,
            (modified if changed_field == "ctime" else older),
        )

    monkeypatch.setattr(cli_systemd_restart_guard, "_config_identity", identity)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = evidence.run(argv, **kwargs)
        if "--property=ExecMainStartTimestamp" in argv:
            # Model systemctl's actual loss of precision under --timestamp=utc.
            fraction = ".560773" if "--timestamp=us+utc" in argv else ""
            result.stdout = f"Sat 2026-10-10 07:03:44{fraction} UTC\n"
        return result

    slots = site.admission / "admission_slots.json"
    before = slots.read_bytes()
    guard = cli_systemd_restart_guard.guard_service_restart(
        WORKER, run=run, read_process_file=evidence.read_process_file
    )
    if allowed:
        with guard:
            assert_admission_locked(site.admission)
    else:
        with (
            pytest.raises(ValueError, match="Cannot verify unchanged running configuration"),
            guard,
        ):
            pytest.fail("a config change after the exact start must still block restart")
    _assert_unlocked(site.admission)
    assert slots.read_bytes() == before


def test_config_identity_preserves_stat_order_and_rejects_symlinks(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("{}", encoding="utf-8")
    info = config.lstat()
    assert cli_systemd_restart_guard._config_identity(config) == (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )

    alias = tmp_path / "alias.yaml"
    alias.symlink_to(config)
    with pytest.raises(ValueError, match="Service configuration identity changed"):
        cli_systemd_restart_guard._config_identity(alias)
