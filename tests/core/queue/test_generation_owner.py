from __future__ import annotations

from pathlib import Path

import pytest

from orca_auto.core.queue import generation_owner


@pytest.mark.parametrize(
    "namespace",
    ["x" * 81, "contains spaces", "../escape", " leading", "trailing "],
)
def test_snapshot_namespace_rejects_lossy_path_normalization(
    tmp_path: Path,
    namespace: str,
) -> None:
    with pytest.raises(ValueError, match="safe path segment"):
        generation_owner.canonical_input_snapshot_namespace(namespace)


def test_cleanup_refuses_replaced_nested_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generation = tmp_path / "gen"
    nested = generation / "nested"
    nested.mkdir(parents=True)
    (nested / "data").write_text("old")
    job_stat, gen_stat = tmp_path.stat(), generation.stat()
    job_identity = (job_stat.st_dev, job_stat.st_ino)
    generation_identity = (gen_stat.st_dev, gen_stat.st_ino)
    token = "owner-token-0123456789"
    generation_owner.bind_direct_generation_owner(
        tmp_path,
        namespace="gen",
        expected_job_identity=job_identity,
        expected_generation_identity=generation_identity,
        owner_token=token,
    )

    unlink = generation_owner.os.unlink

    def replace_after_unlink(name: str, *, dir_fd: int) -> None:
        unlink(name, dir_fd=dir_fd)
        nested.rename(tmp_path / "old")
        nested.mkdir()

    monkeypatch.setattr(generation_owner.os, "unlink", replace_after_unlink)
    with pytest.raises(ValueError, match="component identity changed"):
        generation_owner.cleanup_unowned_direct_generation_directory(
            tmp_path,
            namespace="gen",
            label="test",
            expected_job_identity=job_identity,
            expected_generation_identity=generation_identity,
            expected_owner_token=token,
        )
    assert nested.is_dir()
