from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_UNC_RE = re.compile(r"^\\\\")
_WSL_WINDOWS_MOUNT_RE = re.compile(r"^/mnt/[a-zA-Z](/|$)")

ExecutableErrorMessage = str | Callable[[Path], str]


def is_rejected_windows_path(path_text: str) -> bool:
    text = str(path_text).strip()
    return bool(
        _WINDOWS_DRIVE_RE.match(text)
        or _WINDOWS_UNC_RE.match(text)
        or _WSL_WINDOWS_MOUNT_RE.match(text)
    )


def has_edge_whitespace(path_text: str) -> bool:
    """Whether a path component starts or ends with whitespace, so stripping could rename it."""

    return any(part != part.strip() for part in path_text.split("/"))


def validated_absolute_linux_path_text(path_text: str, *, field_name: str) -> str:
    """Reject Windows-style and non-absolute paths before resolution."""

    if is_rejected_windows_path(path_text):
        raise ValueError(f"{field_name} must be a Linux path (Windows paths are not supported).")
    if not Path(path_text).is_absolute():
        raise ValueError(f"{field_name} must be an absolute Linux path.")
    try:
        resolved = str(Path(path_text).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        raise ValueError(f"{field_name} must resolve to a valid absolute Linux path.") from None
    if is_rejected_windows_path(resolved):
        raise ValueError(f"{field_name} must resolve to a Linux path outside Windows mounts.")
    return resolved


def _executable_error_message(message: ExecutableErrorMessage, path: Path) -> str:
    if callable(message):
        return message(path)
    return message


def validate_executable_file(
    path_value: str | Path,
    *,
    missing_message: ExecutableErrorMessage,
    not_file_message: ExecutableErrorMessage,
    not_executable_message: ExecutableErrorMessage,
    access_fn: Callable[[str, int], bool] = os.access,
) -> Path:
    path = Path(path_value).expanduser().resolve()
    if not path.exists():
        raise ValueError(_executable_error_message(missing_message, path))
    if not path.is_file():
        raise ValueError(_executable_error_message(not_file_message, path))
    if not access_fn(str(path), os.X_OK):
        raise ValueError(_executable_error_message(not_executable_message, path))
    return path


def validate_configured_executable_path(
    path_value: str | Path,
    *,
    label: str,
    display_name: str,
    access_fn: Callable[[str, int], bool] = os.access,
) -> Path:
    text = str(path_value).strip()
    if not text:
        raise ValueError(f"{label} is required.")
    if is_rejected_windows_path(text):
        raise ValueError(f"{label} must be a Linux path (Windows paths are not supported).")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        raise ValueError(f"{label} must be an absolute Linux path.")
    if text.lower().endswith(".exe"):
        raise ValueError(
            f"{label} must point to a Linux {display_name} binary, not a Windows executable."
        )
    try:
        candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError(f"{label} must resolve to a valid Linux {display_name} binary.") from None
    missing_error = (
        f"{label} not found. Verify the path points to an existing {display_name} binary."
    )
    not_file_error = f"{label} is not a file."
    not_executable_error = f"{label} is not executable."
    expected_validation_errors = {
        missing_error,
        not_file_error,
        not_executable_error,
    }
    try:
        resolved = validate_executable_file(
            candidate,
            missing_message=missing_error,
            not_file_message=not_file_error,
            not_executable_message=not_executable_error,
            access_fn=access_fn,
        )
    except ValueError as exc:
        if str(exc) in expected_validation_errors:
            raise
        raise ValueError(f"{label} must resolve to a valid Linux {display_name} binary.") from None
    except (OSError, RuntimeError):
        raise ValueError(f"{label} must resolve to a valid Linux {display_name} binary.") from None
    resolved_text = str(resolved)
    if is_rejected_windows_path(resolved_text):
        raise ValueError(f"{label} must resolve to a Linux path outside Windows mounts.")
    if resolved_text.lower().endswith(".exe"):
        raise ValueError(
            f"{label} must resolve to a Linux {display_name} binary, not a Windows executable."
        )
    return resolved


def is_subpath(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False
