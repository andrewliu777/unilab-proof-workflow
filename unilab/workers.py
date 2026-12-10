"""UniLab worker task package helpers.

This module builds Codex-native subagent spawn requests from ledger tasks. It
does not execute workers and does not reuse AP-3 role names as architecture.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

from .contracts import build_spawn_contract_payload, get_role_contract
from .projections import ProjectionBuilder
from .schema import ArtifactType, ProvenanceLabel, make_id, to_plain
from .templates import WORKER_EXPECTED_OUTPUTS, WorkerType, build_artifact_template, coerce_worker_type
from .validation import UniLabValidationError


FORBIDDEN_ACTIONS = [
    "mutate_lkb",
    "write_raw_source_text",
    "write_private_vault_content",
    "claim_formal_verification_without_checker",
    "change_ledger_except_by_returning_artifacts",
    "invent_routes_when_not_strategy",
    "issue_verdict_when_not_referee",
]


STOP_CONDITIONS = [
    "expected_artifact_created",
    "fatal_gap_identified",
    "definition_or_assumption_blocker_identified",
    "safety_boundary_would_be_violated",
]

FIRST_OUTPUT_RULE = (
    "Draft-First Output Rule: after reading the minimum assigned inputs, first "
    "construct a real contract-valid artifact that records the current result, "
    "including a useful blocked or negative result when necessary. Refine that "
    "same artifact during the bounded pass. Host fallback is reserved for "
    "execution, safety, contract, or input-access failure."
)


def first_output_rule_for_worker(worker: WorkerType | str) -> str:
    resolved = coerce_worker_type(str(worker))
    if resolved == WorkerType.PROOF_WORKER:
        return (
            "Draft-First Output Rule: after reading the spawn request and the minimum relevant ledger slice, "
            "first construct a contract-valid partial or blocked proof_attempt. Include at least one proof step, "
            "required lemmas, and failure diagnostics. Then refine that same artifact during the bounded pass and "
            "return it as pure JSON for host persistence. Use fallback_output_artifacts only for safety, contract, "
            "or input-access blockers."
        )
    if resolved == WorkerType.REFEREE:
        return (
            "Draft-First Output Rule: after reading the spawn request and the submitted worker artifacts, "
            "first construct a contract-valid non-accepting verdict with rationale, blocking issues, and required "
            "next tasks. Then refine that same artifact during the bounded pass and return it as pure JSON for "
            "host persistence. Use fallback_output_artifacts only for safety, contract, or input-access blockers."
        )
    output_guidance = {
        WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER: (
            "Return dereferenced evidence when available, otherwise a non-fallback metadata-only "
            "lkb_feedback_request that identifies the exact missing local input."
        ),
        WorkerType.DEFINITION_ASSUMPTION_AUDITOR: (
            "Return a substantive objection with concrete definitions, quantifiers, scope, assumptions checked, "
            "and any proposed assumption changes as diagnostic payload fields."
        ),
        WorkerType.COUNTEREXAMPLE_WORKER: (
            "Return a substantive counterexample search artifact with a candidate construction or explicit "
            "search strategy and failed attempts."
        ),
        WorkerType.SKEPTIC_WORKER: (
            "Return a substantive objection targeting exact proof steps, assumptions, or evidence use."
        ),
        WorkerType.LITERATURE_SEARCH_WORKER: (
            "Return a substantive metadata-only search plan/result or candidate-review objection."
        ),
    }
    return f"{FIRST_OUTPUT_RULE} {output_guidance.get(resolved, '')}".strip()


def pending_task_artifacts(ledger_data: dict[str, Any]) -> list[dict[str, Any]]:
    return ProjectionBuilder().build(ledger_data).task_queue


def find_task_artifact(ledger_data: dict[str, Any], task_id: str | None = None) -> dict[str, Any]:
    tasks = pending_task_artifacts(ledger_data)
    if task_id is None:
        if not tasks:
            raise UniLabValidationError("no pending UniLab task artifacts found")
        return tasks[0]
    for task in tasks:
        if task.get("artifact_id") == task_id or task.get("payload", {}).get("task_id") == task_id:
            return task
    raise UniLabValidationError(f"pending UniLab task not found: {task_id}")


@dataclass
class WorkerSpawnRequest:
    spawn_id: str = field(default_factory=lambda: make_id("spawn-"))
    architecture: str = "UniLab"
    request_type: str = "codex_subagent_spawn_request"
    task_id: str = ""
    route_id: str = ""
    worker_type: str = ""
    owner: str = ""
    skill_ref: str = ""
    ledger_ref: str = ""
    task_artifact_ref: str | None = None
    task_artifact: dict[str, Any] = field(default_factory=dict)
    input_refs: list[str] = field(default_factory=list)
    expected_output_artifact_types: list[str] = field(default_factory=list)
    expected_output_path: str = ""
    preferred_output_delivery: str = "agent_response_json"
    supported_output_delivery: list[str] = field(
        default_factory=lambda: ["agent_response_json", "shared_file_json"]
    )
    prompt_contract: str = ""
    role_contract: dict[str, Any] = field(default_factory=dict)
    fallback_output_artifacts: list[dict[str, Any]] = field(default_factory=list)
    fallback_output_templates: list[dict[str, Any]] = field(default_factory=list)
    instructions: list[str] = field(default_factory=list)
    forbidden_actions: list[str] = field(default_factory=list)
    stop_conditions: list[str] = field(default_factory=list)
    status: str = "planned"

    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)


def build_worker_spawn_request(
    *,
    task_artifact: dict[str, Any],
    ledger_ref: str,
    expected_output_path: str,
    task_artifact_ref: str | None = None,
    spawn_id: str | None = None,
) -> dict[str, Any]:
    if task_artifact.get("artifact_type") != str(ArtifactType.TASK):
        raise UniLabValidationError("worker spawn request requires a task artifact")
    payload = task_artifact.get("payload")
    if not isinstance(payload, dict):
        raise UniLabValidationError("task artifact payload must be an object")
    if payload.get("status") != "pending":
        raise UniLabValidationError("worker spawn request requires a pending task")

    try:
        worker = coerce_worker_type(str(payload.get("assigned_worker_type")))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid UniLab worker type: {payload.get('assigned_worker_type')}") from exc
    expected_outputs = list(WORKER_EXPECTED_OUTPUTS[worker])
    declared_outputs = list(payload.get("expected_outputs") or expected_outputs)
    if declared_outputs != expected_outputs:
        raise UniLabValidationError(
            f"task expected_outputs do not match worker type {worker}: {declared_outputs}"
        )
    task_id = str(payload.get("task_id") or task_artifact.get("artifact_id"))
    route_id = str(payload.get("route_id") or "")
    contract = get_role_contract(worker)
    fallback_artifacts = build_fallback_output_artifacts(
        worker=worker,
        task_id=task_id,
        route_id=route_id,
        target_claim_id=_first_input_ref(payload),
    )

    request = WorkerSpawnRequest(
        spawn_id=spawn_id or make_id("spawn-"),
        task_id=task_id,
        route_id=route_id,
        worker_type=str(worker),
        owner=str(payload.get("owner") or ""),
        skill_ref=contract.skill_ref or "",
        ledger_ref=ledger_ref,
        task_artifact_ref=task_artifact_ref,
        task_artifact=task_artifact,
        input_refs=list(payload.get("input_refs") or []),
        expected_output_artifact_types=expected_outputs,
        expected_output_path=expected_output_path,
        prompt_contract=contract.purpose,
        role_contract=build_spawn_contract_payload(worker),
        fallback_output_artifacts=fallback_artifacts,
        fallback_output_templates=_wrap_fallback_output_artifacts(fallback_artifacts),
        instructions=[
            "Read the spawn request first, then the task artifact and only the relevant ledger slice before working.",
            first_output_rule_for_worker(worker),
            "On success, return typed UniLab artifact JSON matching expected_output_artifact_types.",
            "If blocked or failed, return one of role_contract.failure_outputs or role_contract.blocking_outputs.",
            "Do not perform repo-wide exploration; this handoff is a bounded single-task output job.",
            _blocked_output_instruction(worker),
            "Use role_contract for input scope, provenance rules, failure outputs, and blocking outputs.",
            "Do not mutate the ledger directly; the controller appends validated returned artifacts.",
            "Keep source-derived material local/private and out of tracked artifact payloads.",
        ],
        forbidden_actions=list(FORBIDDEN_ACTIONS),
        stop_conditions=list(STOP_CONDITIONS),
    )
    result = request.to_dict()
    if isinstance(payload.get("research_memory_digest"), dict):
        result["research_memory_digest"] = payload["research_memory_digest"]
    if isinstance(payload.get("quality_expectations"), dict):
        result["quality_expectations"] = payload["quality_expectations"]
    return result


def _blocked_output_instruction(worker: WorkerType) -> str:
    if worker == WorkerType.PROOF_WORKER:
        return (
            "When mathematically blocked or unsure, write a partial or blocked proof_attempt with useful "
            "proof_steps, required_lemmas, and failure_diagnostics; use fallback only for safety, contract, "
            "or input-access blockers."
        )
    if worker == WorkerType.REFEREE:
        return (
            "When certification is blocked or unsure, write a non-accepting verdict with concrete rationale, "
            "blocking_issues, and required_next_tasks; use fallback only for safety, contract, or input-access blockers."
        )
    return (
        "When blocked or unsure, return a real role-appropriate blocked or negative artifact with concrete "
        "diagnostics. Do not copy a host fallback artifact."
    )


def build_worker_task_instructions(spawn_request: dict[str, Any]) -> str:
    """Build bounded human/Codex instructions for one scheduled worker task."""

    if spawn_request.get("request_type") != "codex_subagent_spawn_request":
        raise UniLabValidationError("worker instructions require a Codex subagent spawn request")
    skill_ref = str(spawn_request.get("skill_ref") or "")
    if not skill_ref:
        raise UniLabValidationError("worker instructions require spawn_request.skill_ref")
    task_id = str(spawn_request.get("task_id") or "")
    worker_type = str(spawn_request.get("worker_type") or "")
    expected_output_path = str(spawn_request.get("expected_output_path") or "")
    if not task_id or not worker_type or not expected_output_path:
        raise UniLabValidationError("worker instructions require task_id, worker_type, and expected_output_path")
    resolved_worker = coerce_worker_type(worker_type)

    expected_types = ", ".join(str(item) for item in spawn_request.get("expected_output_artifact_types", []))
    input_refs = ", ".join(str(item) for item in spawn_request.get("input_refs", [])) or "none"
    resolved_input_refs = ", ".join(str(item) for item in spawn_request.get("resolved_input_refs", [])) or "none"
    memory_digest = spawn_request.get("research_memory_digest", {})
    quality_expectations = spawn_request.get("quality_expectations", {})
    private_worker_context = spawn_request.get("private_worker_context", {})
    forbidden = ", ".join(str(item) for item in spawn_request.get("forbidden_actions", []))
    stop_conditions = ", ".join(str(item) for item in spawn_request.get("stop_conditions", []))
    fallback_section = [
        "## Host Fallback Boundary",
        "",
        "- Do not copy `fallback_output_artifacts` from the spawn request.",
        "- Mathematical uncertainty and a negative search result are real worker outcomes, not execution failures.",
        "- The host may select a contract fallback only after timeout, invalid output, safety failure, or inaccessible assigned inputs.",
        "",
    ]

    return "\n".join(
        [
            f"# UniLab Worker Task: {task_id}",
            "",
            f"Use skill: `{skill_ref}`",
            f"Worker type: `{worker_type}`",
            "",
            "## Inputs",
            "",
            f"- Spawn request: read the adjacent `spawn_request.json` or the scheduled request JSON before any other file.",
            f"- Ledger ref: `{spawn_request.get('ledger_ref', '')}`",
            f"- Task artifact ref: `{spawn_request.get('task_artifact_ref', '')}`",
            f"- Input refs: {input_refs}",
            f"- Controller-resolved input artifact refs: {resolved_input_refs}",
            f"- Research memory digest: {json.dumps(memory_digest, sort_keys=True)}",
            f"- Quality expectations: {json.dumps(quality_expectations, sort_keys=True)}",
            f"- Private worker context: {json.dumps(private_worker_context, sort_keys=True)}",
            "- Private worker context is read-only host input. Never copy private paths, roots, filenames, or local diagnostics from it into returned artifacts.",
            "",
            "## Required Output",
            "",
            "- Return exactly one task result as pure artifact JSON with no markdown or commentary.",
            f"- The host persists that response to `{expected_output_path}` before Controller collect.",
            f"- {first_output_rule_for_worker(resolved_worker)}",
            f"- Each output artifact type must be one of: {expected_types}.",
            "- Return one UniLab artifact object, or an array of artifact objects when the role needs multiple outputs.",
            "- Every returned artifact must be accepted by the embedded role_contract.",
            f"- {_bounded_output_instruction(resolved_worker)}",
            "- Do not append to the ledger. The Controller validates and appends returned artifacts.",
            "",
            *fallback_section,
            "## Boundaries",
            "",
            "- Execute this single assigned worker task only.",
            "- Do not perform repo-wide exploration or inspect unrelated files.",
            "- Do not schedule other workers or continue the proof loop.",
            "- Do not create routes unless the role_contract explicitly permits it.",
            "- Do not ingest, promote, parse PDFs, OCR, or use external APIs.",
            "- Do not include raw source text, proof text, private notes, or source payloads.",
            f"- Forbidden actions: {forbidden}",
            f"- Stop conditions: {stop_conditions}",
            "",
            "After returning the expected output artifact, stop.",
            "",
        ]
    )


def _bounded_output_instruction(worker: WorkerType) -> str:
    if worker == WorkerType.PROOF_WORKER:
        return (
            "If a complete proof is not immediately available, write a partial or blocked proof_attempt draft, "
            "then refine it; use direct fallback only for safety, contract, or input-access blockers."
        )
    if worker == WorkerType.REFEREE:
        return (
            "If certification is not immediately available, write a non-accepting verdict draft, then refine it; "
            "use direct fallback only for safety, contract, or input-access blockers."
        )
    return (
        "If a positive result is unavailable, write a substantive blocked or negative role artifact and refine it; "
        "do not copy a direct fallback artifact."
    )


def _fallback_section_instruction(worker: WorkerType) -> str:
    return (
        "Fallback artifacts are host-owned and may be selected only after safety, role-contract, timeout, "
        "invalid-output, or input-access failure."
    )


def build_spawn_agent_prompt(spawn_request: dict[str, Any]) -> str:
    """Build a compact host prompt for a real Codex spawned worker."""

    if spawn_request.get("request_type") != "codex_subagent_spawn_request":
        raise UniLabValidationError("spawn agent prompt requires a Codex subagent spawn request")
    task_id = str(spawn_request.get("task_id") or "")
    worker_type = str(spawn_request.get("worker_type") or "")
    expected_output_path = str(spawn_request.get("expected_output_path") or "")
    if not task_id or not worker_type or not expected_output_path:
        raise UniLabValidationError("spawn agent prompt requires task_id, worker_type, and expected_output_path")
    expected_types = ", ".join(str(item) for item in spawn_request.get("expected_output_artifact_types", []))
    resolved_input_refs = ", ".join(str(item) for item in spawn_request.get("resolved_input_refs", [])) or "none"
    ledger_ref = str(spawn_request.get("ledger_ref") or "")
    task_artifact_ref = str(spawn_request.get("task_artifact_ref") or "")
    memory_digest = spawn_request.get("research_memory_digest", {})
    quality_expectations = spawn_request.get("quality_expectations", {})
    private_worker_context = spawn_request.get("private_worker_context", {})
    intelligence_lines = _worker_intelligence_prompt_lines(worker_type)
    first_output_lines = _spawn_prompt_first_output_lines(
        worker_type=worker_type,
        expected_output_path=expected_output_path,
    )
    fallback_lines = _spawn_prompt_fallback_lines(worker_type)
    return "\n".join(
        [
            "You are executing exactly one bounded UniLab worker task.",
            "Do not edit repository files. Do not append to the ledger. Do not schedule workers.",
            f"Worker type: {worker_type}",
            f"Task id: {task_id}",
            f"Ledger ref: {ledger_ref}",
            f"Task artifact ref: {task_artifact_ref}",
            f"Expected output path: {expected_output_path}",
            f"Allowed output artifact types: {expected_types}",
            f"Controller-resolved input artifact refs: {resolved_input_refs}",
            f"Research memory digest: {json.dumps(memory_digest, sort_keys=True)}",
            f"Quality expectations: {json.dumps(quality_expectations, sort_keys=True)}",
            f"Private worker context: {json.dumps(private_worker_context, sort_keys=True)}",
            "Private worker context is read-only host input. Never copy private paths, roots, filenames, or local diagnostics from it into returned artifacts.",
            "Preferred delivery: return the artifact JSON as the entire final response.",
            "The Codex host persists that response to the expected output path before Controller collect.",
            "If the runtime exposes a shared expected output path, writing the same JSON there is also allowed.",
            "",
            *first_output_lines,
            "",
            *intelligence_lines,
            "",
            "Read only the task artifact, the referenced ledger, and resolved input artifacts if needed.",
            "If required local inputs are absent, return a contract-valid blocked or feedback artifact immediately.",
            "Do not perform repo-wide exploration or inspect unrelated files.",
            "Do not ingest, promote, parse PDFs, OCR, use external APIs, or include source/proof/private text.",
            "",
            *fallback_lines,
            "",
            "Host-only fallback policy:",
            "- Do not copy or request a fallback artifact. Return the required real draft.",
            "- The host retains contract fallbacks for timeout, invalid output, safety, or input-access failure.",
            "",
            "Final response: exactly one artifact object, or an artifact array when the role contract requires it. No markdown fences or commentary.",
        ]
    )


def _spawn_prompt_fallback_lines(worker_type: str) -> list[str]:
    return [
        "Mathematical uncertainty is not a fallback condition; neither is a failed search or missing evidence.",
        "Return a real role-appropriate blocked, negative, partial, or non-accepting artifact with concrete diagnostics.",
        "Host fallback is reserved for timeout, invalid output, safety failure, or inaccessible assigned inputs.",
    ]


def _spawn_prompt_first_output_lines(*, worker_type: str, expected_output_path: str) -> list[str]:
    if worker_type == str(WorkerType.PROOF_WORKER):
        return [
            "Draft-First Output Rule:",
            "- After reading the minimum assigned inputs, construct a contract-valid partial or blocked proof_attempt before extended analysis.",
            "- The initial draft must contain at least one proof step, required lemmas, and failure diagnostics.",
            "- Continue analysis only after the draft exists; refine the same artifact before returning it.",
            "- Use direct fallback only for safety, contract, or input-access blockers.",
        ]
    if worker_type == str(WorkerType.REFEREE):
        return [
            "Draft-First Output Rule:",
            "- After reading the submitted artifacts, construct a contract-valid non-accepting verdict before extended adjudication.",
            "- The initial draft must contain rationale, blocking_issues, and required_next_tasks.",
            "- Continue adjudication only after the draft exists; refine the same artifact before returning it.",
            "- Use direct fallback only for safety, contract, or input-access blockers.",
        ]
    return [
        "Draft-First Output Rule:",
        "- After reading the minimum assigned inputs, construct a real contract-valid role artifact before extended analysis.",
        "- A blocked or negative result must still contain concrete academic diagnostics, attempted methods, or missing inputs.",
        "- Continue analysis only after the draft exists; refine the same artifact before returning it.",
        "- Do not copy host fallback artifacts.",
    ]


def _worker_intelligence_prompt_lines(worker_type: str) -> list[str]:
    if worker_type == str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER):
        return [
            "LKB Worker content requirement:",
            "- Read task_artifact.payload.local_context for metadata-safe context-pack availability and identifiers.",
            "- If spawn_request.private_worker_context.context_pack_path is present, use it as the local/private metadata-only context-pack path.",
            "- If task_artifact.payload.retrieval_targets is present, search/dereference for those metadata-only targets, including required_lemma targets emitted by proof workers.",
            "- Prefer the repository helper `unilab.lkb.evidence_refs_from_context_pack_metadata` for generic context-pack metadata matching; do not hardcode proposition-specific terms.",
            "- Return dereferenced metadata-safe evidence when local data supports it.",
            "- If local context is absent or insufficient, return a new non-fallback lkb_feedback_request with the missing key, pointer, context-pack identifier, or metadata requirement. Do not include local paths.",
            "- Respect task_artifact.payload.feedback_policy. Campaign LKB feedback is asynchronous and nonblocking unless blocking_allowed=true.",
            "- For lkb_feedback_request use severity low, medium, high, or blocking; express nonblocking delivery with blocking=false.",
            "- Keep metadata_only=true and source_payload_included=false; never invent LKB support.",
        ]
    if worker_type == str(WorkerType.DEFINITION_ASSUMPTION_AUDITOR):
        return [
            "Definition/Assumption Auditor content requirement:",
            "- Return a real objection, not a generic fallback.",
            "- Do not return assumption_modification artifacts; Strategy owns assumption changes. Put proposed changes inside objection diagnostics.",
            "- Name the definitions, domains, quantifiers, parameters, hidden assumptions, and scope conditions actually checked.",
            "- Distinguish a genuine blocker from a completed audit that found no blocker.",
            "- Use suggested_next_tasks only for concrete follow-up work.",
        ]
    if worker_type == str(WorkerType.COUNTEREXAMPLE_WORKER):
        return [
            "Counterexample Worker content requirement:",
            "- Return a real counterexample artifact with status candidate, verified, blocked, or failed.",
            "- Include construction_handle for a candidate, or search_strategy and failed_attempts for a negative search.",
            "- Record assumptions tested, boundary cases, obstruction classes, and suggested repairs.",
            "- Do not claim verified without a known verification_ref.",
        ]
    if worker_type == str(WorkerType.SKEPTIC_WORKER):
        return [
            "Skeptic Worker content requirement:",
            "- Return a real objection with a precise target_id, severity, summary, and non-empty details.",
            "- Identify exact invalid inferences, missing lemmas, hidden assumptions, circularity, scope errors, or unsupported provenance.",
            "- Use literature_search reading_leads to identify plausible missing hypotheses, known-result risks, or counterexample directions, but mark unverified leads as non-authoritative.",
            "- Use canonical suggested next actions when follow-up is required.",
        ]
    if worker_type == str(WorkerType.LITERATURE_SEARCH_WORKER):
        return [
            "Literature Worker content requirement:",
            "- Return a real metadata-only literature_search or candidate-review objection.",
            "- In intelligence-first mode, produce reading_leads for papers, authors, theorem names, or search targets that later proof/skeptic/referee workers should inspect.",
            "- When reading_leads are concrete enough, also return metadata-only external_source evidence refs for those leads; these are non-authoritative research context, not proof evidence.",
            "- Each reading lead should include a stable lead_id, title_or_query, why_read, possible_use, priority, confidence, and reading_instructions when known.",
            "- Generate generic query variants from proposition structure, assumptions, conclusion, aliases, and obstruction forms.",
            "- Do not claim a lead is verified unless you actually used an external metadata source; intelligence-only leads stay unverified.",
            "- Never include abstracts, snippets, PDF text, source excerpts, or source-derived proof text.",
        ]
    if worker_type == str(WorkerType.PROOF_WORKER):
        return [
            "Proof Worker content requirement:",
            "- Prefer a real `proof_attempt` over fallback. Partial or blocked proof attempts are useful when they contain mathematical content.",
            "- If task_artifact.payload.lemma_resolution_scope is present, focus on those required lemma targets and report whether they are proved, reduced, or still blocked before returning to the main proof.",
            "- Include proof_steps with step_id, claim, justification, evidence_refs, and provenance_label.",
            "- Cite only evidence refs whose metadata claim_id supports the step's target claim or required lemma; put any nearby-but-not-supporting refs in diagnostics, not proof_steps.",
            "- Include an evidence_alignment object when LKB evidence exists, distinguishing statement refs, proof refs, cited refs, and remaining gaps.",
            "- Treat external_source literature evidence refs as literature_context_evidence_refs only; do not use them as LKB-supported proof evidence.",
            "- Include required_lemmas, derived_claims, and failure_diagnostics so the campaign report can expose useful next steps.",
            "- If literature_search artifacts are in input_refs, inspect their reading_leads and record useful items in literature_lead_refs or failure_diagnostics; do not treat unverified leads as proof evidence.",
            "- If status is `complete`, failure_diagnostics must be empty. If unresolved diagnostics remain, use status `partial` or `blocked`.",
            "- Use fallback only for safety, contract, or input-access blockers.",
        ]
    if worker_type == str(WorkerType.REFEREE):
        return [
            "Referee content requirement:",
            "- Prefer a real `verdict` over fallback. Non-accepting verdicts should still critique the latest proof/counterexample/objection artifacts.",
            "- Populate rationale, blocking_issues, required_next_tasks, accepted_evidence_refs, and rejected_evidence_refs.",
            "- Accept only evidence refs that are actually cited by the proof and claim-aligned to the target or required lemma; reject uncited or merely adjacent LKB refs.",
            "- Review external_source literature evidence refs as non-authoritative context; they may motivate next tasks but cannot certify the route.",
            "- Review literature_search reading_leads as research context; unverified reading leads can motivate required_next_tasks but cannot certify a route.",
            "- Use only canonical required_next_tasks IDs: proof_revision, lkb_retrieval, definition_assumption_audit, counterexample_search, skeptic_review, route_strategy_revision, literature_search, human_mathematical_review.",
            "- Use needs_more_evidence, needs_assumption_change, or needs_human_decision when the route is promising but not certified.",
            "- Use fallback only for safety, contract, or input-access blockers.",
        ]
    return []


def build_fallback_output_artifacts(
    *,
    worker: WorkerType,
    task_id: str,
    route_id: str,
    target_claim_id: str,
) -> list[dict[str, Any]]:
    """Build ready-to-return metadata-safe artifacts for blocked/failure worker exits."""

    contract = get_role_contract(worker)
    artifacts: list[dict[str, Any]] = []
    for artifact_type in sorted(set(contract.failure_outputs + contract.blocking_outputs)):
        try:
            artifact = build_artifact_template(
                artifact_type=artifact_type,
                route_id=route_id,
                target_claim_id=target_claim_id,
                target_type="route",
                target_id=route_id,
                author=str(worker),
                artifact_id=f"fallback-{task_id}-{artifact_type}",
            )
        except ValueError:
            continue
        _specialize_fallback_template(
            artifact,
            worker=worker,
            task_id=task_id,
            route_id=route_id,
            target_claim_id=target_claim_id,
        )
        artifacts.append(artifact)
    return artifacts


def build_fallback_output_templates(
    *,
    worker: WorkerType,
    task_id: str,
    route_id: str,
    target_claim_id: str,
) -> list[dict[str, Any]]:
    """Compatibility wrapper for callers that still expect template wrappers."""

    return _wrap_fallback_output_artifacts(
        build_fallback_output_artifacts(
            worker=worker,
            task_id=task_id,
            route_id=route_id,
            target_claim_id=target_claim_id,
        )
    )


def _wrap_fallback_output_artifacts(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "artifact_type": str(artifact.get("artifact_type") or ""),
            "use_when": "worker is blocked or cannot safely produce a successful artifact",
            "template": artifact,
        }
        for artifact in artifacts
    ]


def _specialize_fallback_template(
    artifact: dict[str, Any],
    *,
    worker: WorkerType,
    task_id: str,
    route_id: str,
    target_claim_id: str,
) -> None:
    payload = artifact.get("payload", {})
    if not isinstance(payload, dict):
        return
    artifact_type = str(artifact.get("artifact_type") or "")
    if artifact_type == str(ArtifactType.LKB_FEEDBACK_REQUEST):
        payload.update(
            {
                "reason": f"Worker {worker} is blocked on task {task_id}; provide metadata-only LKB review.",
                "metadata_only": True,
                "severity": "medium",
                "blocking": False,
                "blocks_task_ids": [],
                "blocks_route_ids": [],
            }
        )
    elif artifact_type == str(ArtifactType.OBJECTION):
        payload.update(
            {
                "target_type": "route",
                "target_id": route_id,
                "author": str(worker),
                "severity": "needs_review",
                "summary": f"Worker {worker} is blocked on task {task_id}.",
                "details": [
                    "The worker stopped before producing a role-specific mathematical artifact.",
                    "A follow-up worker should inspect the assigned route, current proof attempt, objections, and counterexample signals within the allowed ledger scope.",
                ],
                "suggested_next_tasks": [_fallback_next_task(worker)],
            }
        )
    elif artifact_type == str(ArtifactType.PROOF_ATTEMPT):
        payload.update(
            {
                "route_id": route_id,
                "target_claim_id": target_claim_id,
                "author": str(worker),
                "status": "blocked",
                "proof_steps": [
                    {
                        "step_id": "fallback-proof-step-1",
                        "claim": "The assigned route still requires a real proof attempt.",
                        "justification": "The proof worker stopped before deriving a route-specific mathematical step from the available ledger artifacts.",
                        "evidence_refs": [],
                        "provenance_label": str(ProvenanceLabel.UNVERIFIED),
                    }
                ],
                "required_lemmas": ["route_specific_proof_obligations_unresolved"],
                "failure_diagnostics": [
                    "No certified derivation was produced before the bounded worker stop.",
                    "The next proof worker should return explicit proof_steps, required_lemmas, and diagnostics rather than a generic fallback.",
                ],
            }
        )
    elif artifact_type == str(ArtifactType.COUNTEREXAMPLE):
        payload.update(
            {
                "route_id": route_id,
                "target_claim_id": target_claim_id,
                "author": str(worker),
                "status": "blocked",
                "failed_attempts": ["No bounded counterexample construction completed before worker stop."],
                "suggested_repairs": [],
            }
        )
    elif artifact_type == str(ArtifactType.VERDICT):
        payload.update(
            {
                "target_type": "route",
                "target_id": route_id,
                "referee": str(worker),
                "status": "needs_human_decision",
                "rationale": f"Worker {worker} is blocked on task {task_id}.",
                "blocking_issues": [
                    "No real referee critique was produced before the bounded worker stop.",
                    "The route needs review of the latest proof attempt, counterexample signal, objections, and evidence metadata.",
                ],
                "required_next_tasks": ["referee_review", "proof_worker_revision"],
            }
        )
    elif artifact_type == str(ArtifactType.LITERATURE_SEARCH):
        payload.update(
            {
                "route_id": route_id,
                "target_claim_id": target_claim_id,
                "author": str(worker),
                "metadata_only": True,
                "source_payload_included": False,
                "external_api_used": False,
                "query_variants": ["metadata-only follow-up search required"],
            }
        )


def _fallback_next_task(worker: WorkerType) -> str:
    if worker == WorkerType.REFEREE:
        return "referee_review"
    if worker == WorkerType.PROOF_WORKER:
        return "proof_worker_revision"
    if worker == WorkerType.SKEPTIC_WORKER:
        return "skeptic_review"
    if worker == WorkerType.COUNTEREXAMPLE_WORKER:
        return "counterexample_search"
    if worker == WorkerType.DEFINITION_ASSUMPTION_AUDITOR:
        return "definition_assumption_review"
    if worker == WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER:
        return "lkb_metadata_review"
    if worker == WorkerType.LITERATURE_SEARCH_WORKER:
        return "literature_followup_search"
    return "worker_retry"


def _first_input_ref(payload: dict[str, Any]) -> str:
    input_refs = payload.get("input_refs")
    if isinstance(input_refs, list) and input_refs:
        return str(input_refs[0])
    return "claim-REPLACE"
