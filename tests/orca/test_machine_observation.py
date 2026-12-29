from __future__ import annotations

import os
from pathlib import Path
from typing import IO

import pytest

from orca_auto.orca.machine_observation import ReceiptDigest, artifact_receipt, machine_code


def test_machine_code_caps_long_dynamic_reasons_without_losing_identity() -> None:
    first = machine_code("orca_auto", "A" * 500, fallback="operation_failed")
    second = machine_code("orca_auto", "B" * 500, fallback="operation_failed")

    assert len(first) == 200
    assert first.startswith("orca_auto/aaaa")
    assert first == machine_code("orca_auto", "A" * 500, fallback="operation_failed")
    assert first != second


def test_receipt_rejects_replacement_with_same_size_and_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "result"
    output.write_bytes(b"old")
    staged = tmp_path / "replacement"
    staged.write_bytes(b"new")
    stamp = output.stat().st_mtime_ns
    os.utime(staged, ns=(stamp, stamp))
    consume = ReceiptDigest.consume

    def replace_after_read(digest: ReceiptDigest, stream: IO[bytes]) -> None:
        consume(digest, stream)
        staged.replace(output)

    monkeypatch.setattr(ReceiptDigest, "consume", replace_after_read)
    receipt = artifact_receipt(
        tmp_path, output, required=True, role="output", media_type="text/plain"
    )

    assert output.read_bytes() == b"new"
    assert receipt["status"] == "invalid"
    assert receipt["byte_sha256"] is None
    assert receipt["bytes"] is None
