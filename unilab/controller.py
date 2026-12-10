"""Controller scheduling helpers for UniLab V1."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .contracts import get_role_contract
from .ledger import ProofLedger
from .projections import ProjectionBuilder
from .schema import ArtifactType, TaskStatus, make_id
from .templates import WORKER_EXPECTED_OUTPUTS, coerce_worker_type
from .validation import UniLabValidationError, validate_artifact
from .workers import build_worker_spawn_request, build_worker_task_instructions


def schedule_pending_task(
    *,
    ledger: ProofLedger,
    ledger_path: Path,
    out_dir: Path,
    task_id: str | None = None,
    spawn_id: str | None = None,
    task_status_id: str | None = None,
    private_worker_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a spawn request for one pending task and mark it running."""

    task = select_schedulable_task(ledger.to_dict(), task_id=task_id)
    task_payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
    resolved_task_id = str(task_payload.get("task_id") or task.get("artifact_id"))
    expected_output_path = out_dir / "worker-output" / f"{resolved_task_id}.json"
    task_artifact_ref = out_dir / "artifacts" / f"{resolved_task_id}.json"
    spawn_request_path = out_dir / "spawn-requests" / f"{resolved_task_id}.json"
    instructions_path = out_dir / "worker-tasks" / resolved_task_id / "instructions.md"

    spawn_request = build_worker_spawn_request(
        task_artifact=task,
        ledger_ref=str(ledger_path),
        expected_output_path=str(expected_output_path),
        task_artifact_ref=str(task_artifact_ref),
        spawn_id=spawn_id,
    )
    if private_worker_context:
        spawn_request["private_worker_context"] = private_worker_context
    ledger_data = ledger.to_dict()
    resolved_dependency_output_refs = _resolved_dependency_output_refs(
        ledger_data=ledger_data,
        task_payload=task_payload,
    )
    spawn_request["resolved_dependency_output_refs"] = resolved_dependency_output_refs
    spawn_request["resolved_input_refs"] = list(
        dict.fromkeys([*spawn_request.get("input_refs", []), *resolved_dependency_output_refs])
    )
    status = TaskStatus(
        task_id=resolved_task_id,
        status="running",
        reason="Controller scheduled this task as a Codex subagent spawn request.",
        output_refs=[spawn_request_path.relative_to(out_dir).as_posix()],
        status_id=task_status_id or make_id("task-status-"),
    ).artifact().to_dict()
    ledger.append(status)
    ledger.write_json(ledger_path)
    worker_instructions = build_worker_task_instructions(spawn_request)

    return {
        "task": task,
        "task_status": status,
        "spawn_request": spawn_request,
        "worker_instructions": worker_instructions,
        "task_artifact_path": str(task_artifact_ref),
        "spawn_request_path": str(spawn_request_path),
        "instructions_path": str(instructions_path),
        "expected_output_path": str(expected_output_path),
    }


def _resolved_dependency_output_refs(
    *,
    ledger_data: dict[str, Any],
    task_payload: dict[str, Any],
) -> list[str]:
    dependency_ids = {
        str(item)
        for item in [
            *task_payload.get("depends_on", []),
            *task_payload.get("input_refs", []),
        ]
        if str(item)
    }
    output_refs: list[str] = []
    for task in ProjectionBuilder().build(ledger_data).tasks:
        task_id = str(task.get("task_id") or task.get("artifact_id") or "")
        if task_id not in dependency_ids or task.get("status") != "completed":
            continue
        refs = task.get("output_refs", [])
        if not isinstance(refs, list):
            continue
        output_refs.extend(str(ref) for ref in refs if str(ref))
    return list(dict.fromkeys(output_refs))


def select_schedulable_task(ledger_data: dict[str, Any], task_id: str | None = None) -> dict[str, Any]:
    """Select one pending task from the ProjectionBuilder task queue."""

    tasks = ProjectionBuilder().build(ledger_data).task_queue
    if task_id is None:
        if not tasks:
            raise UniLabValidationError("no pending UniLab task artifacts found")
        return tasks[0]
    for task in tasks:
        payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        if task.get("artifact_id") == task_id or payload.get("task_id") == task_id:
            return task
    raise UniLabValidationError(f"pending UniLab task not found: {task_id}")


