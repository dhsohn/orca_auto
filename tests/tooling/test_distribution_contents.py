from __future__ import annotations

import base64
import csv
import hashlib
import io
import os
import stat
import subprocess
import sys
import tarfile
import venv
from importlib import metadata
from pathlib import Path
from types import ModuleType
from typing import Any
from zipfile import ZipFile

import pytest

from scripts.check_distributions import (
    _assert_distribution,
    _assert_runtime_writes_no_bytecode,
    _installed_machine_validation,
    _probe,
    _unpack_sdist,
)
from scripts.check_wheel_contents import check_wheel_contents
from scripts.prepare_runtime import _prepare_releases_root
from tests.runtime_helpers import unseal_runtime


@pytest.mark.parametrize(("mask", "mode"), [(0o002, 0o755), (0o077, 0o700)])
def test_prepare_releases_root_respects_umask(tmp_path: Path, mask: int, mode: int) -> None:
    previous = os.umask(mask)
    try:
        releases = _prepare_releases_root(tmp_path / "releases")
    finally:
        os.umask(previous)
    assert stat.S_IMODE(releases.stat().st_mode) == mode


def test_prepare_rejects_writable_releases_without_changing_it(tmp_path: Path) -> None:
    releases = tmp_path / "releases"
    releases.mkdir()
    releases.chmod(0o775)
    with pytest.raises(ValueError, match="group or other write"):
        _prepare_releases_root(releases)
    assert stat.S_IMODE(releases.stat().st_mode) == 0o775


def _wheel(
    path: Path,
    payload: dict[str, bytes],
    *,
    name: str = "orca_auto",
    version: str = "5.0.0.dev0",
) -> Path:
    metadata = f"{name}-{version}.dist-info"
    files = {
        **payload,
        f"{metadata}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        ).encode(),
        f"{metadata}/WHEEL": b"Wheel-Version: 1.0\nTag: py3-none-any\n",
    }
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    for filename, contents in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(contents).digest()).rstrip(b"=")
        writer.writerow([filename, "sha256=" + digest.decode(), str(len(contents))])
    writer.writerow([f"{metadata}/RECORD", "", ""])
    files[f"{metadata}/RECORD"] = output.getvalue().encode()
    with ZipFile(path, "w") as archive:
        for filename, contents in files.items():
            archive.writestr(filename, contents)
    return path


def _source(root: Path, payload: dict[str, bytes], prefix: str) -> Path:
    root.mkdir()
    for name, contents in payload.items():
        relative = name.removeprefix(prefix + "/")
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)
    return root


def test_distribution_owns_only_its_source_payload(tmp_path: Path) -> None:
    payload = {"orca_auto/__init__.py": b"", "orca_auto/py.typed": b""}
    source = _source(tmp_path / "source", payload, "orca_auto")
    assert check_wheel_contents(_wheel(tmp_path / "package.whl", payload), source) == []


@pytest.mark.parametrize("version,accepted", [("2.3.4", True), ("2.2.0", False)])
def test_distribution_gate_rejects_stale_version(
    tmp_path: Path, version: str, accepted: bool
) -> None:
    payload = {"orca_auto/__init__.py": b"", "orca_auto/py.typed": b""}
    source = _source(tmp_path / "source", payload, "orca_auto")
    wheel = _wheel(tmp_path / "package.whl", payload, version=version)
    if accepted:
        _assert_distribution(wheel, source, expected_version="2.3.4")
    else:
        with pytest.raises(AssertionError):
            _assert_distribution(wheel, source, expected_version="2.3.4")


