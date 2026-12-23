"""Exercise real isolated interpreters with a small stand-in for the job body."""

from __future__ import annotations

import fcntl
import json
import os
import time
import venv
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from orca_auto.core import child_runtime
from orca_auto.core.admission import list_slots
from orca_auto.core.queue.types import QueueStatus
from orca_auto.core.runtime_bundle import (
    RUNTIME_MANIFEST_NAME,
    content_sha256,
    runtime_build_id,
    runtime_inventory,
)
from orca_auto.orca.queue.adapter import enqueue, worker_log_path
from orca_auto.orca.queue.worker import OrcaQueueWorker
from tests.queue_worker_helpers import ChildStarter, current_orca_queue_metadata, queue_statuses
from tests.runtime_helpers import unseal_runtime

_CHILD = """
import os, sys, time
from pathlib import Path

CHILD_PROTOCOL = "orca-auto-worker-child-v1"
if __name__ == "__main__":
    assert sys.flags.isolated and sys.dont_write_bytecode
    root = Path(sys.argv[sys.argv.index("--queue-root") + 1])
    job = sys.argv[sys.argv.index("--queue-id") + 1]
    (root / (job + ".started")).write_text(sys.executable)
    for _ in range(1500):
        if (root / "finish").exists():
            from .report import VERSION
            (root / (job + ".report")).write_text(
                VERSION + " " + os.environ["ORCA_AUTO_PROCESS_RUNTIME_BUILD"]
            )
            break
        time.sleep(.02)
"""


def _bundle(releases: Path, version: str, *, protocol: str = child_runtime.PROTOCOL) -> Path:
    wheel = releases / "fixture.whl"
    wheel.write_text(version)
    identity = {
        "version": version,
        "wheels": [
            {
                "name": "orca-auto",
                "version": version,
                "filename": wheel.name,
                "sha256": content_sha256(wheel),
            }
        ],
    }
    build = runtime_build_id(identity)
    root = releases / f"{version}-{build[:16]}"
    venv.EnvBuilder(symlinks=False).create(root / ".venv")
    (root / "wheels").mkdir()
    wheel.rename(root / "wheels" / wheel.name)
    package = next((root / ".venv/lib").glob("python*/site-packages")) / "orca_auto"
    commands = package / "orca/commands"
    commands.mkdir(parents=True)
    (package / "__init__.py").write_text(f"__version__ = {version!r}")
    (commands / "worker_child.py").write_text(_CHILD.replace(child_runtime.PROTOCOL, protocol))
    (commands / "report.py").write_text(f"VERSION = {version!r}")
    for path in root.rglob("*"):
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & ~0o222)
    manifest = root / RUNTIME_MANIFEST_NAME
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "state": "ready",
                "runtime_root": str(root),
                "identity": identity,
                "build_id": build,
                "files": runtime_inventory(root),
            }
        )
    )
    manifest.chmod(0o444)
    root.chmod(0o555)
    return root


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    releases = tmp_path / "releases"
    releases.mkdir(mode=0o700)
    root = _bundle(releases, "12.0.2")
    monkeypatch.setattr(child_runtime, "installed_base", lambda: root)
    try:
        yield root
    finally:
        for runtime in releases.iterdir():
            if runtime.is_dir() and not runtime.is_symlink():
                unseal_runtime(runtime)


def _enqueue(root: Path, name: str) -> str:
    job = root / name
    return enqueue(root, str(job), metadata=current_orca_queue_metadata(job)).queue_id


def _started(root: Path, job: str) -> str:
    marker = root / f"{job}.started"
    for _ in range(250):
        if marker.exists() and marker.stat().st_size:
            return marker.read_text()
        time.sleep(0.02)
    pytest.fail(f"child {job} did not start")