def append_worker_output(
    *,
    ledger: ProofLedger,
    task_id: str,
    output_artifact: dict[str, Any],
    task_status_id: str | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    """Append one worker output artifact and a task_status event."""

    result = append_worker_outputs(
        ledger=ledger,
        task_id=task_id,
        output_artifacts=[output_artifact],
        task_status_id=task_status_id,
        status=status,
    )
    return {
        "task": result["task"],
        "output_artifact": result["output_artifacts"][0],
        "task_status": result["task_status"],
    }


def append_worker_outputs(
    *,
    ledger: ProofLedger,
    task_id: str,
    output_artifacts: list[dict[str, Any]],
    task_status_id: str | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    """Append one or more worker output artifacts and one task_status event."""

    if not output_artifacts:
        raise UniLabValidationError("worker output append requires at least one artifact")
    ledger_data = ledger.to_dict()
    task = find_task_by_id(ledger_data, task_id)
    known_artifact_ids = _artifact_ids(ledger_data) | {str(artifact.get("artifact_id") or "") for artifact in output_artifacts}
    lkb_evidence_ids = _lkb_evidence_ids(ledger_data) | {
        str(artifact.get("artifact_id") or "")
        for artifact in output_artifacts
        if _is_lkb_evidence_artifact(artifact)
    }
    for output_artifact in output_artifacts:
        validate_worker_output_for_task(
            task_artifact=task,
            output_artifact=output_artifact,
            known_artifact_ids=known_artifact_ids,
            lkb_evidence_ids=lkb_evidence_ids,
        )
    appended_outputs = [ledger.append(output_artifact) for output_artifact in output_artifacts]
    output_refs = [str(output["artifact_id"]) for output in appended_outputs]
    task_status = TaskStatus(
        task_id=task_id,
        status=status,
        reason=f"Controller accepted worker output artifact(s): {', '.join(output_refs)}.",
        output_refs=output_refs,
        status_id=task_status_id or make_id("task-status-"),
    ).artifact().to_dict()
    ledger.append(task_status)
    return {
        "task": task,
        "output_artifacts": appended_outputs,
        "task_status": task_status,
    }


def append_scheduled_worker_outputs(
    *,
    ledger: ProofLedger,
    spawn_request: dict[str, Any],
    output_artifacts: list[dict[str, Any]],
    task_status_id: str | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    """Validate one scheduled spawn request before appending worker artifacts."""

    task_id = str(spawn_request.get("task_id") or "")
    if not task_id:
        raise UniLabValidationError("scheduled worker output requires spawn_request.task_id")
    ledger_data = ledger.to_dict()
    task = find_task_by_id(ledger_data, task_id)
    validate_spawn_request_for_task(task_artifact=task, spawn_request=spawn_request)
    _require_running_task(ledger_data, task_id)
    return append_worker_outputs(
        ledger=ledger,
        task_id=task_id,
        output_artifacts=output_artifacts,
        task_status_id=task_status_id,
        status=status,
    )


def build_worker_handoff(
    *,
    ledger: ProofLedger,
    spawn_request: dict[str, Any],
    spawn_request_path: str | None = None,
    instructions_path: str | None = None,
) -> dict[str, Any]:
    """Validate one scheduled worker request and describe its bounded handoff."""

    task_id = str(spawn_request.get("task_id") or "")
    if not task_id:
        raise UniLabValidationError("worker handoff requires spawn_request.task_id")
    ledger_data = ledger.to_dict()
    task = find_task_by_id(ledger_data, task_id)
    validate_spawn_request_for_task(task_artifact=task, spawn_request=spawn_request)
    _require_running_task(ledger_data, task_id)
    return {
        "request_type": "unilab_single_worker_handoff",
        "task_id": task_id,
        "worker_type": spawn_request["worker_type"],
        "skill_ref": spawn_request["skill_ref"],
        "spawn_request_path": spawn_request_path or "",
        "instructions_path": instructions_path or "",
        "expected_output_path": spawn_request["expected_output_path"],
        "expected_output_artifact_types": list(spawn_request.get("expected_output_artifact_types") or []),
        "bounded": True,
        "collects_with_controller": True,
        "notes": [
            "Invoke exactly one worker for this scheduled task.",
            "The worker writes the expected output JSON path.",
            "The Controller validates and appends returned artifacts.",
            "Do not schedule additional workers from this handoff.",
        ],
    }


def validate_spawn_request_for_task(*, task_artifact: dict[str, Any], spawn_request: dict[str, Any]) -> None:
    """Validate that a spawn request still matches its ledger task and role contract."""

    if spawn_request.get("request_type") != "codex_subagent_spawn_request":
        raise UniLabValidationError("spawn request must be a Codex subagent spawn request")
    if task_artifact.get("artifact_type") != str(ArtifactType.TASK):
        raise UniLabValidationError("spawn request validation requires a task artifact")

    task_payload = task_artifact.get("payload", {}) if isinstance(task_artifact.get("payload"), dict) else {}
    task_id = str(task_payload.get("task_id") or task_artifact.get("artifact_id") or "")
    if str(spawn_request.get("task_id") or "") != task_id:
        raise UniLabValidationError("spawn request task_id does not match task artifact")

    try:
        worker = coerce_worker_type(str(task_payload.get("assigned_worker_type") or ""))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid UniLab worker type: {task_payload.get('assigned_worker_type')}") from exc
    if str(spawn_request.get("worker_type") or "") != str(worker):
        raise UniLabValidationError("spawn request worker_type does not match task assignment")

    contract = get_role_contract(worker)
    if spawn_request.get("skill_ref") != contract.skill_ref:
        raise UniLabValidationError("spawn request skill_ref does not match role contract")

    role_contract = spawn_request.get("role_contract")
    if not isinstance(role_contract, dict):
        raise UniLabValidationError("spawn request must embed a role_contract object")
    if role_contract.get("role_id") != str(worker):
        raise UniLabValidationError("spawn request role_contract role_id does not match worker_type")
    if role_contract.get("skill_ref") != contract.skill_ref:
        raise UniLabValidationError("spawn request role_contract skill_ref does not match role contract")

    expected_outputs = list(WORKER_EXPECTED_OUTPUTS[worker])
    if list(spawn_request.get("expected_output_artifact_types") or []) != expected_outputs:
        raise UniLabValidationError("spawn request expected output types do not match worker contract")
    if list(role_contract.get("allowed_output_artifact_types") or []) != list(contract.allowed_output_artifact_types):
        raise UniLabValidationError("spawn request allowed output types do not match role contract")
    if not str(spawn_request.get("expected_output_path") or ""):
        raise UniLabValidationError("spawn request requires expected_output_path")


def _require_running_task(ledger_data: dict[str, Any], task_id: str) -> None:
    for task in ProjectionBuilder().build(ledger_data).tasks:
        if task.get("task_id") == task_id or task.get("artifact_id") == task_id:
            if task.get("status") != "running":
                raise UniLabValidationError("scheduled worker output requires task status running")
            return
    raise UniLabValidationError(f"UniLab task not found: {task_id}")


def validate_worker_output_for_task(
    *,
    task_artifact: dict[str, Any],
    output_artifact: dict[str, Any],
    known_artifact_ids: set[str] | None = None,
    lkb_evidence_ids: set[str] | None = None,
) -> None:
    validate_artifact(output_artifact)
    if task_artifact.get("artifact_type") != str(ArtifactType.TASK):
        raise UniLabValidationError("worker output validation requires a task artifact")
    task_payload = task_artifact.get("payload", {}) if isinstance(task_artifact.get("payload"), dict) else {}
    worker_type = str(task_payload.get("assigned_worker_type") or "")
    contract = get_role_contract(worker_type)
    output_type = str(output_artifact.get("artifact_type") or "")
    allowed = set(contract.allowed_output_artifact_types)
    allowed.update(contract.failure_outputs)
    allowed.update(contract.blocking_outputs)
    if output_type not in allowed:
        raise UniLabValidationError(
            f"{worker_type} cannot return {output_type}; allowed outputs: {', '.join(sorted(allowed))}"
        )
    validate_worker_output_semantics(
        worker_type=worker_type,
        task_payload=task_payload,
        output_artifact=output_artifact,
        known_artifact_ids=known_artifact_ids or set(),
        lkb_evidence_ids=lkb_evidence_ids or set(),
    )


def validate_worker_output_semantics(
    *,
    worker_type: str,
    task_payload: dict[str, Any],
    output_artifact: dict[str, Any],
    known_artifact_ids: set[str],
    lkb_evidence_ids: set[str],
) -> None:
    """Validate that collected worker artifacts carry minimal research content."""

    output_type = str(output_artifact.get("artifact_type") or "")
    payload = output_artifact.get("payload", {}) if isinstance(output_artifact.get("payload"), dict) else {}
    _validate_route_alignment(task_payload=task_payload, payload=payload, output_type=output_type)
    if output_type == str(ArtifactType.PROOF_ATTEMPT):
        _validate_proof_attempt_payload(payload, known_artifact_ids=known_artifact_ids, lkb_evidence_ids=lkb_evidence_ids)
    elif output_type == str(ArtifactType.OBJECTION):
        _validate_objection_payload(payload, worker_type=worker_type)
    elif output_type == str(ArtifactType.COUNTEREXAMPLE):
        _validate_counterexample_payload(payload, known_artifact_ids=known_artifact_ids)
    elif output_type == str(ArtifactType.VERDICT):
        _validate_verdict_payload(payload, known_artifact_ids=known_artifact_ids)
    elif output_type == str(ArtifactType.LKB_FEEDBACK_REQUEST):
        _validate_lkb_feedback_payload(payload, task_payload=task_payload)
    elif output_type == str(ArtifactType.LITERATURE_SEARCH):
        _validate_literature_search_payload(payload)


def _validate_route_alignment(*, task_payload: dict[str, Any], payload: dict[str, Any], output_type: str) -> None:
    task_route_id = str(task_payload.get("route_id") or "")
    payload_route_id = str(payload.get("route_id") or "")
    if payload_route_id and task_route_id and payload_route_id != task_route_id:
        raise UniLabValidationError(f"{output_type} route_id does not match scheduled task route")


def _validate_proof_attempt_payload(
    payload: dict[str, Any],
    *,
    known_artifact_ids: set[str],
    lkb_evidence_ids: set[str],
) -> None:
    steps = payload.get("proof_steps", [])
    diagnostics = payload.get("failure_diagnostics", [])
    status = str(payload.get("status") or "")
    if status not in {"partial", "complete", "blocked", "failed"}:
        raise UniLabValidationError(f"invalid proof_attempt status: {status}")
    if not isinstance(steps, list):
        raise UniLabValidationError("proof_attempt proof_steps must be a list")
    if not isinstance(diagnostics, list):
        raise UniLabValidationError("proof_attempt failure_diagnostics must be a list")
    if not steps and not diagnostics:
        raise UniLabValidationError("proof_attempt requires proof_steps or failure_diagnostics")
    for field in ("literature_lead_refs", "literature_next_actions"):
        if field in payload and not isinstance(payload.get(field), list):
            raise UniLabValidationError(f"proof_attempt {field} must be a list")
    _validate_known_refs(payload.get("evidence_refs", []), known_artifact_ids, "proof_attempt.evidence_refs")
    for step in steps:
        if not isinstance(step, dict):
            raise UniLabValidationError("proof_attempt proof_steps must be objects")
        for field in ("step_id", "claim", "justification"):
            if not str(step.get(field) or "").strip():
                raise UniLabValidationError(f"proof_attempt step requires {field}")
        step_refs = step.get("evidence_refs", [])
        if not isinstance(step_refs, list):
            raise UniLabValidationError("proof_attempt step evidence_refs must be a list")
        _validate_known_refs(step_refs, known_artifact_ids, "proof_attempt.proof_steps.evidence_refs")
        label = step.get("provenance_label")
        if label is not None:
            if not str(label).strip():
                raise UniLabValidationError("proof_attempt step provenance_label must be non-empty when present")
            if _normalized_provenance_label(str(label)) == "lkb_supported":
                if not step_refs:
                    raise UniLabValidationError("LKB-supported proof step requires evidence_refs")
                if not all(str(ref) in lkb_evidence_ids for ref in step_refs):
                    raise UniLabValidationError("LKB-supported proof step requires dereferenced LKB evidence refs")
    if status == "complete" and diagnostics:
        raise UniLabValidationError("complete proof_attempt must not include failure_diagnostics")
    if status == "complete":
        for step in steps:
            if _normalized_provenance_label(str(step.get("provenance_label") or "")) == "unverified":
                raise UniLabValidationError("complete proof_attempt cannot contain unverified steps")


def _validate_objection_payload(payload: dict[str, Any], *, worker_type: str) -> None:
    if not str(payload.get("target_id") or "").strip():
        raise UniLabValidationError("objection requires target_id")
    if not str(payload.get("summary") or "").strip():
        raise UniLabValidationError("objection requires summary")
    severity = str(payload.get("severity") or "")
    if severity not in {"needs_review", "blocking", "minor", "high", "medium", "low"}:
        raise UniLabValidationError(f"invalid objection severity: {severity}")
    details = payload.get("details", [])
    if details is not None and not isinstance(details, list):
        raise UniLabValidationError("objection details must be a list")
    if "literature_candidate_review" in payload:
        _validate_literature_candidate_review(payload["literature_candidate_review"])
    if worker_type == "skeptic_worker" and not details:
        raise UniLabValidationError("skeptic_worker objection requires details")


def _validate_literature_candidate_review(review: Any) -> None:
    if not isinstance(review, dict):
        raise UniLabValidationError("literature_candidate_review must be an object")
    serialized_keys = set()

    def walk(value: Any, prefix: str = "") -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                serialized_keys.add(path)
                walk(child, path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, f"{prefix}[{index}]")

    walk(review)
    forbidden = {
        "abstract",
        "abstract_text",
        "snippet",
        "snippets",
        "source_excerpt",
        "statement_excerpt",
        "proof_excerpt",
        "statement_text",
        "proof_text",
        "raw_source_text",
        "retrieval_text",
        "pdf_text",
        "paper_text",
    }
    for path in serialized_keys:
        key = path.split(".")[-1].split("[")[0]
        if key in forbidden:
            raise UniLabValidationError(f"literature candidate review is not metadata-only: {path}")
    if review.get("metadata_only") is not True:
        raise UniLabValidationError("literature_candidate_review must set metadata_only=true")
    if review.get("source_payload_included") is not False:
        raise UniLabValidationError("literature_candidate_review must not include source payload")
    outcomes = review.get("candidate_outcomes", [])
    if not isinstance(outcomes, list):
        raise UniLabValidationError("literature_candidate_review candidate_outcomes must be a list")
    allowed = {"same_claim", "variant", "background", "counterexample_lead", "noise", "needs_followup_search"}
    for outcome in outcomes:
        if not isinstance(outcome, dict):
            raise UniLabValidationError("literature_candidate_review candidate_outcomes must contain objects")
        label = str(outcome.get("review_label") or "")
        if label not in allowed:
            raise UniLabValidationError(f"invalid literature candidate review_label: {label}")


def _validate_counterexample_payload(payload: dict[str, Any], *, known_artifact_ids: set[str]) -> None:
    status = str(payload.get("status") or "")
    if status not in {"candidate", "verified", "blocked", "failed"}:
        raise UniLabValidationError(f"invalid counterexample status: {status}")
    has_candidate = bool(str(payload.get("construction_handle") or "").strip())
    has_strategy = bool(payload.get("search_strategy") or payload.get("failed_attempts"))
    if not has_candidate and not has_strategy:
        raise UniLabValidationError("counterexample output requires construction_handle, search_strategy, or failed_attempts")
    _validate_known_refs(payload.get("verification_refs", []), known_artifact_ids, "counterexample.verification_refs")
    if status == "verified":
        if not has_candidate or not str(payload.get("violates_claim") or "").strip():
            raise UniLabValidationError("verified counterexample requires construction_handle and violates_claim")
        if not payload.get("verification_refs"):
            raise UniLabValidationError("verified counterexample requires verification_refs")


def _validate_verdict_payload(payload: dict[str, Any], *, known_artifact_ids: set[str]) -> None:
    status = str(payload.get("status") or "")
    allowed = {
        "proved",
        "refuted",
        "blocked",
        "inconclusive",
        "needs_more_evidence",
        "needs_assumption_change",
        "needs_human_decision",
        "needs_fallback",
    }
    if status not in allowed:
        raise UniLabValidationError(f"invalid verdict status: {status}")
    if not str(payload.get("target_id") or "").strip():
        raise UniLabValidationError("verdict requires target_id")
    if not str(payload.get("rationale") or "").strip():
        raise UniLabValidationError("verdict requires rationale")
    required_next = payload.get("required_next_tasks", [])
    if not isinstance(required_next, list):
        raise UniLabValidationError("verdict required_next_tasks must be a list")
    if status in {"inconclusive", "needs_more_evidence", "needs_assumption_change", "needs_human_decision"} and not required_next:
        raise UniLabValidationError(f"{status} verdict requires required_next_tasks")
    for field in ("reviewed_literature_lead_refs", "literature_next_actions"):
        if field in payload and not isinstance(payload.get(field), list):
            raise UniLabValidationError(f"verdict {field} must be a list")
    _validate_known_refs(payload.get("accepted_evidence_refs", []), known_artifact_ids, "verdict.accepted_evidence_refs")
    _validate_known_refs(payload.get("rejected_evidence_refs", []), known_artifact_ids, "verdict.rejected_evidence_refs")


def _validate_lkb_feedback_payload(payload: dict[str, Any], *, task_payload: dict[str, Any]) -> None:
    policy = task_payload.get("feedback_policy", {})
    if not isinstance(policy, dict):
        policy = {}
    blocking = payload.get("blocking") is True
    if blocking and policy.get("blocking_allowed") is not True:
        raise UniLabValidationError(
            "LKB feedback must be nonblocking for this task; return asynchronous metadata feedback without "
            "blocks_task_ids or blocks_route_ids"
        )
    if blocking and not (payload.get("blocks_task_ids") or payload.get("blocks_route_ids")):
        raise UniLabValidationError("blocking LKB feedback requires an explicit blocked task or route id")


def _validate_literature_search_payload(payload: dict[str, Any]) -> None:
    if _normalized_provenance_label(str(payload.get("source_support_label") or "")) == "lkb_supported":
        raise UniLabValidationError("literature search cannot be LKB-supported")
    has_query = bool(payload.get("query_variants"))
    has_candidates = bool(payload.get("candidate_papers"))
    has_reading_leads = bool(payload.get("reading_leads"))
    has_strategy_leads = bool(payload.get("proof_strategy_leads"))
    has_variant_leads = bool(payload.get("possible_variants"))
    has_counterexample_leads = bool(payload.get("possible_counterexample_leads"))
    if not any((has_query, has_candidates, has_reading_leads, has_strategy_leads, has_variant_leads, has_counterexample_leads)):
        raise UniLabValidationError(
            "literature search requires query_variants, candidate_papers, reading_leads, proof_strategy_leads, "
            "possible_variants, or possible_counterexample_leads"
        )


def _validate_known_refs(refs: Any, known_artifact_ids: set[str], field_name: str) -> None:
    if not isinstance(refs, list):
        raise UniLabValidationError(f"{field_name} must be a list")
    unknown = sorted(str(ref) for ref in refs if str(ref) and str(ref) not in known_artifact_ids)
    if unknown:
        raise UniLabValidationError(f"{field_name} reference unknown artifact(s): {', '.join(unknown)}")


def _normalized_provenance_label(label: str) -> str:
    return label.strip().lower().replace("-", "_").replace(" ", "_")


def _artifact_ids(ledger_data: dict[str, Any]) -> set[str]:
    artifacts = ledger_data.get("artifacts", [])
    if not isinstance(artifacts, list):
        return set()
    return {str(artifact.get("artifact_id") or "") for artifact in artifacts if isinstance(artifact, dict)}


def _lkb_evidence_ids(ledger_data: dict[str, Any]) -> set[str]:
    artifacts = ledger_data.get("artifacts", [])
    if not isinstance(artifacts, list):
        return set()
    return {str(artifact.get("artifact_id") or "") for artifact in artifacts if _is_lkb_evidence_artifact(artifact)}


def _is_lkb_evidence_artifact(artifact: dict[str, Any]) -> bool:
    payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
    return (
        artifact.get("artifact_type") == str(ArtifactType.EVIDENCE)
        and payload.get("kind") in {"lkb_statement", "lkb_proof"}
        and payload.get("dereferenced") is True
        and payload.get("provenance_label") == "LKB-supported"
    )


def find_task_by_id(ledger_data: dict[str, Any], task_id: str) -> dict[str, Any]:
    artifacts = ledger_data.get("artifacts", [])
    if not isinstance(artifacts, list):
        artifacts = []
    for artifact in artifacts:
        if artifact.get("artifact_type") != str(ArtifactType.TASK):
            continue
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        if artifact.get("artifact_id") == task_id or payload.get("task_id") == task_id:
            return artifact
    raise UniLabValidationError(f"UniLab task not found: {task_id}")
