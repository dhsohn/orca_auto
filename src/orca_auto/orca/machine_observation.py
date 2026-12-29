"""Every field of a generation's ``machine.json`` and where it comes from.

:func:`build_machine_observation` assembles the factory v1 envelope and its
``chemistry/results-bundle`` payload from the normalized job state and the
generation's files:

- ``contract``, ``producer`` (with the package version), ``operation.kind``,
  ``lineage`` and the payload's contract, ``result_kind`` and ``engine`` are
  constants of this module.
- ``operation.id`` is the job ID, else the run ID.
- ``lifecycle`` maps the run status through :func:`machine_lifecycle`; its
  failure code comes from the final reason.
- ``artifacts`` holds one receipt (:func:`artifact_receipt`) per file: the
  selected input, the last ORCA output, the published HTML report and SI block,
  and ``execution_provenance.json``, each with its role and media type from
  :data:`ARTIFACT_ROLES`.
- ``delivery`` and ``handoff`` follow from the lifecycle and whether every
  required receipt is available.
- ``payload.data.summary`` and ``results`` are :func:`report_result_fields`.

``report/publication.py`` writes these bytes once and keeps a terminal
observation immutable; ``tests/contracts/report_verifier.py`` re-derives them.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from orca_auto import __version__
from orca_auto.core.artifacts import EXECUTION_PROVENANCE_FILE, RUN_REPORT_JSON_FILE
from orca_auto.core.statuses import STATUS_PENDING, STATUS_QUEUED
from orca_auto.core.utils import copy_dict_or_empty as _dict
from orca_auto.core.utils import normalize_text
from orca_auto.core.utils.persistence import file_signature

from .completion_rules import completion_mode, geometry_scope
from .out_analyzer import analyze_output
from .route_rules import route_facts
from .state_reading import normalized_text
from .statuses import ACTIVE_RUN_STATUS_VALUES, AnalyzerStatus, RunStatus

MACHINE_CONTRACT_NAME = "factory/machine-observation"
MACHINE_CONTRACT_VERSION = 1
RESULTS_PAYLOAD_CONTRACT_NAME = "chemistry/results-bundle"
RESULTS_PAYLOAD_CONTRACT_VERSION = 1
PRODUCER_NAME = "orca_auto"
OPERATION_KIND = "chemistry/orca-run"
RESULT_KIND = "engine-run"
ENGINE_NAME = "orca"
EXECUTION_PROVENANCE_ARTIFACT_ID = "execution-provenance"
# Role and media type of each receipt, by artifact ID.
ARTIFACT_ROLES: dict[str, tuple[str, str]] = {
    "input": ("source", "text/plain"),
    "orca-output": ("log", "text/plain"),
    "human-report": ("human-report", "text/html"),
    "supporting-information": ("supporting-information", "text/markdown"),
    EXECUTION_PROVENANCE_ARTIFACT_ID: ("supporting-information", "application/json"),
}

# Outcome of one optional report (HTML, SI) in one publication. Fixed and
# content-free: the exception itself stays in the log. Published under
# ``results.report_generation`` only when some optional report failed.
OPTIONAL_REPORT_ARTIFACT_IDS = ("human-report", "supporting-information")
REPORT_PRODUCED = "produced"
REPORT_NOT_APPLICABLE = "not-applicable"
REPORT_GENERATION_FAILED = "generation-failed"
_REPORT_OUTCOMES = frozenset({REPORT_PRODUCED, REPORT_NOT_APPLICABLE, REPORT_GENERATION_FAILED})

_CODE_TOKEN_RE = re.compile(r"[^a-z0-9._-]+")
_MAX_CODE_LENGTH = 200
_CODE_HASH_LENGTH = 16
_HASH_CHUNK_BYTES = 1024 * 1024


def machine_code(namespace: str, value: object, *, fallback: str) -> str:
    token = _CODE_TOKEN_RE.sub("-", str(value or "").strip().lower()).strip("-._")
    token = token or fallback
    code = f"{namespace}/{token}"
    if len(code) <= _MAX_CODE_LENGTH:
        return code
    suffix = f"-{hashlib.sha256(code.encode('utf-8')).hexdigest()[:_CODE_HASH_LENGTH]}"
    token_limit = _MAX_CODE_LENGTH - len(namespace) - 1 - len(suffix)
    readable = token[:token_limit].rstrip("-._")
    return f"{namespace}/{readable}{suffix}"


def machine_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(
            dict(payload),
            ensure_ascii=True,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


class ReceiptDigest:
    """One artifact receipt's ``bytes`` and ``byte_sha256``, accumulated over chunks.

    artifact_receipt fills one in while writing a receipt. Contract tests
    calculate receipts independently so a writer defect cannot validate itself.
    """

    def __init__(self) -> None:
        self._digest = hashlib.sha256()
        self._size = 0

    @property
    def size(self) -> int:
        return self._size

    def update(self, chunk: bytes) -> None:
        self._digest.update(chunk)
        self._size += len(chunk)

    def consume(self, stream: IO[bytes]) -> None:
        """Accumulate everything left in one already-open binary stream."""
        while chunk := stream.read(_HASH_CHUNK_BYTES):
            self.update(chunk)

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def _unavailable_receipt(
    *, required: bool, role: str, media_type: str, status: str
) -> dict[str, Any]:
    return {
        "status": status,
        "required": bool(required),
        "role": role,
        "path": None,
        "media_type": media_type,
        "bytes": None,
        "byte_sha256": None,
    }


def artifact_receipt(
    package_root: Path,
    candidate: Path | None,
    *,
    required: bool,
    role: str,
    media_type: str,
) -> dict[str, Any]:
    if candidate is None:
        return _unavailable_receipt(
            required=required,
            role=role,
            media_type=media_type,
            status="missing",
        )
    try:
        root = package_root.resolve(strict=True)
        raw_candidate = candidate if candidate.is_absolute() else root / candidate
        before = raw_candidate.lstat()
        resolved = raw_candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
        if raw_candidate != resolved or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError
        content = ReceiptDigest()
        with resolved.open("rb") as stream:
            content.consume(stream)
        after = resolved.stat()
        if file_signature(before) != file_signature(after) or content.size != before.st_size:
            raise ValueError
    except FileNotFoundError:
        return _unavailable_receipt(
            required=required,
            role=role,
            media_type=media_type,
            status="missing",
        )
    except (OSError, ValueError):
        return _unavailable_receipt(
            required=required,
            role=role,
            media_type=media_type,
            status="invalid",
        )
    return {
        "status": "available",
        "required": bool(required),
        "role": role,
        "path": relative.as_posix(),
        "media_type": media_type,
        "bytes": content.size,
        "byte_sha256": content.hexdigest(),
    }


@dataclass(frozen=True)
class ArtifactResult:
    """One optional report's outcome in one publication.

    ``REPORT_PRODUCED`` carries the published ``path``; ``REPORT_NOT_APPLICABLE``
    (the job type has no such report) and ``REPORT_GENERATION_FAILED`` (it has
    one that could not be rendered or written) carry none, so the two absences
    stay distinct. The exception itself stays in the log.
    """

    artifact_id: str
    outcome: str
    path: Path | None = None

    def __post_init__(self) -> None:
        if self.artifact_id not in OPTIONAL_REPORT_ARTIFACT_IDS:
            raise ValueError(f"not an optional report artifact: {self.artifact_id!r}")
        if self.outcome not in _REPORT_OUTCOMES:
            raise ValueError(f"not a report outcome: {self.outcome!r}")
        if (self.path is not None) != (self.outcome == REPORT_PRODUCED):
            raise ValueError("only a produced report carries a path")

    @classmethod
    def produced(cls, artifact_id: str, path: Path) -> ArtifactResult:
        return cls(artifact_id, REPORT_PRODUCED, path)

    @classmethod
    def not_applicable(cls, artifact_id: str) -> ArtifactResult:
        return cls(artifact_id, REPORT_NOT_APPLICABLE)

    @classmethod
    def failed(cls, artifact_id: str) -> ArtifactResult:
        return cls(artifact_id, REPORT_GENERATION_FAILED)


def _report_generation_results(reports: Sequence[ArtifactResult]) -> dict[str, str] | None:
    """The published ``report_generation`` map: only after a failure, only fixed values."""
    outcomes = {report.artifact_id: report.outcome for report in reports}
    if REPORT_GENERATION_FAILED not in outcomes.values():
        return None
    return dict(sorted(outcomes.items()))


def required_delivery_complete(artifacts: Mapping[str, Mapping[str, Any]]) -> bool:
    return all(
        receipt.get("status") == "available"
        for receipt in artifacts.values()
        if bool(receipt.get("required"))
    )


def report_json_path(generation_dir: Path) -> Path:
    return generation_dir / RUN_REPORT_JSON_FILE


def machine_lifecycle(status: str) -> tuple[str, str]:
    """Map a run/queue status to the report ``(phase, outcome)`` pair."""

    normalized = status.strip().lower()
    if normalized in {RunStatus.CREATED.value, STATUS_PENDING, STATUS_QUEUED}:
        return "queued", "pending"
    if normalized in ACTIVE_RUN_STATUS_VALUES:
        return "running", "pending"
    if normalized == RunStatus.COMPLETED.value:
        return "finished", "succeeded"
    if normalized == RunStatus.CANCELLED.value:
        return "finished", "cancelled"
    if normalized == RunStatus.FAILED.value:
        return "finished", "failed"
    return "finished", "uncertain"


def report_result_fields(
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ``summary`` and ``results`` of the results bundle, from the normalized job state."""
    status = _dict(payload.get("status"))
    engine = _dict(payload.get("engine_payload"))
    final = _dict(engine.get("final_result"))
    attempts = engine.get("attempts")
    common = {
        "reason": normalize_text(final.get("reason") or status.get("reason") or ""),
        "analyzer_status": normalize_text(final.get("analyzer_status") or ""),
        "attempt_count": len(attempts) if isinstance(attempts, list) else 0,
    }
    summary = {"status": normalize_text(status.get("state") or ""), **common}
    results = {
        "run_id": normalize_text(engine.get("run_id") or ""),
        **common,
        "resumed": bool(final.get("resumed", False)),
        "skipped_execution": bool(final.get("skipped_execution", False)),
        "runner_error": normalize_text(final.get("runner_error") or ""),
    }
    if _dict(engine.get("execution_provenance")).get("source_inputs"):
        results["execution_provenance_artifact"] = EXECUTION_PROVENANCE_ARTIFACT_ID
    return summary, results


