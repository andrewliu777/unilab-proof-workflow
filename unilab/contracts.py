"""UniLab worker and strategy contracts.

Contracts are the executable counterpart to the blueprint's role boundaries.
They describe what each role may read, what inputs it expects, what artifacts it
may return, and how it must report blocked or failed work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .schema import ArtifactType, ProvenanceLabel, to_plain
from .templates import WORKER_EXPECTED_OUTPUTS, WorkerType, coerce_worker_type


STRATEGY_AGENT = "strategy_agent"


@dataclass(frozen=True)
class RoleContract:
    role_id: str
    actor: str
    purpose: str
    skill_ref: str | None
    allowed_input_artifact_types: list[str]
    required_input_refs: list[str]
    ledger_read_scope: list[str]
    allowed_output_artifact_types: list[str]
    provenance_rules: list[str]
    failure_outputs: list[str]
    blocking_outputs: list[str]
    spawn_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)


COMMON_LEDGER_SCOPE = [
    "target proposition artifact",
    "assigned route artifact",
    "task artifact",
    "input_refs named in the task",
    "Controller-resolved output_refs from completed dependency tasks",
    "latest task_status and route_status for the assigned route",
]


SOURCE_BOUNDARY_RULES = [
    "Do not include raw source text, source excerpts, private vault content, or OCR payloads in returned artifacts.",
    "Use context_pack artifacts only as retrieval context; do not mark them LKB-supported.",
    "Use LKB-supported only for dereferenced lkb_statement or lkb_proof evidence, or verdicts that accept those evidence refs.",
]


WORKER_SKILL_REFS: dict[WorkerType, str] = {
    WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER: ".agents/skills/unilab-lkb-worker/SKILL.md",
    WorkerType.PROOF_WORKER: ".agents/skills/unilab-proof-worker/SKILL.md",
    WorkerType.REFEREE: ".agents/skills/unilab-referee/SKILL.md",
    WorkerType.DEFINITION_ASSUMPTION_AUDITOR: ".agents/skills/unilab-definition-auditor/SKILL.md",
    WorkerType.COUNTEREXAMPLE_WORKER: ".agents/skills/unilab-counterexample-worker/SKILL.md",
    WorkerType.LITERATURE_SEARCH_WORKER: ".agents/skills/unilab-literature-search-worker/SKILL.md",
    WorkerType.SKEPTIC_WORKER: ".agents/skills/unilab-skeptic-worker/SKILL.md",
}


STRATEGY_CONTRACT = RoleContract(
    role_id=STRATEGY_AGENT,
    actor="strategy",
    purpose="Propose, revise, or retire proof/disproof routes for a proposition.",
    skill_ref=None,
    allowed_input_artifact_types=[
        str(ArtifactType.PROPOSITION),
        str(ArtifactType.ROUTE),
        str(ArtifactType.TASK_GRAPH),
        str(ArtifactType.ROUTE_STATUS),
        str(ArtifactType.VERDICT),
        str(ArtifactType.OBJECTION),
        str(ArtifactType.ASSUMPTION_MODIFICATION),
    ],
    required_input_refs=["proposition_id"],
    ledger_read_scope=[
        "target proposition artifact",
        "all routes for the target proposition",
        "latest verdicts, route_status, objections, and assumption modifications for those routes",
    ],
    allowed_output_artifact_types=[
        str(ArtifactType.ROUTE),
        str(ArtifactType.TASK_GRAPH),
        str(ArtifactType.ASSUMPTION_MODIFICATION),
    ],
    provenance_rules=[
        "New routes start as conjectural unless directly derived from accepted LKB-supported evidence.",
        "Assumption modifications must state whether they add, weaken, remove, or clarify an assumption.",
    ],
    failure_outputs=[
        str(ArtifactType.ROUTE),
        str(ArtifactType.TASK_GRAPH),
        str(ArtifactType.ASSUMPTION_MODIFICATION),
    ],
    blocking_outputs=[
        str(ArtifactType.ASSUMPTION_MODIFICATION),
    ],
    spawn_payload={
        "spawnable": False,
        "reason": "Strategy is an intellectual planning actor in V1, not a controller-scheduled worker task.",
    },
)


WORKER_CONTRACTS: dict[WorkerType, RoleContract] = {
    WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER: RoleContract(
        role_id=str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER),
        actor="worker",
        purpose="Retrieve LKB context and locally dereference selected statement/proof pointers into evidence refs.",
        skill_ref=WORKER_SKILL_REFS[WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER],
        allowed_input_artifact_types=[
            str(ArtifactType.PROPOSITION),
            str(ArtifactType.ROUTE),
            str(ArtifactType.TASK),
            str(ArtifactType.EVIDENCE),
        ],
        required_input_refs=["proposition_id or target_claim_id", "route_id"],
        ledger_read_scope=[
            *COMMON_LEDGER_SCOPE,
            "metadata-only LKB context-pack paths explicitly supplied by the task or configured local root",
        ],
        allowed_output_artifact_types=list(WORKER_EXPECTED_OUTPUTS[WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER]),
        provenance_rules=[
            *SOURCE_BOUNDARY_RULES,
            "Returned lkb_statement and lkb_proof evidence must be dereferenced and source-qualified.",
            "If pointers, source keys, or metadata are insufficient, return metadata-only lkb_feedback_request instead of guessing.",
        ],
        failure_outputs=[
            str(ArtifactType.LKB_FEEDBACK_REQUEST),
        ],
        blocking_outputs=[
            str(ArtifactType.LKB_FEEDBACK_REQUEST),
        ],
        spawn_payload={
            "allowed_lkb_operations": ["discover_context_pack", "build_context_packet", "metadata_only_dereference"],
            "external_api_calls": False,
            "source_payload_allowed": False,
        },
    ),
    WorkerType.REFEREE: RoleContract(
        role_id=str(WorkerType.REFEREE),
        actor="referee",
        purpose="Independently adjudicate submitted route, proof, counterexample, evidence, or objection artifacts.",
        skill_ref=WORKER_SKILL_REFS[WorkerType.REFEREE],
        allowed_input_artifact_types=[
            str(ArtifactType.PROPOSITION),
            str(ArtifactType.ROUTE),
            str(ArtifactType.PROOF_ATTEMPT),
            str(ArtifactType.COUNTEREXAMPLE),
            str(ArtifactType.EVIDENCE),
            str(ArtifactType.OBJECTION),
        ],
        required_input_refs=["target artifact id", "route_id when adjudicating a route"],
        ledger_read_scope=[
            *COMMON_LEDGER_SCOPE,
            "all evidence refs cited by the submitted artifact",
            "blocking objections and failure diagnostics for the target route",
        ],
        allowed_output_artifact_types=list(WORKER_EXPECTED_OUTPUTS[WorkerType.REFEREE]),
        provenance_rules=[
            *SOURCE_BOUNDARY_RULES,
            f"final_label may be {ProvenanceLabel.LKB_SUPPORTED} only when accepted evidence refs include LKB-supported dereferenced evidence.",
            f"final_label remains {ProvenanceLabel.ORIGINAL_REASONING} for proofs accepted without LKB-supported evidence.",
        ],
        failure_outputs=[
            str(ArtifactType.VERDICT),
        ],
        blocking_outputs=[
            str(ArtifactType.VERDICT),
        ],
        spawn_payload={
            "verdict_statuses": [
                "proved",
                "refuted",
                "blocked",
                "inconclusive",
                "needs_more_evidence",
                "needs_assumption_change",
                "needs_human_decision",
                "needs_fallback",
            ],
            "required_next_task_ids": [
                "proof_revision",
                "lkb_retrieval",
                "definition_assumption_audit",
                "counterexample_search",
                "skeptic_review",
                "route_strategy_revision",
                "literature_search",
                "human_mathematical_review",
            ],
            "may_update_route_projection": True,
            "source_payload_allowed": False,
        },
    ),
    WorkerType.PROOF_WORKER: RoleContract(
        role_id=str(WorkerType.PROOF_WORKER),
        actor="worker",
        purpose="Attempt a route-specific proof using the assigned route and supplied evidence refs.",
        skill_ref=WORKER_SKILL_REFS[WorkerType.PROOF_WORKER],
        allowed_input_artifact_types=[
            str(ArtifactType.PROPOSITION),
            str(ArtifactType.ROUTE),
            str(ArtifactType.TASK),
            str(ArtifactType.EVIDENCE),
            str(ArtifactType.ASSUMPTION_MODIFICATION),
        ],
        required_input_refs=["proposition_id or target_claim_id", "route_id"],
        ledger_read_scope=[
            *COMMON_LEDGER_SCOPE,
            "evidence artifacts named by input_refs",
            "accepted assumptions and assumption modifications for the route",
        ],
        allowed_output_artifact_types=[
            *WORKER_EXPECTED_OUTPUTS[WorkerType.PROOF_WORKER],
            str(ArtifactType.OBJECTION),
            str(ArtifactType.LKB_FEEDBACK_REQUEST),
        ],
        provenance_rules=[
            *SOURCE_BOUNDARY_RULES,
            "Cite evidence_refs for any LKB-supported dependency used in proof steps.",
            "Use original reasoning for new derivation steps unless a step directly cites accepted LKB evidence.",
        ],
        failure_outputs=[
            str(ArtifactType.PROOF_ATTEMPT),
            str(ArtifactType.OBJECTION),
        ],
        blocking_outputs=[
            str(ArtifactType.OBJECTION),
            str(ArtifactType.LKB_FEEDBACK_REQUEST),
        ],
        spawn_payload={
            "proof_statuses": ["partial", "complete", "blocked", "failed"],
            "source_payload_allowed": False,
        },
    ),
    WorkerType.DEFINITION_ASSUMPTION_AUDITOR: RoleContract(
        role_id=str(WorkerType.DEFINITION_ASSUMPTION_AUDITOR),
        actor="worker",
        purpose="Identify definition, scope, quantifier, or assumption gaps before deeper proof work.",
        skill_ref=WORKER_SKILL_REFS[WorkerType.DEFINITION_ASSUMPTION_AUDITOR],
        allowed_input_artifact_types=[
            str(ArtifactType.PROPOSITION),
            str(ArtifactType.ROUTE),
            str(ArtifactType.TASK),
            str(ArtifactType.EVIDENCE),
        ],
        required_input_refs=["proposition_id or target_claim_id"],
        ledger_read_scope=[
            *COMMON_LEDGER_SCOPE,
            "definitions and assumptions cited by the target route",
        ],
        allowed_output_artifact_types=list(WORKER_EXPECTED_OUTPUTS[WorkerType.DEFINITION_ASSUMPTION_AUDITOR]),
        provenance_rules=[
            *SOURCE_BOUNDARY_RULES,
            "If an assumption change appears necessary, describe it in an objection; Strategy owns assumption_modification artifacts.",
        ],
        failure_outputs=[
            str(ArtifactType.OBJECTION),
        ],
        blocking_outputs=[
            str(ArtifactType.OBJECTION),
        ],
        spawn_payload={
            "audit_targets": ["definitions", "assumptions", "scope", "parameters", "quantifiers"],
            "source_payload_allowed": False,
        },
    ),
    WorkerType.COUNTEREXAMPLE_WORKER: RoleContract(
        role_id=str(WorkerType.COUNTEREXAMPLE_WORKER),
        actor="worker",
        purpose="Search for counterexamples to the assigned claim or route assumptions.",
        skill_ref=WORKER_SKILL_REFS[WorkerType.COUNTEREXAMPLE_WORKER],
        allowed_input_artifact_types=[
            str(ArtifactType.PROPOSITION),
            str(ArtifactType.ROUTE),
            str(ArtifactType.TASK),
            str(ArtifactType.EVIDENCE),
            str(ArtifactType.ASSUMPTION_MODIFICATION),
        ],
        required_input_refs=["proposition_id or target_claim_id", "route_id"],
        ledger_read_scope=[
            *COMMON_LEDGER_SCOPE,
            "assumptions and constraints for the target route",
        ],
        allowed_output_artifact_types=[
            *WORKER_EXPECTED_OUTPUTS[WorkerType.COUNTEREXAMPLE_WORKER],
            str(ArtifactType.OBJECTION),
        ],
        provenance_rules=[
            *SOURCE_BOUNDARY_RULES,
            "Executable checks may be executable_result evidence, not LKB-supported evidence.",
        ],
        failure_outputs=[
            str(ArtifactType.COUNTEREXAMPLE),
            str(ArtifactType.OBJECTION),
        ],
        blocking_outputs=[
            str(ArtifactType.OBJECTION),
        ],
        spawn_payload={
            "counterexample_statuses": ["candidate", "verified", "blocked", "failed"],
            "source_payload_allowed": False,
        },
    ),
    WorkerType.SKEPTIC_WORKER: RoleContract(
        role_id=str(WorkerType.SKEPTIC_WORKER),
        actor="worker",
        purpose="Critique a proof, route, evidence use, or claim and surface concrete objections.",
        skill_ref=WORKER_SKILL_REFS[WorkerType.SKEPTIC_WORKER],
        allowed_input_artifact_types=[
            str(ArtifactType.PROPOSITION),
            str(ArtifactType.ROUTE),
            str(ArtifactType.PROOF_ATTEMPT),
            str(ArtifactType.COUNTEREXAMPLE),
            str(ArtifactType.EVIDENCE),
        ],
        required_input_refs=["target artifact id"],
        ledger_read_scope=[
            *COMMON_LEDGER_SCOPE,
            "the target artifact and cited evidence refs",
        ],
        allowed_output_artifact_types=list(WORKER_EXPECTED_OUTPUTS[WorkerType.SKEPTIC_WORKER]),
        provenance_rules=[
            *SOURCE_BOUNDARY_RULES,
            "Objections should identify a target id and severity; they do not issue verdicts.",
        ],
        failure_outputs=[
            str(ArtifactType.OBJECTION),
        ],
        blocking_outputs=[
            str(ArtifactType.OBJECTION),
        ],
        spawn_payload={
            "objection_severities": ["needs_review", "blocking", "minor"],
            "source_payload_allowed": False,
        },
    ),
    WorkerType.LITERATURE_SEARCH_WORKER: RoleContract(
        role_id=str(WorkerType.LITERATURE_SEARCH_WORKER),
        actor="worker",
        purpose="Discover and review metadata-safe external literature candidates, theorem variants, novelty risks, proof-strategy leads, and counterexample leads.",
        skill_ref=WORKER_SKILL_REFS[WorkerType.LITERATURE_SEARCH_WORKER],
        allowed_input_artifact_types=[
            str(ArtifactType.PROPOSITION),
            str(ArtifactType.ROUTE),
            str(ArtifactType.TASK),
            str(ArtifactType.EVIDENCE),
            str(ArtifactType.OBJECTION),
            str(ArtifactType.VERDICT),
        ],
        required_input_refs=["proposition_id or target_claim_id", "route_id"],
        ledger_read_scope=[
            *COMMON_LEDGER_SCOPE,
            "metadata-only proposition title, keywords, assumptions, route objective, referee-required next tasks, and non-source-text artifact summaries",
        ],
        allowed_output_artifact_types=list(WORKER_EXPECTED_OUTPUTS[WorkerType.LITERATURE_SEARCH_WORKER]),
        provenance_rules=[
            *SOURCE_BOUNDARY_RULES,
            "Intelligence-only literature leads are research handoffs, not proof evidence or existence claims.",
            "External search results and external_source evidence refs are candidate discovery artifacts, not proof-certifying evidence.",
            "Candidate reviews may classify metadata-only candidates but must return objection artifacts, not evidence or verdicts.",
            "Do not include abstracts, snippets, source excerpts, proof text, or PDF text in returned artifacts.",
            "Use externally sourced or unverified source_support_label; never mark literature_search LKB-supported.",
            "Record query variants, candidate metadata, reading_leads, possible uses, and why_relevant summaries in worker wording only.",
        ],
        failure_outputs=[
            str(ArtifactType.LITERATURE_SEARCH),
            str(ArtifactType.OBJECTION),
        ],
        blocking_outputs=[
            str(ArtifactType.LITERATURE_SEARCH),
            str(ArtifactType.OBJECTION),
        ],
        spawn_payload={
            "allowed_sources": ["semantic_scholar", "openalex", "arxiv", "crossref", "dblp"],
            "backend_policy": "intelligence_first_reading_leads; metadata_search_only_when_explicitly_enabled",
            "external_api_calls": "optional_explicit_metadata_only",
            "download_pdfs": False,
            "read_full_text": "allowed_for_later_intelligent_workers_when_they_choose_to_inspect_a_lead; do_not_copy_source_text",
            "source_payload_allowed": False,
            "may_update_route_projection": False,
            "may_issue_verdict": False,
        },
    ),
}


def get_role_contract(role_id: WorkerType | str) -> RoleContract:
    if str(role_id) == STRATEGY_AGENT:
        return STRATEGY_CONTRACT
    return WORKER_CONTRACTS[coerce_worker_type(str(role_id))]


def all_role_contracts() -> list[RoleContract]:
    return [STRATEGY_CONTRACT, *[WORKER_CONTRACTS[worker] for worker in WorkerType]]


def build_spawn_contract_payload(worker_type: WorkerType | str) -> dict[str, Any]:
    contract = get_role_contract(worker_type)
    return {
        "role_id": contract.role_id,
        "actor": contract.actor,
        "purpose": contract.purpose,
        "skill_ref": contract.skill_ref,
        "allowed_input_artifact_types": contract.allowed_input_artifact_types,
        "required_input_refs": contract.required_input_refs,
        "ledger_read_scope": contract.ledger_read_scope,
        "allowed_output_artifact_types": contract.allowed_output_artifact_types,
        "provenance_rules": contract.provenance_rules,
        "failure_outputs": contract.failure_outputs,
        "blocking_outputs": contract.blocking_outputs,
        "spawn_payload": contract.spawn_payload,
    }
