"""Select a prepared worker child from the base interpreter's releases directory."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from orca_auto.core.runtime_bundle import (
    PROCESS_RUNTIME_BUILD_ENV,
    RUNTIME_MANIFEST_NAME,
    content_sha256,
    runtime_root_for_import_source,
    validate_releases_root,
    verify_runtime_bundle,
)
from orca_auto.core.utils.persistence import fsync_directory, open_pinned_readonly

PROTOCOL = "orca-auto-worker-child-v1"
_MAX_SELECTOR_BYTES = 16384
_PROBE = """
import json, sys, orca_auto
from orca_auto.orca.commands import worker_child
print(json.dumps([sys.prefix, orca_auto.__version__, worker_child.CHILD_PROTOCOL,
                  orca_auto.__file__, worker_child.__file__]))
"""


@dataclass(frozen=True)
class ChildRuntime:
    root: Path
    build: str
    version: str
    receipt: str
    source: Path

    @property
    def python(self) -> Path:
        return self.root / ".venv/bin/python"

    def environment(self) -> dict[str, str]:
        return {
            **os.environ,
            PROCESS_RUNTIME_BUILD_ENV: self.build,
            "ORCA_AUTO_PROCESS_IMPORT_SOURCE": str(self.source),
        }


class PublicationBusy(BlockingIOError):
    """An exclusive publisher holds the releases lock during admission."""


def installed_base() -> Path | None:
    root = runtime_root_for_import_source(Path(__file__))
    if root is None and os.environ.get(PROCESS_RUNTIME_BUILD_ENV):
        raise ValueError("managed worker has no prepared base")
    return root


def _verify(root: Path, *, expected_receipt: str | None = None) -> ChildRuntime:
    manifest = root / RUNTIME_MANIFEST_NAME
    python = root / ".venv/bin/python"
    if (
        not root.is_absolute()
        or root.resolve(strict=True) != root
        or manifest.is_symlink()
        or not manifest.is_file()
        or python.resolve(strict=True) != python
        or not python.is_file()
        or not os.access(python, os.X_OK)
    ):
        raise ValueError(f"expected a concrete prepared runtime and executable: {root}")
    receipt = content_sha256(manifest)
    if expected_receipt is not None and receipt != expected_receipt:
        raise ValueError("selected runtime receipt changed")
    bundle = verify_runtime_bundle(root)
    version = bundle["identity"]["version"]
    build = bundle["build_id"]
    if (
        not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        or root.name != f"{version}-{build[:16]}"
    ):
        raise ValueError(f"invalid prepared patch directory: {root}")
    wheels = bundle["identity"].get("wheels")
    if not isinstance(wheels, list):
        raise ValueError("missing prepared wheel inventory")
    core = [w for w in wheels if isinstance(w, dict) and w.get("name") == "orca-auto"]
    if len(core) != 1 or core[0].get("version") != version:
        raise ValueError("expected one matching orca-auto wheel")
    filename = core[0].get("filename")
    if (
        not isinstance(filename, str)
        or Path(filename).name != filename
        or not filename.endswith(".whl")
        or content_sha256(root / "wheels" / filename) != core[0].get("sha256")
    ):
        raise ValueError("prepared core wheel digest mismatch")
    probe = subprocess.run(
        [str(python), "-I", "-B", "-c", _PROBE],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    evidence = json.loads(probe.stdout)
    prefix = root / ".venv"
    if (
        not isinstance(evidence, list)
        or len(evidence) != 5
        or not all(isinstance(item, str) for item in evidence)
        or evidence[:3] != [str(prefix), version, PROTOCOL]
    ):
        raise ValueError(f"incompatible child protocol or version: {root}")
    package = Path(evidence[3]).resolve(strict=True).parent
    child = Path(evidence[4]).resolve(strict=True)
    if not package.is_relative_to(prefix) or child != package / "orca/commands/worker_child.py":
        raise ValueError("worker child imported outside the selected package")
    return ChildRuntime(root, build, version, receipt, child)


def _selector(base: Path) -> Path:
    return base.parent / f".{base.name}.worker-child" / "selection.json"


def _initialized(base: Path) -> bool:
    directory = _selector(base).parent
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != base.stat().st_uid or info.st_mode & 0o022:
        raise ValueError(f"unsafe child selector directory: {directory}")
    return True


def _record(base: ChildRuntime, target: ChildRuntime) -> dict[str, str]:
    return {
        "protocol": PROTOCOL,
        "base_root": str(base.root),
        "base_build": base.build,
        "runtime_root": str(target.root),
        "build_id": target.build,
        "version": target.version,
        "receipt_sha256": target.receipt,
    }


def _target(base: ChildRuntime, root: Path, receipt: str | None = None) -> ChildRuntime:
    if root.parent != base.root.parent or root.stat().st_uid != base.root.stat().st_uid:
        raise ValueError("expected a sibling owned by the base operator")
    if root.name.split(".")[:2] != base.version.split(".")[:2]:
        raise ValueError("child must match the base major.minor")
    if root == base.root:
        return base
    return _verify(root, expected_receipt=receipt)


def _read(base: ChildRuntime) -> ChildRuntime:
    path = _selector(base.root)
    if not _initialized(base.root):
        return base
    with os.fdopen(open_pinned_readonly(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != base.root.stat().st_uid
            or info.st_mode & 0o222
            or info.st_nlink != 1
            or info.st_size > _MAX_SELECTOR_BYTES
        ):
            raise ValueError(f"unsafe child selector: {path}")
        raw = stream.read()
    record = json.loads(raw)
    if (
        not isinstance(record, dict)
        or record.get("base_root") != str(base.root)
        or record.get("base_build") != base.build
        or record.get("protocol") != PROTOCOL
        or not isinstance(record.get("runtime_root"), str)
        or not isinstance(record.get("receipt_sha256"), str)
    ):
        raise ValueError("invalid child selector or base mismatch")
    target = _target(base, Path(record["runtime_root"]), record["receipt_sha256"])
    if raw != _encode(base, target):
        raise ValueError("child selector does not match verified runtime")
    return target


def _encode(base: ChildRuntime, target: ChildRuntime) -> bytes:
    return (json.dumps(_record(base, target), sort_keys=True) + "\n").encode()


@contextmanager
def _lock(root: Path, *, write: bool, wait: bool = True) -> Iterator[int]:
    fd = os.open(root.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        validate_releases_root(root.parent, root.stat().st_uid, fd=fd)
        operation = fcntl.LOCK_EX if write else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, operation if wait else operation | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PublicationBusy from exc
        yield fd
    finally:
        os.close(fd)


@contextmanager
def for_launch(root: Path, runs_root: Path) -> Iterator[ChildRuntime]:
    """Keep activation serialized with the claim and spawn, never with job execution."""
    runs = runs_root.resolve()
    if root.parent.is_relative_to(runs) or runs.is_relative_to(root.parent):
        raise ValueError("keep releases and runs_root in disjoint trees")
    with _lock(root, write=False, wait=False):
        base = _verify(root)
        if os.environ.get(PROCESS_RUNTIME_BUILD_ENV, base.build) != base.build:
            raise ValueError("base build differs from running worker")
        yield _read(base)


def _write_selector(path: Path, raw: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
            os.replace(temp, path)
            fsync_directory(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def _publish(base: ChildRuntime, target: ChildRuntime) -> None:
    path = _selector(base.root)
    with _lock(base.root, write=True) as directory:
        if os.geteuid() != base.root.stat().st_uid:
            raise ValueError("run as the releases owner")
        raw = _encode(base, target)
        if len(raw) > _MAX_SELECTOR_BYTES:
            raise ValueError("child selector exceeds size limit")
        if _initialized(base.root):
            _write_selector(path, raw)
            return
        with tempfile.TemporaryDirectory(dir=base.root.parent) as staging:
            staged = Path(staging)
            staged.chmod(0o755)
            _write_selector(staged / path.name, raw)
            os.replace(staged, path.parent)
            os.fsync(directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("activate").add_argument("runtime", type=Path)
    commands.add_parser("status")
    commands.add_parser("reset")
    args = parser.parse_args(argv)
    try:
        root = installed_base()
        if root is None:
            raise ValueError("use the prepared base interpreter")
        with _lock(root, write=False):
            base = _verify(root)
            if args.action == "status":
                target = _read(base)
        if args.action != "status":
            target = base if args.action == "reset" else _target(base, args.runtime)
            _publish(base, target)
        print(json.dumps(_record(base, target), sort_keys=True))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