def _scientific_results(
    generation_dir: Path,
    artifacts: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Facts from the same receipted input/output used for execution and reporting.

    Missing measurements remain null. Execution success and stationary-point
    characterization are separate: an Opt without Freq proves no minimum.
    """
    data: dict[str, Any] = {
        "status": "unknown",
        "reason": "evidence_unavailable",
        "energy_hartree": None,
        "scf_converged": None,
        "optimization_converged": None,
        "frequencies_available": False,
        "imaginary_frequency_count": None,
        "geometry_scope": None,
        "stationary_point": "unverified",
        "output_artifact": None,
        "evidence_lines": {},
    }
    inp, out = artifacts.get("input", {}), artifacts.get("orca-output", {})
    if inp.get("status") != "available" or out.get("status") != "available":
        return data
    inp_path = generation_dir / str(inp["path"])
    out_path = generation_dir / str(out["path"])
    try:
        raw_input = inp_path.read_bytes()
        if (
            len(raw_input) != inp["bytes"]
            or hashlib.sha256(raw_input).hexdigest() != inp["byte_sha256"]
        ):
            return data
        route = route_facts(
            inp_path, lines=raw_input.decode("utf-8", errors="replace").splitlines()
        )
        if not route.route_lines:
            return data
        output_digest = ReceiptDigest()
        analysis = analyze_output(
            out_path, completion_mode(route), byte_observer=output_digest.update
        )
        if output_digest.size != out["bytes"] or output_digest.hexdigest() != out["byte_sha256"]:
            return data
    except OSError:
        return data
    markers = analysis.markers
    if analysis.status == AnalyzerStatus.COMPLETED:
        status = "verified"
    elif analysis.status == AnalyzerStatus.INCOMPLETE:
        status = "unknown"
    else:
        status = "failed"

    scope = geometry_scope(route)
    frequency_available = markers["final_frequency_section"]
    imaginary = markers["imaginary_frequency_count"] if frequency_available else None
    stationary = "unverified"
    if status == "verified" and frequency_available:
        if scope == "full" and imaginary == 0:
            stationary = "minimum"
        elif scope == "transition_state" and imaginary == 1:
            stationary = "first_order_saddle"
    data.update(
        status=status,
        reason=analysis.reason,
        energy_hartree=markers["energy_hartree"],
        scf_converged=markers["scf_converged"],
        optimization_converged=markers["last_opt_converged"],
        frequencies_available=frequency_available,
        imaginary_frequency_count=imaginary,
        geometry_scope=scope,
        stationary_point=stationary,
        output_artifact="orca-output",
        evidence_lines={
            "energy": markers["energy_line"],
            "scf": markers["scf_line"],
            "optimization": markers["optimization_line"],
        },
    )
    return data


def _artifact_receipts(
    generation_dir: Path,
    *,
    primary_path: str,
    last_out_path: str,
    output_required: bool,
    reports: Sequence[ArtifactResult],
    provenance_required: bool,
) -> dict[str, dict[str, Any]]:
    """Collect receipts using the run outcome before scientific verification."""
    artifacts: dict[str, dict[str, Any]] = {}

    def add(artifact_id: str, path: Path | None, *, required: bool) -> None:
        # Missing required paths still need a receipt to block delivery.
        if path is None and not required:
            return
        role, media_type = ARTIFACT_ROLES[artifact_id]
        artifacts[artifact_id] = artifact_receipt(
            generation_dir, path, required=required, role=role, media_type=media_type
        )

    add("input", Path(primary_path) if primary_path else None, required=True)
    add("orca-output", Path(last_out_path) if last_out_path else None, required=output_required)
    for report in reports:
        add(report.artifact_id, report.path, required=False)
    if provenance_required:
        add(
            EXECUTION_PROVENANCE_ARTIFACT_ID,
            generation_dir / EXECUTION_PROVENANCE_FILE,
            required=True,
        )
    return artifacts


def build_machine_observation(
    generation_dir: Path,
    report_payload: Mapping[str, Any],
    *,
    reports: Sequence[ArtifactResult] = (),
) -> dict[str, Any]:
    """The ``machine.json`` document of the generation at ``generation_dir``.

    ``report_payload`` is the normalized job state; ``reports`` are the
    optional reports' results of this publication (:class:`ArtifactResult`).
    A produced report gets a receipt; a failed report has none and is named in
    ``results.report_generation`` instead. Optional reports never affect
    delivery or handoff.
    """
    job = _dict(report_payload.get("job"))
    input_payload = _dict(report_payload.get("input"))
    engine_payload = _dict(report_payload.get("engine_payload"))
    final_result = _dict(engine_payload.get("final_result"))
    summary, result_details = report_result_fields(report_payload)
    status = summary["status"]
    reason = summary["reason"]
    phase, outcome = machine_lifecycle(status)
    operation_id = normalized_text(job.get("id")) or normalized_text(engine_payload.get("run_id"))

    artifacts = _artifact_receipts(
        generation_dir,
        primary_path=normalized_text(input_payload.get("primary_path")),
        last_out_path=normalized_text(final_result.get("last_out_path")),
        output_required=outcome == "succeeded",
        reports=reports,
        provenance_required=bool(result_details.get("execution_provenance_artifact")),
    )
    science = _scientific_results(generation_dir, artifacts)
    if outcome != "succeeded" and science["status"] == "verified":
        science["status"] = "unknown"
        science["reason"] = reason or "operation_not_succeeded"
        science["stationary_point"] = "unverified"
    result_details["science"] = science
    generation_outcomes = _report_generation_results(reports)
    if generation_outcomes is not None:
        result_details["report_generation"] = generation_outcomes
    if outcome == "succeeded" and science["status"] != "verified":
        outcome = "uncertain" if science["status"] == "unknown" else "failed"
        reason = str(science["reason"])
    complete = required_delivery_complete(artifacts)
    if phase != "finished":
        handoff_status = "pending"
        delivery_status = "pending"
        handoff_codes: list[str] = []
        delivery_codes: list[str] = []
    else:
        delivery_status = "complete" if complete else "incomplete"
        delivery_codes = [] if complete else ["orca_auto/required_artifact_unavailable"]
        if outcome == "succeeded" and complete:
            handoff_status = "ready"
            handoff_codes = []
        else:
            handoff_status = "blocked"
            handoff_codes = [
                machine_code(
                    PRODUCER_NAME,
                    reason if outcome != "succeeded" else "required_artifact_unavailable",
                    fallback="operation_not_ready",
                )
            ]
    lifecycle_codes = (
        []
        if outcome in {"pending", "succeeded"}
        else [machine_code(PRODUCER_NAME, reason or outcome, fallback="operation_failed")]
    )
    return {
        "contract": {"name": MACHINE_CONTRACT_NAME, "version": MACHINE_CONTRACT_VERSION},
        "producer": {"name": PRODUCER_NAME, "version": __version__},
        "operation": {"id": operation_id, "kind": OPERATION_KIND},
        "lifecycle": {"phase": phase, "outcome": outcome, "codes": lifecycle_codes},
        "handoff": {"status": handoff_status, "codes": handoff_codes},
        "delivery": {"status": delivery_status, "codes": delivery_codes},
        "artifacts": artifacts,
        "lineage": {"trace_id": None, "upstream": []},
        "payload": {
            "contract": {
                "name": RESULTS_PAYLOAD_CONTRACT_NAME,
                "version": RESULTS_PAYLOAD_CONTRACT_VERSION,
            },
            "data": {
                "result_kind": RESULT_KIND,
                "engine": ENGINE_NAME,
                "summary": summary,
                "results": result_details,
                "artifact_refs": sorted(artifacts),
            },
        },
    }


__all__ = [
    "ARTIFACT_ROLES",
    "ArtifactResult",
    "ENGINE_NAME",
    "EXECUTION_PROVENANCE_ARTIFACT_ID",
    "MACHINE_CONTRACT_NAME",
    "MACHINE_CONTRACT_VERSION",
    "OPERATION_KIND",
    "OPTIONAL_REPORT_ARTIFACT_IDS",
    "PRODUCER_NAME",
    "REPORT_GENERATION_FAILED",
    "REPORT_NOT_APPLICABLE",
    "REPORT_PRODUCED",
    "RESULTS_PAYLOAD_CONTRACT_NAME",
    "RESULTS_PAYLOAD_CONTRACT_VERSION",
    "RESULT_KIND",
    "ReceiptDigest",
    "artifact_receipt",
    "build_machine_observation",
    "machine_code",
    "machine_json_bytes",
    "machine_lifecycle",
    "report_json_path",
    "report_result_fields",
    "required_delivery_complete",
]
