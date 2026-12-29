from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

from orca_auto.core.queue.generation import is_visible_generation_name


def _lexical_absolute(path: str | Path, *, label: str) -> Path:
    text = str(path).strip()
    if not text:
        raise ValueError(f"{label} must not be empty")
    try:
        return Path(os.path.abspath(Path(text).expanduser()))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Could not safely normalize {label}: {text!r}") from exc


def _resolved(path: Path, *, label: str) -> Path:
    existing_prefix = path
    while True:
        try:
            existing_prefix.lstat()
        except FileNotFoundError:
            parent = existing_prefix.parent
            if parent == existing_prefix:
                break
            existing_prefix = parent
            continue
        except OSError as exc:
            raise ValueError(f"Could not safely inspect {label}: {path}") from exc
        try:
            existing_prefix.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Could not safely resolve {label}: {path}") from exc
        break

    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Could not safely resolve {label}: {path}") from exc


def _relative_if_inside(path: Path, root: Path) -> Path | None:
    try:
        return path.relative_to(root)
    except ValueError:
        return None


def relative_reaches_reserved_generation(root: Path, relative: Path | None) -> bool:
    """True when a path crosses a reserved execution-generation component."""
    del root
    return relative is not None and any(is_visible_generation_name(part) for part in relative.parts)


def should_exclude_from_production_runs_scan(
    path: str | Path,
    runs_root: str | Path,
) -> bool:
    """Fail-closed production scan filter for unsafe or reserved-generation paths."""

    try:
        lexical_root = _lexical_absolute(runs_root, label="runs_root")
        lexical_path = _lexical_absolute(path, label="path")
        lexical_relative = _relative_if_inside(lexical_path, lexical_root)
        if relative_reaches_reserved_generation(lexical_root, lexical_relative):
            return True
        resolved_root = _resolved(lexical_root, label="runs_root")
        resolved_path = _resolved(lexical_path, label="path")
        resolved_relative = _relative_if_inside(resolved_path, resolved_root)
        # A path that is lexically under runs_root but resolves outside it is
        # escaping through a symlink; fail closed rather than scan it as a
        # production artifact.
        if lexical_relative is not None and resolved_relative is None:
            return True
        return relative_reaches_reserved_generation(resolved_root, resolved_relative)
    except ValueError:
        return True


def _iter_job_artifacts(directory: Path, filename: str) -> Iterator[Path]:
    # Keep pathlib's pattern semantics for callers using a glob. Production
    # scans request a literal filename and can prune before descending.
    if any(char in filename for char in "*?["):
        yield from directory.rglob(filename)
        return
    # Keep rglob's discovery order for runs with equal start times. Python
    # 3.12+ checks sibling directories before descending into their children.
    if sys.version_info >= (3, 12):
        yield from directory.glob(filename)
        for parent, subdirs, _ in directory.walk():
            subdirs[:] = [name for name in subdirs if not is_visible_generation_name(name)]
            for name in subdirs:
                yield from (parent / name).glob(filename)
            if sys.version_info >= (3, 13):
                # The glob stack now visits the last sibling's children first.
                subdirs.reverse()
        return

    for parent, subdirs, files in os.walk(directory, topdown=True, followlinks=False):
        subdirs[:] = [name for name in subdirs if not is_visible_generation_name(name)]
        if filename in files or filename in subdirs:
            yield Path(parent) / filename


def iter_production_runs_artifacts(
    runs_root: str | Path,
    filename: str,
) -> Iterator[Path]:
    """Yield named artifacts while pruning reserved execution-generation subtrees.

    Top-level symlink directories are not traversed.  Matching symlink files
    are passed through the fail-closed path filter before they can be opened by
    a caller.
    """

    if Path(filename).name != filename or filename in {"", ".", ".."}:
        raise ValueError(f"artifact filename must be one path segment: {filename!r}")

    root = _lexical_absolute(runs_root, label="runs_root")
    try:
        if not root.is_dir():
            return
        root_artifact = root / filename
        if (root_artifact.exists() or root_artifact.is_symlink()) and not (
            should_exclude_from_production_runs_scan(root_artifact, root)
        ):
            yield root_artifact
        children = tuple(root.iterdir())
    except OSError:
        return

    for child in children:
        try:
            if is_visible_generation_name(child.name) or child.is_symlink() or not child.is_dir():
                continue
            for artifact in _iter_job_artifacts(child, filename):
                if should_exclude_from_production_runs_scan(artifact, root):
                    continue
                yield artifact
        except OSError:
            continue


__all__ = [
    "iter_production_runs_artifacts",
    "relative_reaches_reserved_generation",
    "should_exclude_from_production_runs_scan",
]