@pytest.mark.parametrize(
    "core_version,cli_output,accepted",
    [
        ("2.3.4", "orca_auto 2.3.4\n", True),
        ("2.2.0", "orca_auto 2.3.4\n", False),
        ("2.3.4", "orca_auto 2.2.0\n", False),
        ("2.3.4", "unexpected text\norca_auto 2.3.4\n", False),
        ("2.3.4", "orca_auto 2.3.4\n\n", False),
    ],
    ids=[
        "current",
        "stale-metadata",
        "stale-cli",
        "extra-cli-text",
        "extra-cli-newline",
    ],
)
def test_installed_probe_checks_metadata_and_cli_release_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_version: str,
    cli_output: str,
    accepted: bool,
) -> None:
    core_source = tmp_path / "orca_auto"
    core_module = ModuleType("orca_auto")
    core_module.__file__ = str(core_source / "__init__.py")
    core_module.__path__ = [str(core_source)]

    def installed_version(name: str) -> str:
        if name == "orca_auto":
            return core_version
        raise metadata.PackageNotFoundError(name)

    def probe_subprocess(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "-c" in argv:
            index = argv.index("-c")
            # Execute the actual isolated probe code against synthetic installed
            # modules/metadata; no environment is installed or subprocess started.
            with monkeypatch.context() as isolated:
                isolated.setattr(sys, "argv", ["-c", *argv[index + 2 :]])
                isolated.setitem(sys.modules, "orca_auto", core_module)
                isolated.setattr(metadata, "version", installed_version)
                try:
                    exec(argv[index + 1], {})
                except AssertionError as exc:
                    return subprocess.CompletedProcess(argv, 1, "", str(exc))
        return subprocess.CompletedProcess(argv, 0, cli_output if "--version" in argv else "", "")

    monkeypatch.setattr("scripts.check_distributions.subprocess.run", probe_subprocess)
    if accepted:
        _probe(
            tmp_path / "bin" / "python",
            cwd=tmp_path,
            core_source=core_source,
            expected_version="2.3.4",
        )
    else:
        with pytest.raises((AssertionError, RuntimeError)):
            _probe(
                tmp_path / "bin" / "python",
                cwd=tmp_path,
                core_source=core_source,
                expected_version="2.3.4",
            )


def test_installed_machine_validation_runs_in_a_fresh_work_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], Path]] = []

    def record(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        # subprocess.run raises FileNotFoundError for a missing cwd.
        assert cwd.is_dir(), f"subprocess cwd does not exist: {cwd}"
        calls.append((argv, cwd))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("scripts.check_distributions.subprocess.run", record)
    python = tmp_path / "env" / "bin" / "python"
    wheelhouse = tmp_path / "wheelhouse"
    wheel = wheelhouse / "orca_auto-9.0.0-py3-none-any.whl"
    machine = tmp_path / "job" / "generation" / "machine.json"
    package = tmp_path / "site-packages" / "orca_auto"
    work = tmp_path / "wheel-validation"

    _installed_machine_validation(python, wheelhouse, wheel, machine, package=package, work=work)

    assert work.is_dir()
    assert [cwd for _, cwd in calls] == [work, work, work]
    install, check, probe = (argv for argv, _ in calls)
    assert install[:4] == [str(python), "-m", "pip", "install"]
    assert "--no-index" in install
    assert install[install.index("--find-links") + 1] == str(wheelhouse)
    assert install[-1] == f"{wheel}[validation]"
    assert check == [str(python), "-m", "pip", "check"]
    assert probe[:3] == [str(python), "-I", "-c"]
    assert "validate_machine_path(machine)" in probe[3]
    assert "artifact byte count mismatch" in probe[3]
    assert probe[4:] == [str(machine), str(work), str(package)]


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ("missing", "missing source payload"),
        ("stale", "unowned source payload"),
        ("changed", "differs from source bytes"),
        ("unexpected-install-path", "unsupported installation payload"),
        ("unsafe-path", "unsafe paths"),
    ],
)
def test_checker_rejects_wrong_payload_even_with_valid_record(
    tmp_path: Path, mutation: str, expected_error: str
) -> None:
    payload = {"orca_auto/__init__.py": b"", "orca_auto/py.typed": b""}
    source = _source(tmp_path / "source", payload, "orca_auto")
    if mutation == "missing":
        del payload["orca_auto/__init__.py"]
    elif mutation == "stale":
        payload["orca_auto/stale.py"] = b""
    elif mutation == "changed":
        payload["orca_auto/__init__.py"] = b"changed = True\n"
    elif mutation == "unsafe-path":
        payload["../escape.py"] = b""
    else:
        payload["orca_auto-fake/escape.py"] = b""
    errors = check_wheel_contents(_wheel(tmp_path / "bad.whl", payload), source)
    assert any(expected_error in error for error in errors), errors


