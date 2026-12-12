"""``orca_auto run-dir``: pin the target directory and submit it through one inode."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orca_auto.cli_handlers import CommandConfigError, _configure_orca_logging, command_config_path
from orca_auto.core.config.files import YAML_CONFIG_LOAD_EXCEPTIONS
from orca_auto.core.paths.validation import has_edge_whitespace
from orca_auto.orca.config import load_config
from orca_auto.orca.run_dir_guard import (
    PinnedPublication,
    _pinned_run_dir_target,
    _RunDirPublicationContract,
    _RunDirTargetChangedError,
    validate_production_run_dir_target,
)
from orca_auto.terminal import emit_error, emit_json


def _require_orca_input(target: Path) -> None:
    if not any(candidate.is_file() for candidate in target.glob("*.inp")):
        raise ValueError("Could not infer run-dir target type: expected an ORCA *.inp file.")


def _require_plain_target(target: str) -> None:
    if not target.strip():
        raise ValueError("run-dir requires a target directory path")
    if has_edge_whitespace(target):
        raise ValueError(f"run-dir target has leading or trailing whitespace: {target!r}")


def cmd_run_dir(args: Any) -> int:
    json_output = bool(getattr(args, "json", False))
    raw_target = str(getattr(args, "path", None) or "")
    try:
        _require_plain_target(raw_target)
    except ValueError as exc:
        emit_error(exc, json_output=json_output)
        return 1
    try:
        # Keep the caller-visible directory entry as a lexical absolute path.
        # Resolving it would erase the namespace identity that must remain bound
        # to the fd-backed inode for the whole synchronous publication.
        namespace_target = Path(raw_target).expanduser().absolute()
        config_path = command_config_path(args)
        cfg = load_config(config_path)
        runs_root = cfg.runtime.allowed_root
    except CommandConfigError as exc:
        emit_error(exc, hint=exc.hint, json_output=json_output)
        return 1
    except YAML_CONFIG_LOAD_EXCEPTIONS as exc:
        emit_error(exc, json_output=json_output)
        return 1

    try:
        # Open first, then check, classify, and synchronously submit through the
        # same fd-backed inode. Namespace replacement cannot swap in a reserved target.
        with _pinned_run_dir_target(raw_target) as pinned_target:
            try:
                # A symlink or "." can still lead to a spaced name, and the
                # queue would strip that name onto another directory.
                _require_plain_target(str(pinned_target.resolve()))
                if runs_root:
                    validate_production_run_dir_target(raw_target, runs_root)
                    validate_production_run_dir_target(pinned_target, runs_root)
                _require_orca_input(pinned_target)
                pinned_stat = pinned_target.stat()
                publication_contract = _RunDirPublicationContract(
                    pinned_target=pinned_target,
                    namespace_target=namespace_target,
                    runs_root=runs_root,
                    expected_identity=(pinned_stat.st_dev, pinned_stat.st_ino),
                )
                publication_contract("central dispatch")
            except ValueError as exc:
                emit_error(exc, json_output=json_output)
                return 1

            publication = PinnedPublication(
                publication_contract,
                pinned_target=pinned_target,
            )
            from orca_auto.orca.commands.run_inp import cmd_run_inp

            _configure_orca_logging(args)
            args.config = config_path
            # With --log-file the submission logger writes nowhere the operator
            # looks; the terminal error line (and the JSON error document) must
            # not depend on how logging was configured.
            return int(
                cmd_run_inp(
                    args,
                    cfg=cfg,
                    publication=publication,
                    report_error=lambda message: emit_error(message, json_output=json_output),
                    emit_json=emit_json,
                )
            )
    except _RunDirTargetChangedError as exc:
        emit_error(exc, json_output=json_output)
        return 1
