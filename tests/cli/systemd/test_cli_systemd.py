from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from argparse import Namespace
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from orca_auto import (
    _process_evidence,
    cli_systemd_apply,
    cli_systemd_freshness,
    cli_systemd_status,
    cli_systemd_units,
    systemd_plan,
)


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "orca_auto"
    python_path = repo / ".venv" / "bin" / "python"
    config_path = repo / "config" / "orca_auto.yaml"
    python_path.parent.mkdir(parents=True)
    config_path.parent.mkdir(parents=True)
    runs_root = repo / "orca_runs"
    runs_root.mkdir()
    orca_executable = repo / "orca"
    orca_executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    orca_executable.chmod(0o755)
    python_path.write_text("#!/usr/bin/env python\n", encoding="utf-8")
    python_path.chmod(0o755)
    shutil.copytree(
        Path(__file__).resolve().parents[3] / "src" / "orca_auto" / "systemd_templates",
        repo / "src" / "orca_auto" / "systemd_templates",
    )
    config_path.write_text(
        "\n".join(
            [
                f"runs_root: {repo / 'orca_runs'}",
                "messenger:",
                "  discord:",
                "    bot_token: token",
                "    default_channel_id: '123'",
                "orca:",
                "  paths:",
                f"    orca_executable: {orca_executable}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return repo, config_path


def _states_run(
    states: dict[tuple[str, str], str],
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Fake ``run`` answering ``systemctl <verb> <unit>`` from a state table."""

    def _fake_run(
        argv: list[str],
        check: bool = False,
        stdout: Any = None,
        stderr: Any = None,
        text: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, stdout, stderr, text
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"{states[(argv[1], argv[2])]}\n", stderr=""
        )

    return _fake_run


def test_module_cli_reexecs_once_with_actual_import_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.delenv(_process_evidence.PROCESS_IMPORT_SOURCE_ENV, raising=False)
    monkeypatch.setattr(
        _process_evidence.sys,
        "argv",
        ["orca_auto.cli", "queue", "worker"],
    )

    def _fake_execve(executable: str, argv: list[str], environment: dict[str, str]) -> None:
        captured.update(executable=executable, argv=argv, environment=environment)
        raise RuntimeError("exec intercepted")

    monkeypatch.setattr(_process_evidence.os, "execve", _fake_execve)

    with pytest.raises(RuntimeError, match="exec intercepted"):
        _process_evidence.exec_with_import_source_evidence()

    import_source = str(Path(_process_evidence.__file__).resolve(strict=False))
    assert captured["executable"] == sys.executable
    assert captured["argv"] == [
        sys.executable,
        "-m",
        "orca_auto.cli",
        "queue",
        "worker",
    ]
    assert captured["environment"][_process_evidence.PROCESS_IMPORT_SOURCE_ENV] == import_source

    monkeypatch.setenv(_process_evidence.PROCESS_IMPORT_SOURCE_ENV, import_source)
    monkeypatch.setattr(
        _process_evidence.os,
        "execve",
        lambda *_args, **_kwargs: pytest.fail("matching evidence must not re-exec"),
    )
    _process_evidence.exec_with_import_source_evidence()


def test_main_runs_the_worker_evidence_hook_once_for_the_parsed_queue_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The re-exec is bound to the parser's own dispatch, so a parser change
    # that moved or renamed the worker command would surface here instead of
    # silently leaving every worker without process evidence.
    from orca_auto import cli, cli_workers

    dispatched: list[str] = []

    def _fake_worker(args: Any) -> int:
        dispatched.append("worker")
        return 0

    monkeypatch.setattr(cli_workers, "cmd_queue_worker", _fake_worker)
    hook_calls: list[str] = []

    assert cli.main(["queue", "worker"], before_queue_worker=lambda: hook_calls.append("hook")) == 0
    assert hook_calls == ["hook"]
    assert dispatched == ["worker"]

    monkeypatch.setattr(
        cli_workers,
        "cmd_queue_worker",
        lambda args: pytest.fail("a non-worker command must not start the worker"),
    )
    monkeypatch.setattr("orca_auto.cli_queue.cmd_queue_list", lambda args: 0, raising=True)

    assert (
        cli.main(["queue", "list"], before_queue_worker=lambda: pytest.fail("hook must not run"))
        == 0
    )


def test_module_entry_point_binds_the_worker_evidence_hook() -> None:
    # Only the module CLI (`python -m orca_auto.cli`) re-execs: the console
    # script keeps its argv shape, and library callers of ``main`` never exec.
    from orca_auto import cli

    source = Path(cli.__file__).read_text(encoding="utf-8")
    entry = source[source.index('if __name__ == "__main__":') :]
    assert "main(before_queue_worker=exec_with_import_source_evidence)" in entry


def test_build_systemd_install_plan_renders_repo_and_config_paths(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    unit_dir = tmp_path / "units"

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=unit_dir,
        is_root=lambda: True,
    )

    assert plan.enabled_unit == "orca_auto-runtime@alice.target"
    assert plan.use_sudo is False
    assert plan.warnings == ()
    assert plan.commands == (
        ("systemctl", "daemon-reload"),
        ("systemctl", "enable", "orca_auto-runtime@alice.target"),
        ("systemctl", "reset-failed", "orca_auto-queue-worker@alice.service"),
        ("systemctl", "restart", "orca_auto-runtime@alice.target"),
        ("systemctl", "is-active", "--quiet", "orca_auto-queue-worker@alice.service"),
        ("systemctl", "disable", "orca_auto-queue-worker@alice.service"),
        ("systemctl", "disable", "orca_auto-engine-workers@alice.target"),
    )

    unit_by_name = {unit.name: unit for unit in plan.units}
    worker_content = unit_by_name["orca_auto-queue-worker@.service"].content
    assert "-m orca_auto.cli queue worker\n" in worker_content
    assert "--app" not in worker_content
    assert f"WorkingDirectory={repo.resolve(strict=False)}" in worker_content
    assert f"Environment=ORCA_AUTO_CONFIG={config_path.resolve(strict=False)}" in worker_content
    assert f"ExecStart={repo.resolve(strict=False)}/.venv/bin/python" in worker_content
    assert "NoNewPrivileges=true" in worker_content
    assert "PrivateTmp=true" in worker_content
    assert "ProtectSystem=full" in worker_content
    assert "ProtectHome=read-only" in worker_content
    assert "UMask=0077" in worker_content
    # systemd stops only the supervisor; it forwards the stop to the worker,
    # which owns its children's shutdown. The stop budget is the worker's own:
    # 4 jobs x (10 s + 5 s) + 15 s margin + the supervisor's 5 s kill wait.
    assert "KillMode=mixed" in worker_content
    assert "KillMode=control-group" not in worker_content
    assert "TimeoutStopSec=87" in worker_content
    assert "TimeoutStopSec=30" not in worker_content
    assert "StartLimitIntervalSec=300" in worker_content
    assert "StartLimitBurst=3" in worker_content
    assert "Restart=on-failure" in worker_content
    assert "RestartSec=30" in worker_content
    assert f"ReadWritePaths={repo.resolve(strict=False) / 'orca_runs'}" in worker_content
    engine_target = unit_by_name["orca_auto-engine-workers@.target"].content
    assert "Wants=orca_auto-queue-worker@%i.service" in engine_target
    assert "Wants=orca_auto-xtb-md-worker@%i.service" not in engine_target
    runtime_target = unit_by_name["orca_auto-runtime@.target"].content
    assert "Wants=orca_auto-engine-workers@%i.target" in runtime_target
    assert "Wants=orca_auto-queue-worker@%i.service" not in runtime_target
    assert unit_by_name["orca_auto-runtime@.target"].destination == (
        unit_dir.resolve(strict=False) / "orca_auto-runtime@.target"
    )


def test_systemd_renderer_escapes_literal_percent_only_in_rendered_paths(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path / "checkout%i")
    unit_dir = tmp_path / "units"

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=unit_dir,
        no_enable=True,
        is_root=lambda: True,
    )

    unit_by_name = {unit.name: unit for unit in plan.units}
    escaped_repo = str(repo.resolve(strict=False)).replace("%", "%%")
    escaped_config = str(config_path.resolve(strict=False)).replace("%", "%%")
    worker_content = unit_by_name["orca_auto-queue-worker@.service"].content
    assert f"WorkingDirectory={escaped_repo}" in worker_content
    assert f"Environment=ORCA_AUTO_CONFIG={escaped_config}" in worker_content
    assert f"ExecStart={escaped_repo}/.venv/bin/python" in worker_content
    assert f"ReadWritePaths={escaped_repo}/orca_runs" in worker_content
    # Template-owned instance specifiers are not path data and must still expand.
    assert "User=%i" in worker_content
    assert "PartOf=orca_auto-engine-workers@%i.target" in worker_content
    assert (
        "Wants=orca_auto-queue-worker@%i.service"
        in unit_by_name["orca_auto-engine-workers@.target"].content
    )
    if shutil.which("systemd-analyze") is not None:
        unit_dir.mkdir()
        for unit in plan.units:
            unit.destination.write_text(unit.content, encoding="utf-8")
        result = subprocess.run(
            ["systemd-analyze", "verify", *(str(unit.destination) for unit in plan.units)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr


def test_systemd_default_nested_admission_uses_writable_runs_root(
    tmp_path: Path,
) -> None:
    repo, config_path = _make_repo(tmp_path)
    runs_root = repo / "nested_runs"
    runs_root.mkdir()
    config_path.write_text(
        "\n".join(
            [
                f"runs_root: {runs_root}",
                "messenger:",
                "  discord:",
                "    bot_token: token",
                "    default_channel_id: '123'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        no_enable=True,
        is_root=lambda: True,
    )

    unit_by_name = {unit.name: unit for unit in plan.units}
    worker_content = unit_by_name["orca_auto-queue-worker@.service"].content
    admission_root = runs_root / ".admission"
    assert not admission_root.exists()
    assert f"ReadWritePaths={runs_root.resolve(strict=False)}" in worker_content
    assert str(admission_root.resolve(strict=False)) not in worker_content


def test_systemd_rejects_a_repo_without_unit_templates(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    shutil.rmtree(repo / "src" / "orca_auto" / "systemd_templates")

    with pytest.raises(
        ValueError,
        match=r"--repo must name a checkout that contains src/orca_auto/systemd_templates",
    ):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            no_enable=True,
            is_root=lambda: True,
        )


def test_systemd_install_rejects_the_removed_admission_root_with_a_hint(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + f"scheduler:\n  admission_root: {repo / 'admission'}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"scheduler\.admission_root was removed"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            no_enable=True,
            is_root=lambda: True,
        )


def test_systemd_templates_are_loaded_from_required_repo_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, config_path = _make_repo(tmp_path)
    # Templates come from the --repo checkout, never from the installed package
    # location, so an installer imported from a wheel still renders them.
    wheel_module = tmp_path / "wheel" / "site-packages" / "orca_auto" / "systemd_plan.py"
    monkeypatch.setattr(systemd_plan, "__file__", str(wheel_module))

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        no_enable=True,
        is_root=lambda: True,
    )

    assert {unit.name for unit in plan.units} == set(systemd_plan.SYSTEMD_UNIT_NAMES)


def test_systemd_rejects_orca_scoped_admission_override(
    tmp_path: Path,
) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.write_text(
        "\n".join(
            [
                f"runs_root: {repo / 'orca_runs'}",
                "orca:",
                "  scheduler:",
                f"    admission_root: {repo / 'orca_admission'}",
                "messenger:",
                "  discord:",
                "    bot_token: token",
                "    default_channel_id: '123'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Unknown orca config fields are not supported"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            is_root=lambda: True,
        )


def test_systemd_stop_timeout_follows_configured_concurrency(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.write_text(
        "\n".join(
            [
                f"runs_root: {repo / 'orca_runs'}",
                "scheduler:",
                "  max_active_simulations: 2",
                "messenger:",
                "  discord:",
                "    bot_token: token",
                "    default_channel_id: '123'",
                "orca:",
                "  paths:",
                f"    orca_executable: {repo / 'orca'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        is_root=lambda: True,
    )

    unit_by_name = {unit.name: unit for unit in plan.units}
    worker_content = unit_by_name["orca_auto-queue-worker@.service"].content
    # 2 jobs x (10 s + 5 s) + 15 s margin + 5 s supervisor kill wait.
    assert "TimeoutStopSec=57\n" in worker_content
    assert "TimeoutStopSec=87" not in worker_content


def test_systemd_rejects_non_mapping_orca_scheduler(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.write_text(
        "\n".join(
            [
                f"runs_root: {repo / 'orca_runs'}",
                "scheduler:",
                "  max_active_simulations: 1",
                "orca:",
                "  scheduler: disabled",
                "messenger:",
                "  discord:",
                "    bot_token: token",
                "    default_channel_id: '123'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Unknown orca config fields are not supported"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            is_root=lambda: True,
        )


def test_systemd_read_write_paths_omit_invalid_runs_root(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.write_text(
        "\n".join(
            [
                "runs_root: './runs'",
                "messenger:",
                "  discord:",
                "    bot_token: token",
                "    default_channel_id: '123'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        no_enable=True,
        is_root=lambda: True,
    )

    unit_by_name = {unit.name: unit for unit in plan.units}
    worker_content = unit_by_name["orca_auto-queue-worker@.service"].content
    # A cwd-derived path must not be granted; the placeholder comment stays.
    assert "ReadWritePaths=" not in worker_content
    assert "# ReadWritePaths omitted" in worker_content


def test_systemd_install_fails_closed_on_a_config_that_does_not_load(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "bogus_key: 1\n", encoding="utf-8"
    )
    unit_dir = tmp_path / "units"

    result = cli_systemd_apply.cmd_systemd_install(
        Namespace(
            target_user="alice",
            repo=str(repo),
            config=str(config_path),
            unit_dir=str(unit_dir),
            worker_only=False,
            no_enable=True,
            no_start=False,
            dry_run=False,
            no_sudo=True,
        ),
        deps=cli_systemd_apply.SystemdInstallCliDeps(
            run=lambda argv, **_kwargs: pytest.fail("no systemctl call for a broken config"),
            is_root=lambda: True,
        ),
    )

    assert result == 1
    assert not unit_dir.exists()
    captured = capsys.readouterr()
    assert captured.err.startswith("error: ")
    assert "Unknown top-level config fields" in captured.err


def test_rendered_systemd_units_pass_systemd_analyze_verify(tmp_path: Path) -> None:
    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze is not installed")
    repo, config_path = _make_repo(tmp_path)
    unit_dir = tmp_path / "units"

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=unit_dir,
        is_root=lambda: True,
    )
    unit_dir.mkdir()
    for unit in plan.units:
        unit.destination.write_text(unit.content, encoding="utf-8")

    result = subprocess.run(
        ["systemd-analyze", "verify", *(str(unit.destination) for unit in plan.units)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_build_systemd_install_plan_rejects_unsafe_user(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)

    with pytest.raises(ValueError, match="--user must be a Linux account name"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice/../../evil",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            is_root=lambda: True,
        )


def test_build_systemd_install_plan_rejects_paths_that_break_unit_syntax(
    tmp_path: Path,
) -> None:
    repo, config_path = _make_repo(tmp_path / "with space")

    with pytest.raises(ValueError, match="--repo must not contain whitespace"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            is_root=lambda: True,
        )


@pytest.mark.parametrize("character", ['"', "'", "\\", "$"])
@pytest.mark.parametrize("path_kind", ["repo", "config", "runtime"])
def test_systemd_rejects_unquoted_setting_metacharacters(
    tmp_path: Path,
    character: str,
    path_kind: str,
) -> None:
    repo_base = tmp_path / (f"checkout{character}value" if path_kind == "repo" else "checkout")
    repo, config_path = _make_repo(repo_base)
    if path_kind == "config":
        unsafe_config = config_path.with_name(f"orca{character}auto.yaml")
        config_path.rename(unsafe_config)
        config_path = unsafe_config
    elif path_kind == "runtime":
        config_path.write_text(
            "\n".join(
                [
                    f"runs_root: {repo / f'runs{character}root'}",
                    "messenger:",
                    "  discord:",
                    "    bot_token: token",
                    "    default_channel_id: '123'",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    with pytest.raises(
        ValueError,
        match="must not contain quotes, backslashes, or dollar signs",
    ):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            no_enable=True,
            is_root=lambda: True,
        )


def test_systemd_install_rejects_metacharacter_before_any_apply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, config_path = _make_repo(tmp_path)
    unsafe_config = config_path.with_name("orca$auto.yaml")
    config_path.rename(unsafe_config)
    unit_dir = tmp_path / "units"
    commands: list[tuple[str, ...]] = []

    def reject_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 99)

    result = cli_systemd_apply.cmd_systemd_install(
        Namespace(
            target_user="alice",
            repo=str(repo),
            config=str(unsafe_config),
            unit_dir=str(unit_dir),
            worker_only=False,
            no_enable=True,
            no_start=False,
            dry_run=False,
            no_sudo=True,
        ),
        deps=cli_systemd_apply.SystemdInstallCliDeps(
            run=reject_run,
            is_root=lambda: True,
        ),
    )

    assert result == 1
    assert commands == []
    assert not unit_dir.exists()
    assert "must not contain quotes, backslashes, or dollar signs" in capsys.readouterr().err


def test_systemd_read_write_paths_reject_whitespace_from_config(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.write_text(
        "\n".join(
            [
                f"runs_root: {repo / 'orca runs'}",
                "messenger:",
                "  discord:",
                "    bot_token: token",
                "    default_channel_id: '123'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="ReadWritePaths path must not contain whitespace"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            is_root=lambda: True,
        )


def test_build_systemd_install_plan_worker_only_enables_engine_target(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        worker_only=True,
        no_start=True,
        is_root=lambda: True,
    )

    assert plan.enabled_unit == "orca_auto-engine-workers@alice.target"
    assert plan.commands == (
        ("systemctl", "daemon-reload"),
        ("systemctl", "enable", "orca_auto-engine-workers@alice.target"),
        ("systemctl", "disable", "orca_auto-queue-worker@alice.service"),
        ("systemctl", "disable", "orca_auto-runtime@alice.target"),
    )
    assert any("--no-start" in warning for warning in plan.warnings)


def test_build_systemd_install_plan_worker_only_stops_runtime_then_restarts_worker(
    tmp_path: Path,
) -> None:
    repo, config_path = _make_repo(tmp_path)

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        worker_only=True,
        is_root=lambda: True,
    )

    assert plan.commands == (
        ("systemctl", "daemon-reload"),
        ("systemctl", "enable", "orca_auto-engine-workers@alice.target"),
        ("systemctl", "reset-failed", "orca_auto-queue-worker@alice.service"),
        ("systemctl", "restart", "orca_auto-engine-workers@alice.target"),
        ("systemctl", "is-active", "--quiet", "orca_auto-queue-worker@alice.service"),
        ("systemctl", "disable", "orca_auto-queue-worker@alice.service"),
        ("systemctl", "disable", "orca_auto-runtime@alice.target"),
    )


def test_build_systemd_install_plan_no_enable_does_not_change_selected_or_live_mode(
    tmp_path: Path,
) -> None:
    repo, config_path = _make_repo(tmp_path)

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        no_enable=True,
        is_root=lambda: True,
    )

    assert plan.enabled_unit is None
    assert plan.commands == (("systemctl", "daemon-reload"),)
    assert any("--no-enable" in warning for warning in plan.warnings)


def test_cmd_systemd_install_writes_units_and_runs_commands(
    tmp_path: Path,
    capsys: Any,
) -> None:
    repo, config_path = _make_repo(tmp_path)
    unit_dir = tmp_path / "units"
    runner = _FakeSudoSystemd(unit_dir)

    args = Namespace(
        target_user="alice",
        repo=str(repo),
        config=str(config_path),
        unit_dir=str(unit_dir),
        worker_only=False,
        no_enable=False,
        no_start=False,
        dry_run=False,
        no_sudo=True,
    )

    result = cli_systemd_apply.cmd_systemd_install(
        args,
        deps=cli_systemd_apply.SystemdInstallCliDeps(run=runner, is_root=lambda: True),
    )

    assert result == 0
    assert runner.enabled == {
        "orca_auto-runtime@alice.target": "enabled",
        "orca_auto-engine-workers@alice.target": "disabled",
        "orca_auto-queue-worker@alice.service": "disabled",
    }
    assert set(unit for unit, state in runner.active.items() if state == "active") == set(
        runner.active
    )
    assert (unit_dir / "orca_auto-queue-worker@.service").exists()
    assert not (unit_dir / "orca_auto-xtb-md-worker@.service").exists()
    assert (unit_dir / "orca_auto-engine-workers@.target").exists()
    assert (unit_dir / "orca_auto-runtime@.target").exists()
    captured = capsys.readouterr().out
    assert "installed:" in captured
    assert "enabled: orca_auto-runtime@alice.target" in captured


def test_cmd_systemd_install_dry_run_does_not_write_units(
    tmp_path: Path,
    capsys: Any,
) -> None:
    repo, config_path = _make_repo(tmp_path)
    unit_dir = tmp_path / "units"

    args = Namespace(
        target_user="alice",
        repo=str(repo),
        config=str(config_path),
        unit_dir=str(unit_dir),
        worker_only=True,
        no_enable=False,
        no_start=False,
        dry_run=True,
        no_sudo=True,
    )

    result = cli_systemd_apply.cmd_systemd_install(
        args,
        deps=cli_systemd_apply.SystemdInstallCliDeps(is_root=lambda: True),
    )

    assert result == 0
    assert not unit_dir.exists()
    captured = capsys.readouterr().out
    assert "systemd install plan:" in captured
    assert "enable: orca_auto-engine-workers@alice.target" in captured
    assert "systemctl disable orca_auto-runtime@alice.target" in captured
    assert "systemctl enable orca_auto-engine-workers@alice.target" in captured
    assert "systemctl reset-failed orca_auto-queue-worker@alice.service" in captured
    assert "systemctl restart orca_auto-engine-workers@alice.target" in captured
    assert "systemctl is-active --quiet orca_auto-queue-worker@alice.service" in captured


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "runtime config preflight failed"),
        ("messenger: [\n", "Invalid YAML syntax"),
    ],
)
def test_live_systemd_install_rejects_missing_or_invalid_runtime_config(
    tmp_path: Path,
    content: str | None,
    message: str,
) -> None:
    repo, config_path = _make_repo(tmp_path)
    if content is None:
        config_path.unlink()
    else:
        config_path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            is_root=lambda: True,
        )


def test_no_start_rejects_missing_runtime_config_before_enabling(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.unlink()

    with pytest.raises(ValueError, match="runtime config preflight failed"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=repo,
            config=config_path,
            unit_dir=tmp_path / "units",
            no_start=True,
            is_root=lambda: True,
        )


def test_no_enable_allows_staging_units_with_missing_config(tmp_path: Path) -> None:
    repo, config_path = _make_repo(tmp_path)
    config_path.unlink()

    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=repo,
        config=config_path,
        unit_dir=tmp_path / "units",
        no_enable=True,
        is_root=lambda: True,
    )

    assert any("config file does not exist" in warning for warning in plan.warnings)
    assert any("--no-enable" in warning for warning in plan.warnings)


def test_cmd_service_status_prints_compact_systemd_state(capsys: Any) -> None:
    states = {
        ("is-active", "orca_auto-runtime@alice.target"): "active",
        ("is-enabled", "orca_auto-runtime@alice.target"): "enabled",
        ("is-active", "orca_auto-engine-workers@alice.target"): "active",
        ("is-enabled", "orca_auto-engine-workers@alice.target"): "disabled",
        ("is-active", "orca_auto-queue-worker@alice.service"): "active",
        ("is-enabled", "orca_auto-queue-worker@alice.service"): "disabled",
    }

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user=None),
        deps=cli_systemd_status.ServiceStatusDeps(
            default_service_user=lambda: "alice",
            run=_states_run(states),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (None, ()),
        ),
    )

    assert result == 0
    output = capsys.readouterr().out
    assert "orca_auto service status for alice (full):" in output
    assert "Active" in output
    assert "Startup" not in output
    assert "Enabled" not in output
    assert "worker" in output
    assert "orca_auto-queue-worker@alice.service" in output


def test_cmd_service_status_worker_only_requires_only_worker(capsys: Any) -> None:
    statuses = (
        cli_systemd_units.ServiceUnitStatus(
            label="runtime",
            unit="orca_auto-runtime@alice.target",
            active="inactive",
            enabled="disabled",
        ),
        cli_systemd_units.ServiceUnitStatus(
            label="engines",
            unit="orca_auto-engine-workers@alice.target",
            active="active",
            enabled="enabled",
        ),
        cli_systemd_units.ServiceUnitStatus(
            label="worker",
            unit="orca_auto-queue-worker@alice.service",
            active="active",
            enabled="disabled",
        ),
    )

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice", json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (None, ()),
        ),
    )

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "worker-only"
    assert payload["ok"] is True
    required = {item["label"] for item in payload["services"] if item["required"]}
    assert required == {"engines", "worker"}


def test_cmd_service_status_hides_runtime_managed_enabled_noise(
    capsys: Any,
) -> None:
    statuses = (
        cli_systemd_units.ServiceUnitStatus(
            label="runtime",
            unit="orca_auto-runtime@alice.target",
            active="active",
            enabled="enabled",
        ),
        cli_systemd_units.ServiceUnitStatus(
            label="engines",
            unit="orca_auto-engine-workers@alice.target",
            active="active",
            enabled="disabled",
        ),
        cli_systemd_units.ServiceUnitStatus(
            label="worker",
            unit="orca_auto-queue-worker@alice.service",
            active="active",
            enabled="disabled",
        ),
    )

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice"),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (None, ()),
        ),
    )

    assert result == 0
    output = capsys.readouterr().out
    assert "Startup" not in output
    assert "Enabled" not in output
    assert "via runtime" not in output
    assert "disabled" not in output


def test_cmd_service_status_emits_json(capsys: Any) -> None:
    states = {
        ("is-active", "orca_auto-runtime@alice.target"): "active",
        ("is-enabled", "orca_auto-runtime@alice.target"): "enabled",
        ("is-active", "orca_auto-engine-workers@alice.target"): "active",
        ("is-enabled", "orca_auto-engine-workers@alice.target"): "disabled",
        ("is-active", "orca_auto-queue-worker@alice.service"): "failed",
        ("is-enabled", "orca_auto-queue-worker@alice.service"): "disabled",
        ("is-active", "orca_auto-bot@alice.service"): "inactive",
        ("is-enabled", "orca_auto-bot@alice.service"): "disabled",
    }

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user=None, json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            default_service_user=lambda: "alice",
            run=_states_run(states),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (None, ()),
        ),
    )

    # A failed unit yields a non-zero exit even in JSON mode.
    assert result == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["target_user"] == "alice"
    assert payload["ok"] is False
    worker = next(s for s in payload["services"] if s["label"] == "worker")
    assert worker["active"] == "failed"


def _healthy_worker_only_statuses() -> tuple[Any, ...]:
    return (
        cli_systemd_units.ServiceUnitStatus(
            label="runtime",
            unit="orca_auto-runtime@alice.target",
            active="inactive",
            enabled="disabled",
        ),
        cli_systemd_units.ServiceUnitStatus(
            label="engines",
            unit="orca_auto-engine-workers@alice.target",
            active="active",
            enabled="enabled",
        ),
        cli_systemd_units.ServiceUnitStatus(
            label="worker",
            unit="orca_auto-queue-worker@alice.service",
            active="active",
            enabled="enabled",
        ),
    )


def test_service_status_missing_engines_takes_priority_over_stale_worker(capsys: Any) -> None:
    runtime, _, worker = _healthy_worker_only_statuses()
    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice", json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            which=lambda name: "/bin/systemctl",
            collect_service_status=lambda user, run: (runtime, worker),
            collect_worker_staleness=lambda statuses, run: (None, ("worker stale",)),
        ),
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert result == 1
    assert payload["ok"] is False
    assert payload["mode"] == "worker-only"
    assert payload["error"] == "required services are not active"
    assert "worker stale" in captured.err


def test_cmd_service_status_judges_only_units_and_worker_freshness(capsys: Any) -> None:
    # The command is the cutover gate for a prepared runtime; the invoking
    # interpreter's own distribution metadata (a dev-checkout concern) is not
    # part of its payload or its exit code.
    statuses = _healthy_worker_only_statuses()

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice", json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (None, ()),
        ),
    )

    assert result == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "version_drift" not in payload
    assert set(payload) == {"target_user", "mode", "ok", "worker_staleness", "services"}
    assert captured.err == ""


def _stale_checkout_worker() -> dict[str, Any]:
    """One stale worker row as the checkout collector emits it."""
    return {
        "label": "worker",
        "unit": "orca_auto-queue-worker@alice.service",
        "pid": 4242,
        "started_epoch": 900_000,
        "source_root": "/srv/orca_auto",
        "head_sha": "a" * 40,
        "head_commit_epoch": 950_000,
        "head_update_epoch": 1_000_000,
        "import_source": "/srv/orca_auto/src/orca_auto/_process_evidence.py",
        "process_start_ticks": 123_456,
    }


def _checkout_staleness_payload(
    *, stale: list[dict[str, Any]], undetermined: list[dict[str, Any]]
) -> dict[str, Any]:
    """A ``collect_worker_staleness`` payload for one editable checkout."""
    workers = [dict(row) for row in stale] or (
        [] if undetermined else [{**_stale_checkout_worker(), "started_epoch": 1_100_000}]
    )
    return {
        "head_commit_epoch": 950_000 if workers else None,
        "source_root": "/srv/orca_auto" if workers else None,
        "head_sha": "a" * 40 if workers else None,
        "head_update_epoch": 1_000_000 if workers else None,
        "workers": workers,
        "stale": stale,
        "undetermined": undetermined,
        "uncompared": [],
    }


def test_cmd_service_status_gates_on_stale_worker_process(capsys: Any) -> None:
    statuses = _healthy_worker_only_statuses()
    verdict = _checkout_staleness_payload(stale=[_stale_checkout_worker()], undetermined=[])
    explanation = "orca_auto-queue-worker@alice.service (pid 4242) runs pre-deploy code"

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice", json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (verdict, (explanation,)),
        ),
    )

    # Every required unit is active and the metadata is current, so the
    # deployment is only unhealthy because a worker still runs pre-deploy code.
    assert result == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    # ``ok`` mirrors the exit code, so a stale worker fails the JSON verdict too.
    assert payload["ok"] is False
    assert payload["error"] == "a worker runs stale code or could not be judged"
    assert payload["worker_staleness"] == verdict
    # The collector's explanation is printed as given, with the restart hint.
    assert captured.err == (
        f"error: {explanation}\n"
        "hint: restart the workers in an idle window: orca_auto service restart\n"
    )


def test_cmd_service_status_gates_on_undetermined_worker_process(capsys: Any) -> None:
    statuses = _healthy_worker_only_statuses()
    verdict = _checkout_staleness_payload(
        stale=[],
        undetermined=[
            {
                "label": "worker",
                "unit": "orca_auto-queue-worker@alice.service",
                "detail": "no readable main PID",
            }
        ],
    )

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice", json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (
                verdict,
                (
                    "cannot judge worker code freshness for "
                    "orca_auto-queue-worker@alice.service: no readable main PID",
                ),
            ),
        ),
    )

    # A worker that cannot be inspected must not pass for fresh.
    assert result == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["worker_staleness"] == verdict
    assert "cannot judge worker code freshness" in captured.err
    assert "no readable main PID" in captured.err


def test_cmd_service_status_accepts_fresh_worker_processes(capsys: Any) -> None:
    statuses = _healthy_worker_only_statuses()
    verdict = _checkout_staleness_payload(stale=[], undetermined=[])

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice", json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (verdict, ()),
        ),
    )

    assert result == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["worker_staleness"] == verdict
    assert captured.err == ""


def test_cmd_service_status_consults_the_real_staleness_collector_by_default(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every other status test injects the verdict, which leaves the production
    # wiring itself untested: unhooking the default would disable the gate with
    # a green suite.
    statuses = _healthy_worker_only_statuses()
    verdict = _checkout_staleness_payload(stale=[_stale_checkout_worker()], undetermined=[])
    monkeypatch.setattr(
        cli_systemd_freshness,
        "collect_worker_staleness",
        lambda statuses, run=None: (verdict, ("stale",)),
    )

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice", json=True),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
        ),
    )

    assert result == 1
    assert json.loads(capsys.readouterr().out)["worker_staleness"] == verdict


def test_cmd_service_status_fails_when_systemctl_is_missing(capsys: Any) -> None:
    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user=None),
        deps=cli_systemd_status.ServiceStatusDeps(which=lambda name: None),
    )

    assert result == 1
    assert "systemctl is not available" in capsys.readouterr().err


def _single_unit_plan(
    tmp_path: Path,
    *,
    use_sudo: bool = False,
    commands: tuple[tuple[str, ...], ...] = (),
    enabled_unit: str | None = None,
) -> systemd_plan.SystemdInstallPlan:
    python_path = tmp_path / ".venv" / "bin" / "python"
    python_path.parent.mkdir(parents=True, exist_ok=True)
    python_path.write_text("#!/usr/bin/env python\n", encoding="utf-8")
    python_path.chmod(0o755)
    return systemd_plan.SystemdInstallPlan(
        target_user="alice",
        repo=tmp_path,
        python_path=python_path,
        config=tmp_path / "config" / "orca_auto.yaml",
        unit_dir=tmp_path / "units",
        units=(
            systemd_plan.RenderedUnit(
                name="orca_auto-queue-worker@.service",
                destination=tmp_path / "units" / "orca_auto-queue-worker@.service",
                content="[Unit]\nDescription=Test\n",
            ),
        ),
        commands=commands,
        enabled_unit=enabled_unit,
        use_sudo=use_sudo,
        warnings=(),
    )


class _FakeSudoSystemd:
    def __init__(
        self,
        unit_dir: Path,
        *,
        enabled: dict[str, str] | None = None,
        active: dict[str, str] | None = None,
        failures: dict[tuple[str, ...], list[int]] | None = None,
    ) -> None:
        user = "alice"
        self.unit_dir = unit_dir
        self.commands: list[tuple[str, ...]] = []
        self.enabled = {
            f"orca_auto-runtime@{user}.target": "disabled",
            f"orca_auto-engine-workers@{user}.target": "disabled",
            f"orca_auto-queue-worker@{user}.service": "disabled",
        }
        self.enabled.update(enabled or {})
        self.active = {
            f"orca_auto-runtime@{user}.target": "inactive",
            f"orca_auto-engine-workers@{user}.target": "inactive",
            f"orca_auto-queue-worker@{user}.service": "inactive",
        }
        self.active.update(active or {})
        self.failures = failures or {}

    def _validated_mutation_path(self, value: str) -> Path:
        path = Path(value)
        absolute = Path(os.path.abspath(path))
        unit_absolute = Path(os.path.abspath(self.unit_dir))
        if absolute != unit_absolute and unit_absolute not in absolute.parents:
            pytest.fail(f"fake runner refused mutation outside unit dir: {path}")
        return path

    def _systemctl(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        action = argv[1]
        if action == "is-enabled":
            unit = argv[-1]
            if unit not in self.enabled:
                pytest.fail(f"unregistered enable-state query: {command}")
            state = self.enabled[unit]
            rc = 0 if state in {"enabled", "enabled-runtime"} else 1
            return subprocess.CompletedProcess(argv, rc, stdout=f"{state}\n", stderr="")
        if action == "show":
            unit = argv[-1]
            if argv[2:4] != ["--property=ActiveState", "--value"]:
                pytest.fail(f"unsupported show query: {command}")
            if unit not in self.active:
                pytest.fail(f"unregistered active-state query: {command}")
            return subprocess.CompletedProcess(argv, 0, stdout=f"{self.active[unit]}\n", stderr="")
        if action == "is-active":
            unit = argv[-1]
            if unit not in self.active:
                pytest.fail(f"unregistered readiness query: {command}")
            rc = 0 if self.active[unit] == "active" else 3
            return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")
        if action in {"enable", "disable", "mask"}:
            unit = argv[-1]
            if unit not in self.enabled:
                pytest.fail(f"unregistered enable-state mutation: {command}")
            if action == "enable":
                self.enabled[unit] = "enabled-runtime" if "--runtime" in argv else "enabled"
            elif action == "mask":
                self.enabled[unit] = "masked-runtime" if "--runtime" in argv else "masked"
            else:
                self.enabled[unit] = "disabled"
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if action == "stop":
            unit = argv[-1]
            if unit not in self.active:
                pytest.fail(f"unregistered stop: {command}")
            self.active[unit] = "inactive"
            if unit.startswith("orca_auto-runtime@"):
                self.active["orca_auto-engine-workers@alice.target"] = "inactive"
                self.active["orca_auto-queue-worker@alice.service"] = "inactive"
            elif unit.startswith("orca_auto-engine-workers@"):
                self.active["orca_auto-queue-worker@alice.service"] = "inactive"
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if action == "restart":
            unit = argv[-1]
            if unit not in self.active:
                pytest.fail(f"unregistered restart: {command}")
            self.active[unit] = "active"
            if unit.startswith("orca_auto-runtime@"):
                self.active["orca_auto-engine-workers@alice.target"] = "active"
                self.active["orca_auto-queue-worker@alice.service"] = "active"
            elif unit.startswith("orca_auto-engine-workers@"):
                self.active["orca_auto-queue-worker@alice.service"] = "active"
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if action in {"daemon-reload", "reset-failed"}:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        pytest.fail(f"unsupported fake systemctl command: {command}")

    def __call__(
        self,
        argv: list[str],
        check: bool = False,
        capture_output: bool = False,
        text: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, capture_output, text
        normalized = list(argv)
        if normalized and normalized[0] == "sudo":
            normalized = normalized[1:]
        command = tuple(normalized)
        self.commands.append(command)
        injected = self.failures.get(command)
        if injected:
            rc = injected.pop(0)
            if rc != 0:
                return subprocess.CompletedProcess(normalized, rc, stdout="", stderr="injected")
        if normalized[0] == "systemctl":
            return self._systemctl(normalized)
        if normalized[0] == "mkdir":
            paths = normalized[2:] if normalized[1] == "-p" else normalized[1:]
            for raw_path in paths:
                path = self._validated_mutation_path(raw_path)
                try:
                    path.mkdir(parents=normalized[1] == "-p", exist_ok=normalized[1] == "-p")
                except FileExistsError:
                    return subprocess.CompletedProcess(normalized, 1, stdout="", stderr="exists")
            return subprocess.CompletedProcess(normalized, 0, stdout="", stderr="")
        if normalized[:3] == ["install", "-m", "0644"]:
            source = Path(normalized[3])
            destination = self._validated_mutation_path(normalized[4])
            destination.unlink(missing_ok=True)
            shutil.copyfile(source, destination, follow_symlinks=False)
            destination.chmod(0o644)
            return subprocess.CompletedProcess(normalized, 0, stdout="", stderr="")
        pytest.fail(f"unsupported fake command: {command}")


def test_apply_systemd_install_plan_reports_direct_write_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _single_unit_plan(tmp_path)
    plan.unit_dir.write_text("not a directory", encoding="utf-8")

    assert cli_systemd_apply.apply_systemd_install_plan(plan) == 1
    assert "failed to write systemd units" in capsys.readouterr().err


def test_apply_systemd_install_plan_rejects_missing_python_before_writing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _single_unit_plan(tmp_path)
    (tmp_path / ".venv" / "bin" / "python").unlink()
    commands: list[tuple[str, ...]] = []

    def fake_run(argv: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        del check
        commands.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0)

    assert cli_systemd_apply.apply_systemd_install_plan(plan, run=fake_run) == 1
    assert not plan.unit_dir.exists()
    assert commands == []
    assert "repair the selected Python environment" in capsys.readouterr().err


def test_apply_systemd_install_plan_requires_sudo_when_plan_uses_sudo(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("orca_auto.cli_systemd_apply.shutil.which", lambda name: None)

    assert (
        cli_systemd_apply.apply_systemd_install_plan(_single_unit_plan(tmp_path, use_sudo=True))
        == 1
    )
    assert "sudo is required to write system units" in capsys.readouterr().err


def test_apply_systemd_install_plan_stops_when_sudo_write_command_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "orca_auto.cli_systemd_apply.shutil.which",
        lambda name: "/usr/bin/sudo" if name == "sudo" else None,
    )

    def fake_run(argv: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        del check
        commands.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 7 if argv[1] == "mkdir" else 0)

    result = cli_systemd_apply.apply_systemd_install_plan(
        _single_unit_plan(tmp_path, use_sudo=True),
        run=fake_run,
    )

    # The raw sudo exit status is never passed through (PUBLIC_CONTRACTS).
    assert result == 1
    assert commands == [("sudo", "mkdir", "-p", str(tmp_path / "units"))]
    assert f"error: `mkdir -p {tmp_path / 'units'}` (exit status 7) failed" in (
        capsys.readouterr().err
    )


def test_apply_systemd_install_plan_reports_failed_sudo_unit_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "orca_auto.cli_systemd_apply.shutil.which",
        lambda name: "/usr/bin/sudo" if name == "sudo" else None,
    )
    plan = _single_unit_plan(tmp_path, use_sudo=True, commands=(("systemctl", "daemon-reload"),))
    commands: list[tuple[str, ...]] = []

    def fake_run(argv: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        del check
        commands.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 2 if argv[1] == "install" else 0)

    # Exit status 2 from sudo must not masquerade as an argparse usage error.
    assert cli_systemd_apply.apply_systemd_install_plan(plan, run=fake_run) == 1

    assert [command[1] for command in commands] == ["mkdir", "install"]
    captured = capsys.readouterr()
    assert "error: `install -m 0644 " in captured.err
    assert "(exit status 2) failed" in captured.err
    assert "rerun `orca_auto systemd install`" in captured.err
    assert "installed:" not in captured.out


def test_apply_systemd_install_plan_sudo_installs_units_then_runs_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "orca_auto.cli_systemd_apply.shutil.which",
        lambda name: "/usr/bin/sudo" if name == "sudo" else None,
    )
    plan = _single_unit_plan(
        tmp_path,
        use_sudo=True,
        commands=(
            ("systemctl", "daemon-reload"),
            ("systemctl", "restart", "orca_auto-runtime@alice.target"),
        ),
        enabled_unit="orca_auto-runtime@alice.target",
    )
    runner = _FakeSudoSystemd(plan.unit_dir)

    assert cli_systemd_apply.apply_systemd_install_plan(plan, run=runner) == 0

    destination = plan.units[0].destination
    assert destination.read_text(encoding="utf-8") == plan.units[0].content
    assert (destination.stat().st_mode & 0o777) == 0o644
    assert runner.commands == [
        ("mkdir", "-p", str(plan.unit_dir)),
        ("install", "-m", "0644", runner.commands[1][3], str(destination)),
        ("systemctl", "daemon-reload"),
        ("systemctl", "restart", "orca_auto-runtime@alice.target"),
    ]
    captured = capsys.readouterr().out
    assert f"installed: {destination}" in captured
    assert "enabled: orca_auto-runtime@alice.target" in captured


def test_apply_systemd_install_plan_keeps_new_units_when_command_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _single_unit_plan(
        tmp_path,
        commands=(
            ("systemctl", "daemon-reload"),
            ("systemctl", "restart", "orca_auto-runtime@alice.target"),
        ),
        enabled_unit="orca_auto-runtime@alice.target",
    )
    plan.unit_dir.mkdir()
    destination = plan.units[0].destination
    destination.write_text("[Unit]\nDescription=Old\n", encoding="utf-8")
    runner = _FakeSudoSystemd(
        plan.unit_dir,
        failures={("systemctl", "restart", "orca_auto-runtime@alice.target"): [5]},
    )

    assert cli_systemd_apply.apply_systemd_install_plan(plan, run=runner) == 1

    # There is deliberately no rollback: the new unit files stay in place and
    # the operator is told to rerun the installer after fixing the failure.
    assert destination.read_text(encoding="utf-8") == plan.units[0].content
    assert not destination.with_name(destination.name + ".tmp").exists()
    captured = capsys.readouterr()
    assert "`systemctl restart orca_auto-runtime@alice.target` (exit status 5)" in captured.err
    assert "rerun `orca_auto systemd install`" in captured.err
    assert "enabled:" not in captured.out


def test_apply_systemd_install_plan_maps_failed_readiness_check_to_exit_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unit = "orca_auto-runtime@alice.target"
    plan = _single_unit_plan(
        tmp_path,
        commands=(("systemctl", "daemon-reload"), ("systemctl", "is-active", "--quiet", unit)),
        enabled_unit=unit,
    )
    runner = _FakeSudoSystemd(plan.unit_dir)

    assert cli_systemd_apply.apply_systemd_install_plan(plan, run=runner) == 1

    captured = capsys.readouterr()
    assert f"error: `systemctl is-active --quiet {unit}` (exit status 3) failed" in captured.err
    assert "enabled:" not in captured.out


def test_apply_systemd_install_plan_reports_missing_command_after_writing_units(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _single_unit_plan(
        tmp_path,
        commands=(("systemctl", "daemon-reload"),),
        enabled_unit="orca_auto-runtime@alice.target",
    )

    def missing_command(
        argv: list[str],
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del argv, check
        raise FileNotFoundError("systemctl executable is missing")

    assert cli_systemd_apply.apply_systemd_install_plan(plan, run=missing_command) == 1

    destination = plan.units[0].destination
    assert destination.read_text(encoding="utf-8") == plan.units[0].content
    captured = capsys.readouterr()
    assert "systemd install command failed after unit files were updated" in captured.err
    assert "systemctl executable is missing" in captured.err
    assert "rerun `orca_auto systemd install`" in captured.err
    assert "enabled:" not in captured.out


def test_run_command_uses_shared_systemd_argv_and_display(
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands: list[tuple[str, ...]] = []

    def fake_run(
        argv: tuple[str, ...],
        check: bool = False,
    ) -> subprocess.CompletedProcess[tuple[str, ...]]:
        del check
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    command = ("systemctl", "daemon-reload")

    assert cli_systemd_units.run_command(command, use_sudo=True, run=fake_run) == 0

    assert commands == [("sudo", "systemctl", "daemon-reload")]
    assert capsys.readouterr().out == (f"$ {systemd_plan.format_command(command, use_sudo=True)}\n")


def test_cmd_service_status_returns_failure_when_any_unit_failed(capsys: Any) -> None:
    statuses = (
        cli_systemd_units.ServiceUnitStatus(
            label="runtime",
            unit="orca_auto-runtime@alice.target",
            active="failed",
            enabled="enabled",
        ),
    )

    result = cli_systemd_status.cmd_service_status(
        Namespace(target_user="alice"),
        deps=cli_systemd_status.ServiceStatusDeps(
            collect_service_status=lambda target_user, run: statuses,
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
            which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
            collect_worker_staleness=lambda statuses, run=None: (None, ()),
        ),
    )

    assert result == 1
    assert "failed" in capsys.readouterr().out


@pytest.mark.parametrize("unhealthy_label", ["runtime", "engines", "worker"])
@pytest.mark.parametrize("unhealthy_state", ["inactive", "not-found", "error: dbus down"])
def test_cmd_service_status_full_mode_rejects_any_non_active_required_unit(
    unhealthy_label: str,
    unhealthy_state: str,
) -> None:
    installed_units = (
        ("runtime", "orca_auto-runtime@alice.target", "enabled"),
        ("engines", "orca_auto-engine-workers@alice.target", "disabled"),
        ("worker", "orca_auto-queue-worker@alice.service", "disabled"),
    )

    def _statuses(unhealthy: str | None) -> tuple[cli_systemd_units.ServiceUnitStatus, ...]:
        return tuple(
            cli_systemd_units.ServiceUnitStatus(
                label=label,
                unit=unit,
                active=unhealthy_state if label == unhealthy else "active",
                enabled=enabled,
            )
            for label, unit, enabled in installed_units
        )

    def _exit_code(statuses: tuple[cli_systemd_units.ServiceUnitStatus, ...]) -> int:
        return cli_systemd_status.cmd_service_status(
            Namespace(target_user="alice", json=True),
            deps=cli_systemd_status.ServiceStatusDeps(
                collect_service_status=lambda target_user, run: statuses,
                run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0),
                which=lambda name: "/bin/systemctl" if name == "systemctl" else None,
                collect_worker_staleness=lambda statuses, run=None: (None, ()),
            ),
        )

    # Baseline first: the healthy full-mode unit set must pass, so the rejection
    # below is caused by the unhealthy required unit rather than by a status
    # tuple that no longer matches the installed units.
    assert _exit_code(_statuses(None)) == 0
    assert _exit_code(_statuses(unhealthy_label)) == 1


def test_no_repo_plan_uses_packaged_templates_and_the_running_virtualenv(tmp_path: Path) -> None:
    _repo, config = _make_repo(tmp_path)
    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=None,
        config=config,
        unit_dir=tmp_path / "units",
        no_enable=True,
        no_start=True,
        no_sudo=True,
    )
    units = {unit.name: unit.content for unit in plan.units}
    worker = units["orca_auto-queue-worker@.service"]
    assert plan.repo == Path(sys.prefix).resolve()
    assert f"WorkingDirectory={Path(sys.prefix).resolve()}\n" in worker
    assert f"ExecStart={sys.executable} -I -m orca_auto.cli queue worker\n" in worker
    assert f"Environment=ORCA_AUTO_CONFIG={config}\n" in worker
    assert f"ReadWritePaths={_repo / 'orca_runs'}\n" in worker
    assert set(units) == {
        "orca_auto-runtime@.target",
        "orca_auto-engine-workers@.target",
        "orca_auto-queue-worker@.service",
    }
    # Exercise the rendered interpreter safely; do not start a worker or systemd.
    completed = subprocess.run(
        [sys.executable, "-I", "-m", "orca_auto.cli", "--version"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stdout.startswith("orca_auto ")
    assert not (tmp_path / "units").exists()


def test_no_repo_plan_rejects_non_virtualenv_before_reading_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(systemd_plan.sys, "prefix", sys.base_prefix)
    monkeypatch.setattr(
        systemd_plan,
        "_read_unit_template",
        lambda *_args: pytest.fail("unisolated interpreter must be refused before rendering"),
    )
    with pytest.raises(ValueError, match="isolated virtual environment"):
        systemd_plan.build_systemd_install_plan(
            target_user="alice",
            repo=None,
            unit_dir=tmp_path / "units",
        )
    assert not (tmp_path / "units").exists()


def test_no_repo_install_applies_packaged_units_with_isolated_systemctl(
    tmp_path: Path,
) -> None:
    _repo, config = _make_repo(tmp_path)
    unit_dir = tmp_path / "units"
    plan = systemd_plan.build_systemd_install_plan(
        target_user="alice",
        repo=None,
        config=config,
        unit_dir=unit_dir,
        no_enable=True,
        no_start=True,
        no_sudo=True,
    )
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "systemctl"
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    assert cli_systemd_apply.apply_systemd_install_plan(plan, run=fake_systemctl) == 0

    assert set(path.name for path in unit_dir.iterdir()) == {
        "orca_auto-runtime@.target",
        "orca_auto-engine-workers@.target",
        "orca_auto-queue-worker@.service",
    }
    worker = (unit_dir / "orca_auto-queue-worker@.service").read_text()
    assert f"ExecStart={sys.executable} -I -m orca_auto.cli queue worker" in worker
    assert calls == list(plan.commands)
