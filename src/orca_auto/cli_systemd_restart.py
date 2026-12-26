"""``orca_auto service restart``: restart the selected target in an idle window.

Every refusal and every failed ``sudo``/``systemctl`` step exits 1 with an
``error:`` line; raw tool exit codes are never passed through.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any

from orca_auto import cli_systemd_units, systemd_plan
from orca_auto.cli_systemd_restart_guard import guard_service_restart
from orca_auto.terminal import emit_error


def _restart_unit_for_user(
    target_user: str,
    *,
    run: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> str:
    units_by_role = dict(cli_systemd_units.service_units_for_user(target_user))
    required_unit = units_by_role["engines"]
    if cli_systemd_units.unit_load_state(required_unit, run=run) == "not-found":
        raise ValueError(
            "required systemd units are not installed: "
            f"{required_unit}. Rerun the installer for this checkout: "
            f"orca_auto systemd install --user {target_user} --repo <repo>"
        )

    def enabled_state(label: str) -> str | None:
        return cli_systemd_units.query_systemctl("is-enabled", units_by_role[label], run=run)

    mode = cli_systemd_units.select_service_mode(
        enabled_state=enabled_state,
        runtime_active=lambda: (
            cli_systemd_units.query_systemctl("is-active", units_by_role["runtime"], run=run)
            == "active"
        ),
    )
    return units_by_role["runtime"] if mode == "full" else required_unit


@dataclass(frozen=True)
class _RestartStep:
    title: str
    command: tuple[str, ...]


def _restart_steps(unit: str, worker_unit: str) -> tuple[_RestartStep, ...]:
    """Use the same ordered commands for sudo policy checks and the guarded restart."""
    return (
        _RestartStep(
            f"Resetting service failure state for {worker_unit}",
            ("systemctl", "reset-failed", worker_unit),
        ),
        _RestartStep(f"Restarting {unit}", ("systemctl", "restart", unit)),
        # Restarting a target leaves its already-running ORCA worker on the old runtime.
        _RestartStep(f"Restarting {worker_unit}", ("systemctl", "restart", worker_unit)),
    )


def _authenticate_restart(
    steps: tuple[_RestartStep, ...],
    *,
    run: Callable[..., subprocess.CompletedProcess[Any]],
) -> None:
    """Authenticate before taking the admission lock, honoring scoped NOPASSWD rules."""
    try:
        for step in steps:
            listed = run(
                ["sudo", "-n", "-l", "--", *step.command],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if listed.returncode == 0:
                continue
            # Prompt at most once. Each mutation still has to succeed with sudo -n.
            rc = run(["sudo", "-v"], check=False).returncode
            if rc != 0:
                raise ValueError(f"sudo authentication failed (exit status {rc})")
            return
    except OSError as exc:
        raise ValueError(f"sudo authentication failed: {exc}") from exc


@dataclass(frozen=True)
class ServiceRestartDeps:
    """Optional overrides for service-restart system effects."""

    run: Callable[..., subprocess.CompletedProcess[Any]] | None = None
    which: Callable[[str], str | None] | None = None
    is_root: Callable[[], bool] | None = None
    default_service_user: Callable[[], str] | None = None
    restart_unit_for_user: Callable[..., str] | None = None
    restart_guard: Callable[..., AbstractContextManager[None]] | None = None


def cmd_service_restart(args: argparse.Namespace, *, deps: ServiceRestartDeps | None = None) -> int:
    deps = deps or ServiceRestartDeps()
    which = deps.which or shutil.which
    run = deps.run or subprocess.run
    is_root = deps.is_root or systemd_plan.running_as_root
    restart_unit_for_user = deps.restart_unit_for_user or _restart_unit_for_user

    if not cli_systemd_units.systemctl_available(which=which):
        emit_error("systemctl is not available in this environment")
        return 1
    use_sudo = not is_root()
    if use_sudo and which("sudo") is None:
        emit_error("sudo is required to restart system services; rerun as root")
        return 1

    target_user = cli_systemd_units.service_target_user(
        args, default_user=deps.default_service_user
    )
    try:
        unit = restart_unit_for_user(target_user, run=run)
        worker_unit = dict(cli_systemd_units.service_units_for_user(target_user))["worker"]
        steps = _restart_steps(unit, worker_unit)
        if use_sudo:
            _authenticate_restart(steps, run=run)
    except ValueError as exc:
        emit_error(exc)
        return 1

    force = bool(getattr(args, "force", False))
    if force:
        print("WARNING: --force can interrupt running calculations and consume recovery attempts.")
    guard = (
        nullcontext()
        if force
        else (deps.restart_guard or guard_service_restart)(worker_unit, run=run)
    )
    mutation_started = False
    try:
        with guard:
            mutation_started = True
            failed = _restart_selected_units(steps, use_sudo=use_sudo, run=run)
            if failed is None:
                return 0
            emit_error(f"{failed} failed. Some services may have changed; check service status.")
            return 1
    except (OSError, ValueError) as exc:
        detail = str(exc).rstrip(". ")
        if mutation_started:
            emit_error(
                f"Restart failed: {detail}. Some services may have changed; check service status."
            )
        else:
            emit_error(
                f"Restart refused: {detail}. No services were changed. "
                "Wait for an idle window and check the installed service configuration. "
                "Use orca_auto service restart --force only to accept possible calculation interruption."
            )
        return 1


def _restart_selected_units(
    steps: tuple[_RestartStep, ...],
    *,
    use_sudo: bool,
    run: Callable[..., subprocess.CompletedProcess[Any]],
) -> str | None:
    """Run the restart steps in order; return the first failed step's description."""

    def mutation_run(argv: tuple[str, ...], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if use_sudo and argv[0] == "sudo":
            return run(["sudo", "-n", *argv[1:]], **kwargs)
        return run(argv, **kwargs)

    for step in steps:
        print(step.title)
        rc = cli_systemd_units.run_command(step.command, use_sudo=use_sudo, run=mutation_run)
        if rc != 0:
            return f"`{' '.join(step.command)}` (exit status {rc})"

    print("Restart requested successfully.")
    print("Check status with: orca_auto service status")
    return None


__all__ = ["ServiceRestartDeps", "cmd_service_restart"]
