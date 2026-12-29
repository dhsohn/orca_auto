from __future__ import annotations

import os
from pathlib import Path
from typing import IO

import pytest

from orca_auto.core.artifacts import EXECUTION_PROVENANCE_FILE
from orca_auto.orca import machine_observation
from orca_auto.orca.machine_observation import (
    ArtifactResult,
    ReceiptDigest,
    artifact_receipt,
    build_machine_observation,
    machine_code,
)
from tests.orca_output_helpers import sp_out_text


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


@pytest.mark.parametrize(
    ("state", "output", "required", "delivery"),
    [
        ("completed", "", True, "incomplete"),
        ("completed", "absent.out", True, "incomplete"),
        ("failed", "", None, "complete"),
        ("failed", "absent.out", False, "complete"),
        ("cancelled", "absent.out", False, "complete"),
        ("running", "", None, "pending"),
    ],
)
def test_output_required_by_original_run_state(
    tmp_path: Path, state: str, output: str, required: bool | None, delivery: str
) -> None:
    (tmp_path / "job.inp").write_text("! SP", encoding="utf-8")
    payload = {
        "status": {"state": state},
        "input": {"primary_path": "job.inp"},
        "engine_payload": {"final_result": {"last_out_path": output}},
    }
    document = build_machine_observation(tmp_path, payload)
    artifacts = document["artifacts"]
    assert artifacts["input"]["required"] is True
    if required is None:
        assert "orca-output" not in artifacts
    else:
        assert artifacts["orca-output"]["required"] is required
        assert artifacts["orca-output"]["status"] == "missing"
    assert document["delivery"]["status"] == delivery
    if state == "completed":
        assert document["lifecycle"]["outcome"] == "uncertain"


@pytest.mark.parametrize("provenance_present", [True, False])
def test_provenance_and_optional_report_receipts(tmp_path: Path, provenance_present: bool) -> None:
    (tmp_path / "job.inp").write_text("! SP", encoding="utf-8")
    (tmp_path / "report.html").write_text("report", encoding="utf-8")
    if provenance_present:
        (tmp_path / EXECUTION_PROVENANCE_FILE).write_text("{}", encoding="utf-8")
    payload = {
        "status": {"state": "failed"},
        "input": {"primary_path": "job.inp"},
        "engine_payload": {"execution_provenance": {"source_inputs": ["job.inp"]}},
    }
    reports = [
        ArtifactResult.failed("supporting-information"),
        ArtifactResult.produced("human-report", Path("report.html")),
    ]
    document = build_machine_observation(tmp_path, payload, reports=reports)
    artifacts = document["artifacts"]
    assert list(artifacts) == ["input", "human-report", "execution-provenance"]
    assert artifacts["human-report"]["required"] is False
    assert artifacts["execution-provenance"]["required"] is True
    assert document["delivery"]["status"] == ("complete" if provenance_present else "incomplete")
    data = document["payload"]["data"]
    assert data["artifact_refs"] == sorted(artifacts)
    assert data["results"]["report_generation"] == {
        "human-report": "produced",
        "supporting-information": "generation-failed",
    }


@pytest.mark.parametrize(
    ("kind", "expected_status"),
    [
        ("unspecified", "missing"),
        ("absent", "missing"),
        ("directory", "invalid"),
        ("symlink", "invalid"),
        ("hardlink", "invalid"),
    ],
)
def test_unavailable_receipt_omits_file_details(
    tmp_path: Path, kind: str, expected_status: str
) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"content")
    path = tmp_path / "artifact"
    if kind == "symlink":
        path.symlink_to(source)
    elif kind == "hardlink":
        path.hardlink_to(source)
    elif kind == "directory":
        path.mkdir()

    assert artifact_receipt(
        tmp_path,
        None if kind == "unspecified" else path,
        required=False,
        role="log",
        media_type="text/plain",
    ) == {
        "status": expected_status,
        "required": False,
        "role": "log",
        "path": None,
        "media_type": "text/plain",
        "bytes": None,
        "byte_sha256": None,
    }


@pytest.mark.parametrize("missing_provenance", [False, True])
@pytest.mark.parametrize(
    ("state", "reason", "outcome", "blocked_code"),
    [
        ("pending", "", "pending", ""),
        ("running", "", "pending", ""),
        ("completed", "normal_termination", "succeeded", ""),
        ("failed", "Engine stopped", "failed", "engine-stopped"),
        ("cancelled", "", "cancelled", "operation_not_ready"),
        ("unknown", "???", "uncertain", "operation_not_ready"),
    ],
)
def test_delivery_and_handoff_when_output_is_verified(
    tmp_path: Path,
    missing_provenance: bool,
    state: str,
    reason: str,
    outcome: str,
    blocked_code: str,
) -> None:
    (tmp_path / "job.inp").write_text(
        "! wB97M-V def2-TZVPP CPCM(toluene)\n* xyz 0 1\nC 0 0 0\nH 0 0 1.1\n*\n",
        encoding="utf-8",
    )
    (tmp_path / "job.out").write_text(sp_out_text(), encoding="utf-8")
    payload = {
        "input": {"primary_path": "job.inp"},
        "status": {"state": state, "reason": reason},
        "engine_payload": {
            "final_result": {"last_out_path": "job.out"},
            "execution_provenance": {"source_inputs": ["job.inp"] if missing_provenance else []},
        },
    }

    document = build_machine_observation(tmp_path, payload)
    assert document["lifecycle"]["outcome"] == outcome
    science = document["payload"]["data"]["results"]["science"]
    if state == "completed":
        assert science["status"] == "verified"
    else:
        assert science["status"] == "unknown"
        assert science["reason"] == (reason or "operation_not_succeeded")
        assert science["stationary_point"] == "unverified"
    if outcome == "pending":
        assert document["delivery"] == {"status": "pending", "codes": []}
        assert document["handoff"] == {"status": "pending", "codes": []}
        return

    missing_code = "orca_auto/required_artifact_unavailable"
    assert document["delivery"] == {
        "status": "incomplete" if missing_provenance else "complete",
        "codes": [missing_code] if missing_provenance else [],
    }
    if blocked_code:
        assert document["handoff"] == {"status": "blocked", "codes": [f"orca_auto/{blocked_code}"]}
    elif missing_provenance:
        assert document["handoff"] == {"status": "blocked", "codes": [missing_code]}
    else:
        assert document["handoff"] == {"status": "ready", "codes": []}


@pytest.mark.parametrize(
    ("verification", "outcome"), [("unknown", "uncertain"), ("failed", "failed")]
)
def test_unverified_completion_uses_evidence_reason_even_when_delivery_is_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verification: str, outcome: str
) -> None:
    (tmp_path / "job.inp").write_bytes(b"input")
    (tmp_path / "job.out").write_bytes(b"output")
    payload = {
        "input": {"primary_path": "job.inp"},
        "status": {"state": "completed", "reason": "normal_termination"},
        "engine_payload": {"final_result": {"last_out_path": "job.out"}},
    }
    monkeypatch.setattr(
        machine_observation,
        "_scientific_results",
        lambda *_: {"status": verification, "reason": "evidence_problem"},
    )

    document = build_machine_observation(tmp_path, payload)
    codes = ["orca_auto/evidence_problem"]
    assert document["lifecycle"] == {"phase": "finished", "outcome": outcome, "codes": codes}
    assert document["handoff"] == {"status": "blocked", "codes": codes}
    assert document["delivery"] == {"status": "complete", "codes": []}
    assert document["payload"]["data"]["summary"]["reason"] == "normal_termination"