def test_worker_rejects_writable_releases_before_first_selection(
    base: Path, make_worker: Callable[..., OrcaQueueWorker]
) -> None:
    base.parent.chmod(0o775)
    with pytest.raises(ValueError, match="group or other write"):
        make_worker()
    assert base.parent.stat().st_mode & 0o777 == 0o775


def test_admission_quietly_retries_after_publication(
    base: Path,
    make_worker: Callable[..., OrcaQueueWorker],
    child_starter: ChildStarter,
    queue_root: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker = make_worker(start=child_starter)
    job = _enqueue(queue_root, "pending")
    with child_runtime._lock(base, write=True):
        assert worker._fill_slots() == "blocked"
        assert "invalid child runtime" not in caplog.text
        assert queue_statuses(queue_root) == {job: QueueStatus.PENDING}
        assert not list_slots(worker.admission_root)
    assert worker._fill_slots() == "processed"
    assert [call.entry.queue_id for call in child_starter.started] == [job]


def test_status_waits_for_publication(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempted = Event()
    flock = fcntl.flock

    def observe(fd: int, operation: int) -> None:
        if operation & fcntl.LOCK_SH:
            assert not operation & fcntl.LOCK_NB
            attempted.set()
        flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with child_runtime._lock(base, write=True):
            status = pool.submit(child_runtime.main, ["status"])
            assert attempted.wait(timeout=5)
            assert not status.done()
        assert status.result(timeout=15) == 0


def test_overlapping_children_keep_their_reporting_build(
    base: Path, worker: OrcaQueueWorker, queue_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch = _bundle(base.parent, "12.0.3")
    monkeypatch.setenv("PYTHONPATH", str(queue_root))
    (queue_root / "orca_auto.py").write_text("raise RuntimeError('shadowed')")
    try:
        first = _enqueue(queue_root, "first")
        assert worker._fill_slots() == "processed"
        assert _started(queue_root, first) == str(base / ".venv/bin/python")
        assert child_runtime.main(["activate", str(patch)]) == 0
        second = _enqueue(queue_root, "second")
        assert worker._fill_slots() == "processed"
        assert _started(queue_root, second) == str(patch / ".venv/bin/python")
        assert len(list_slots(worker.admission_root)) == 2
        assert child_runtime.main(["reset"]) == 0
        assert all(job.process.poll() is None for job in worker._running.values())
    finally:
        (queue_root / "finish").touch()
        for job in worker._running.values():
            job.process.wait(timeout=5)
    for job_id, runtime in [(first, base), (second, patch)]:
        receipt = json.loads((runtime / RUNTIME_MANIFEST_NAME).read_text())
        assert (queue_root / f"{job_id}.report").read_text() == (
            receipt["identity"]["version"] + " " + receipt["build_id"]
        )


@pytest.mark.parametrize(
    "damage", ["selector", "receipt", "module", "symlink", "missing", "deleted"]
)
def test_bad_selection_pauses_before_claim_and_reset_recovers(
    base: Path, worker: OrcaQueueWorker, queue_root: Path, damage: str
) -> None:
    patch = _bundle(base.parent, "12.0.3")
    child_runtime.main(["activate", str(patch)])
    selector = child_runtime._selector(base)
    if damage == "deleted":
        selector.unlink()
    elif damage == "symlink":
        selector.unlink()
        selector.symlink_to("missing")
    elif damage == "missing":
        patch.rename(base.parent / "removed")
    else:
        path = {
            "selector": selector,
            "receipt": patch / RUNTIME_MANIFEST_NAME,
            "module": next(patch.rglob("report.py")),
        }[damage]
        path.chmod(0o644)
        path.write_bytes(path.read_bytes() + b" ")
        path.chmod(0o444)
    with pytest.raises(SystemExit, match="1"):
        child_runtime.main(["status"])
    job = _enqueue(queue_root, "pending")
    assert worker._fill_slots() == "blocked"
    assert queue_statuses(queue_root) == {job: QueueStatus.PENDING}
    assert not list_slots(worker.admission_root)
    child_runtime.main(["reset"])
    with child_runtime.for_launch(base, queue_root) as selected:
        assert selected.root == base


@pytest.mark.parametrize("version,protocol", [("12.1.0", child_runtime.PROTOCOL), ("12.0.4", "v2")])
def test_incompatible_activation_preserves_selection(
    base: Path, version: str, protocol: str
) -> None:
    child_runtime.main(["reset"])
    previous = child_runtime._selector(base).read_bytes()
    target = _bundle(base.parent, version, protocol=protocol)
    with pytest.raises(SystemExit, match="1"):
        child_runtime.main(["activate", str(target)])
    assert child_runtime._selector(base).read_bytes() == previous


def test_interrupted_first_activation_keeps_base_launchable(
    base: Path, queue_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch = _bundle(base.parent, "12.0.3")
    selector = child_runtime._selector(base)

    def interrupt(directory: Path) -> None:
        assert (directory / selector.name).is_file()
        assert not selector.parent.exists()
        raise OSError("interrupted before directory rename")

    with monkeypatch.context() as scoped:
        scoped.setattr(child_runtime, "fsync_directory", interrupt)
        with pytest.raises(SystemExit, match="1"):
            child_runtime.main(["activate", str(patch)])
    assert not selector.parent.exists()
    with child_runtime.for_launch(base, queue_root) as selected:
        assert selected.root == base
    assert child_runtime.main(["activate", str(patch)]) == 0


def test_selector_size_limit_preserves_last_readable_selection(base: Path) -> None:
    runtime = child_runtime._verify(base)
    # Pad the receipt to exercise escaped JSON without filesystem path limits.
    remaining = 16384 - len(child_runtime._encode(runtime, runtime))
    padding = "한" * (remaining // 6) + "x" * (remaining % 6)
    exact = replace(runtime, receipt=runtime.receipt + padding)
    oversized = replace(exact, receipt=exact.receipt + "x")
    selector = child_runtime._selector(base)
    with pytest.raises(ValueError, match="size limit"):
        child_runtime._publish(oversized, oversized)
    assert not selector.parent.exists()
    child_runtime._publish(exact, exact)
    assert selector.stat().st_size == 16384
    assert child_runtime._read(exact) == exact
    with pytest.raises(ValueError, match="size limit"):
        child_runtime._publish(exact, oversized)
    assert child_runtime._read(exact) == exact


def test_prepared_log_failure_does_not_starve_next_job(
    base: Path, worker: OrcaQueueWorker, queue_root: Path
) -> None:
    first = _enqueue(queue_root, "first")
    second = _enqueue(queue_root, "second")
    worker_log_path(queue_root, first).mkdir(parents=True)
    try:
        worker._fill_slots()
        assert queue_statuses(queue_root) == {
            first: QueueStatus.FAILED,
            second: QueueStatus.PENDING,
        }
        assert not list_slots(worker.admission_root)
        assert worker._fill_slots() == "processed"
        assert _started(queue_root, second) == str(base / ".venv/bin/python")
    finally:
        (queue_root / "finish").touch()
        for job in worker._running.values():
            job.process.wait(timeout=5)


def test_launch_serializes_publication_and_returns_an_unstarted_row(
    base: Path, worker: OrcaQueueWorker, queue_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _enqueue(queue_root, "retry")
    attempted: list[object] = []

    def missing_interpreter(**kwargs: object) -> list[str]:
        fd = os.open(base.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        attempted.append(kwargs["queue_id"])
        return [str(base / "missing-python")]

    monkeypatch.setattr(
        "orca_auto.orca.queue.worker.build_worker_child_command", missing_interpreter
    )
    worker._fill_slots()
    assert attempted == [job]
    assert queue_statuses(queue_root) == {job: QueueStatus.PENDING}
    assert not list_slots(worker.admission_root)
    fd = os.open(base.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