@pytest.mark.parametrize("corruption", ["hash", "missing-row", "duplicate-row", "duplicate-file"])
def test_record_corruption_is_rejected(tmp_path: Path, corruption: str) -> None:
    payload = {"orca_auto/__init__.py": b"", "orca_auto/py.typed": b""}
    source = _source(tmp_path / "source", payload, "orca_auto")
    good = _wheel(tmp_path / "good.whl", payload)
    record = "orca_auto-5.0.0.dev0.dist-info/RECORD"
    with ZipFile(good) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    lines = files[record].decode().splitlines(keepends=True)
    if corruption == "hash":
        lines[0] = lines[0].replace("sha256=", "sha256=wrong")
    elif corruption == "missing-row":
        lines.pop(0)
    elif corruption == "duplicate-row":
        lines.insert(0, lines[0])
    files[record] = "".join(lines).encode()
    bad = tmp_path / "bad.whl"
    with ZipFile(bad, "w") as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)
        if corruption == "duplicate-file":
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr("orca_auto/__init__.py", b"")
    errors = check_wheel_contents(bad, source)
    assert errors
    assert any("RECORD" in error or "duplicate archive" in error for error in errors), errors


@pytest.mark.parametrize("member_name", ["../escaped", "/absolute", "root\\escaped"])
def test_sdist_extraction_rejects_paths_outside_its_directory(
    tmp_path: Path, member_name: str
) -> None:
    archive = tmp_path / "malformed.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        member = tarfile.TarInfo(member_name)
        member.size = 1
        output.addfile(member, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="unsafe sdist path"):
        _unpack_sdist(archive, tmp_path / "unpacked")


def test_sdist_rebuild_input_is_self_contained(tmp_path: Path) -> None:
    archive = tmp_path / "package.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        member = tarfile.TarInfo("package-1.0/pyproject.toml")
        member.size = 1
        output.addfile(member, io.BytesIO(b"x"))
    project = _unpack_sdist(archive, tmp_path / "unpacked")
    assert project == tmp_path / "unpacked" / "package-1.0"
    assert (project / "pyproject.toml").read_bytes() == b"x"


@pytest.mark.parametrize(
    ("invalidation", "accepted"),
    [("checked-hash", True), ("timestamp", False), (None, False)],
)
def test_bytecode_check_rejects_runtimes_an_interpreter_writes_into(
    tmp_path: Path, invalidation: str | None, accepted: bool
) -> None:
    root = tmp_path / "runtime"
    venv.EnvBuilder(symlinks=True).create(root / ".venv")
    python = root / ".venv/bin/python"
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site = root / ".venv/lib" / version / "site-packages"
    for name, text in (
        ("orca_auto/__init__.py", ""),
        ("orca_auto/cli.py", "print('fixture')\n"),
        ("yaml/__init__.py", ""),
        ("pip/__init__.py", ""),
        ("pip/__main__.py", "print('fixture')\n"),
    ):
        (site / name).parent.mkdir(exist_ok=True)
        (site / name).write_text(text)
    if invalidation is not None:
        subprocess.run(
            [str(python), "-I", "-m", "compileall", "-q", "--invalidation-mode", invalidation]
            + [str(site)],
            check=True,
        )
    for path in (root, *root.rglob("*")):
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & ~0o222)
    try:
        if accepted:
            _assert_runtime_writes_no_bytecode(root, work=tmp_path)
        else:
            with pytest.raises(AssertionError, match="interpreter wrote"):
                _assert_runtime_writes_no_bytecode(root, work=tmp_path)
    finally:
        unseal_runtime(root)
