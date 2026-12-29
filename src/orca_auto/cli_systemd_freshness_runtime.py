"""Worker freshness for prepared runtimes: process build pin versus installed pin.

A managed worker imports from a sealed runtime bundle and publishes that
bundle's build id at exec time. Its verdict never consults Git: the process is
fresh when its recorded build matches the bundle it imports from and the pin
the installed unit currently declares. Installing a unit and daemon-reloading
does not replace the running process, so a valid old bundle still reports a
pending cutover.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from orca_auto.cli_systemd_evidence import (
    WorkerImportEvidence,
    WorkerVerdict,
    environment_values,
    process_identity_race_detail,
    refuse_environment_overrides,
    strict_unit_property,
)
from orca_auto.core.runtime_bundle import (
    PROCESS_RUNTIME_BUILD_ENV,
    runtime_root_for_import_source,
    verify_runtime_bundle,
)

_RUNTIME_ERRORS = (OSError, ValueError, RuntimeError)


def judge_runtime_worker(
    *,
    label: str,
    unit: str,
    pid: int,
    evidence: WorkerImportEvidence,
    run: Callable[..., subprocess.CompletedProcess[Any]],
    read_process_file: Callable[[str], bytes],
) -> WorkerVerdict:
    """Judge one worker that imports from no checkout.

    A prepared runtime is verified against its manifest and the build id the
    process published. An unmanaged installed wheel has nothing to compare, so
    it is reported as ``uncompared`` rather than turned into an undetermined
    deployment; in a mixed deployment the git-backed workers are still judged.
    """
    base_row: dict[str, Any] = {"label": label, "unit": unit, "pid": pid}
    import_source = evidence.import_source
    try:
        runtime_root = runtime_root_for_import_source(import_source)
        if runtime_root is not None:
            manifest = verify_runtime_bundle(runtime_root)
            if manifest["build_id"] != evidence.runtime_build_id:
                raise ValueError("worker runtime build evidence is missing or mismatched")
            detail = process_identity_race_detail(
                unit,
                pid=pid,
                process_start_ticks=evidence.process_start_ticks,
                run=run,
                read_process_file=read_process_file,
            )
            if detail:
                raise ValueError(detail)
            return WorkerVerdict(
                "worker",
                {
                    **base_row,
                    "import_source": str(import_source),
                    "source_root": str(runtime_root),
                    "process_start_ticks": evidence.process_start_ticks,
                    "runtime_build_id": manifest["build_id"],
                    "runtime_version": manifest["identity"]["version"],
                },
            )
        if evidence.runtime_build_id:
            raise ValueError("managed worker has no prepared runtime manifest")
    except _RUNTIME_ERRORS as exc:
        return WorkerVerdict(
            "undetermined",
            {
                **base_row,
                "import_source": str(import_source),
                "detail": f"cannot verify worker runtime: {exc}",
            },
        )
    return WorkerVerdict(
        "uncompared",
        {
            **base_row,
            "source_root": str(import_source.parent),
            "import_source": str(import_source),
            "process_start_ticks": evidence.process_start_ticks,
            "reason": "installed_distribution",
        },
    )


def _installed_runtime_pin(
    unit: str,
    *,
    run: Callable[..., subprocess.CompletedProcess[Any]],
) -> tuple[str, Path] | None:
    """Read the installed build and root, rechecking both after bundle verification."""
    environment = strict_unit_property(unit, "Environment", run=run)
    values = environment_values(environment, PROCESS_RUNTIME_BUILD_ENV, unit=unit)
    if not values:
        return None
    if len(values) != 1 or not values[0]:
        raise ValueError("installed unit runtime build is missing or ambiguous")
    refuse_environment_overrides(unit, run=run)
    directory = strict_unit_property(unit, "WorkingDirectory", run=run)
    root = Path(directory)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("installed unit runtime root must be an absolute resolved path")
    manifest = verify_runtime_bundle(root)
    if manifest["build_id"] != values[0]:
        raise ValueError("installed unit pin differs from its prepared runtime")
    # Any change to Environment, not only to the pin, voids the reading.
    if (
        strict_unit_property(unit, "Environment", run=run) != environment
        or strict_unit_property(unit, "WorkingDirectory", run=run) != directory
    ):
        raise ValueError("installed unit runtime changed during freshness inspection")
    return values[0], root


def judge_installed_runtime(
    verdict: WorkerVerdict,
    *,
    run: Callable[..., subprocess.CompletedProcess[Any]],
    read_process_file: Callable[[str], bytes],
) -> WorkerVerdict:
    """Compare process-bound source evidence with the currently installed pin.

    A unit without a runtime pin (an editable install) leaves the verdict as
    it was. A pinned unit turns a worker that runs another build or root into
    ``stale``, including the first switch from editable code.
    """
    if verdict.kind == "undetermined":
        return verdict
    row = verdict.row
    unit = row["unit"]
    try:
        pin = _installed_runtime_pin(unit, run=run)
        if pin is None:
            if row.get("runtime_build_id"):
                raise ValueError("installed unit has no pinned runtime build")
            return verdict
        build_id, root = pin
        detail = process_identity_race_detail(
            unit,
            pid=row["pid"],
            process_start_ticks=row["process_start_ticks"],
            run=run,
            read_process_file=read_process_file,
        )
        if detail:
            raise ValueError(detail)
        stale = (
            bool(verdict.stale_explanation)
            or row.get("runtime_build_id") != build_id
            or row.get("source_root") != str(root)
        )
        return WorkerVerdict(
            "worker",
            {**row, "expected_runtime_build_id": build_id, "expected_runtime_root": str(root)},
            stale_explanation=(
                f"{unit} (pid {row['pid']}) runs "
                f"{row.get('runtime_build_id') or row.get('source_root', 'another source')}; "
                f"installed unit requires runtime {build_id} in {root}"
                if stale
                else ""
            ),
        )
    except _RUNTIME_ERRORS as exc:
        return WorkerVerdict(
            "undetermined", {**row, "detail": f"cannot verify installed runtime: {exc}"}
        )


__all__ = ["judge_installed_runtime", "judge_runtime_worker"]
