"""Task and artifact templates for UniLab V1 roles."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from .schema import ActorType, Artifact, ArtifactType, ProvenanceLabel, Route, Task, TaskGraph, Verdict, make_id, to_plain
from .validation import validate_artifact


class WorkerType(StrEnum):
    DEFINITION_ASSUMPTION_AUDITOR = "definition_assumption_auditor"
    PROOF_WORKER = "proof_worker"
    COUNTEREXAMPLE_WORKER = "counterexample_worker"
    LKB_RETRIEVAL_DEREFERENCE_WORKER = "lkb_retrieval_dereference_worker"
    LITERATURE_SEARCH_WORKER = "literature_search_worker"
    SKEPTIC_WORKER = "skeptic_worker"
    REFEREE = "referee"


WORKER_EXPECTED_OUTPUTS: dict[WorkerType, list[str]] = {
    WorkerType.DEFINITION_ASSUMPTION_AUDITOR: [str(ArtifactType.OBJECTION)],
    WorkerType.PROOF_WORKER: [str(ArtifactType.PROOF_ATTEMPT), str(ArtifactType.EVIDENCE)],
    WorkerType.COUNTEREXAMPLE_WORKER: [str(ArtifactType.COUNTEREXAMPLE), str(ArtifactType.EVIDENCE)],
    WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER: [
        str(ArtifactType.EVIDENCE),
        str(ArtifactType.LKB_FEEDBACK_REQUEST),
    ],
    WorkerType.LITERATURE_SEARCH_WORKER: [
        str(ArtifactType.LITERATURE_SEARCH),
        str(ArtifactType.EVIDENCE),
        str(ArtifactType.OBJECTION),
    ],
    WorkerType.SKEPTIC_WORKER: [str(ArtifactType.OBJECTION)],
    WorkerType.REFEREE: [str(ArtifactType.VERDICT)],
}


def coerce_worker_type(value: str) -> WorkerType:
    return WorkerType(value)


def build_task_template(
    *,
    route_id: str,
    worker_type: WorkerType | str,
    objective: str,
    owner: str | None = None,
    task_graph_id: str | None = None,
    depends_on: list[str] | None = None,
    input_refs: list[str] | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    worker = coerce_worker_type(str(worker_type))
    task = Task(
        route_id=route_id,
        kind=str(worker),
        objective=objective,
        owner=owner or str(worker),
        assigned_worker_type=str(worker),
        task_graph_id=task_graph_id,
        depends_on=depends_on or [],
        input_refs=input_refs or [],
        expected_outputs=WORKER_EXPECTED_OUTPUTS[worker],
        task_id=task_id or make_id("task-"),
    )
    return _validated(task.artifact())


def build_artifact_template(
    *,
    artifact_type: ArtifactType | str,
    route_id: str = "",
    proposition_id: str = "",
    target_claim_id: str = "",
    target_type: str = "route",
    target_id: str = "",
    author: str = "worker",
    artifact_id: str | None = None,
) -> dict[str, Any]:
    selected_type = ArtifactType(str(artifact_type))
    if selected_type == ArtifactType.ROUTE:
        route = Route(
            proposition_id=proposition_id or "prop-REPLACE",
            kind="proof",
            title="Route title",
            rationale="Route rationale.",
            route_id=artifact_id or make_id("route-"),
        )
        return _validated(route.artifact())
    if selected_type == ArtifactType.TASK_GRAPH:
        graph = TaskGraph(
            proposition_id=proposition_id or "prop-REPLACE",
            route_id=route_id or "route-REPLACE",
            nodes=[],
            edges=[],
            stop_conditions=[],
            task_graph_id=artifact_id or make_id("task-graph-"),
        )
        return _validated(graph.artifact())
    if selected_type == ArtifactType.PROOF_ATTEMPT:
        proof_attempt_id = artifact_id or make_id("proof-")
        return _validated(
            Artifact(
                artifact_id=proof_attempt_id,
                artifact_type=ArtifactType.PROOF_ATTEMPT,
                created_by=ActorType.WORKER,
                payload={
                    "proof_attempt_id": proof_attempt_id,
                    "route_id": route_id or "route-REPLACE",
                    "target_claim_id": target_claim_id or "claim-REPLACE",
                    "author": author,
                    "status": "partial",
                    "proof_steps": [],
                    "derived_claims": [],
                    "required_lemmas": [],
                    "evidence_refs": [],
                    "failure_diagnostics": [],
                    "provenance_label": str(ProvenanceLabel.CONJECTURAL),
                },
            )
        )
    if selected_type == ArtifactType.COUNTEREXAMPLE:
        counterexample_id = artifact_id or make_id("counterexample-")
        return _validated(
            Artifact(
                artifact_id=counterexample_id,
                artifact_type=ArtifactType.COUNTEREXAMPLE,
                created_by=ActorType.WORKER,
                payload={
                    "counterexample_id": counterexample_id,
                    "route_id": route_id or "route-REPLACE",
                    "target_claim_id": target_claim_id or "claim-REPLACE",
                    "author": author,
                    "status": "candidate",
                    "construction_handle": "",
                    "violates_claim": "",
                    "assumptions_used": [],
                    "verification_refs": [],
                    "suggested_repairs": [],
                    "provenance_label": str(ProvenanceLabel.CONJECTURAL),
                },
            )
        )
    if selected_type == ArtifactType.OBJECTION:
        objection_id = artifact_id or make_id("objection-")
        return _validated(
            Artifact(
                artifact_id=objection_id,
                artifact_type=ArtifactType.OBJECTION,
                created_by=ActorType.WORKER,
                payload={
                    "objection_id": objection_id,
                    "target_type": target_type,
                    "target_id": target_id or route_id or "target-REPLACE",
                    "author": author,
                    "severity": "needs_review",
                    "summary": "",
                    "details": [],
                    "suggested_next_tasks": [],
                    "provenance_label": str(ProvenanceLabel.CONJECTURAL),
                },
            )
        )
    if selected_type == ArtifactType.ASSUMPTION_MODIFICATION:
        modification_id = artifact_id or make_id("assumption-")
        return _validated(
            Artifact(
                artifact_id=modification_id,
                artifact_type=ArtifactType.ASSUMPTION_MODIFICATION,
                created_by=ActorType.STRATEGY,
                payload={
                    "modification_id": modification_id,
                    "target_claim_id": target_claim_id or "claim-REPLACE",
                    "kind": "add_assumption",
                    "proposed_statement": "",
                    "proposed_by": "strategy",
                    "motivation_type": "definition_gap",
                    "unblocks_routes": [],
                    "blocks_counterexamples": [],
                    "minimality_status": "none",
                    "provenance_label": str(ProvenanceLabel.CONJECTURAL),
                },
            )
        )
    if selected_type == ArtifactType.VERDICT:
        verdict = Verdict(
            referee=author if author != "worker" else "referee",
            target_type=target_type,
            target_id=target_id or route_id or "target-REPLACE",
            status="inconclusive",
            rationale="",
            final_label=ProvenanceLabel.CONJECTURAL,
            verdict_id=artifact_id or make_id("verdict-"),
        )
        return _validated(verdict.artifact())
    if selected_type == ArtifactType.LKB_FEEDBACK_REQUEST:
        feedback_id = artifact_id or make_id("lkb-feedback-")
        return _validated(
            Artifact(
                artifact_id=feedback_id,
                artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
                created_by=ActorType.WORKER,
                payload={
                    "feedback_id": feedback_id,
                    "request_type": "metadata_review",
                    "source_key": "",
                    "source_qualified_item_id": "",
                    "reason": "",
                    "metadata_only": True,
                    "severity": "medium",
                    "blocking": False,
                    "blocks_task_ids": [],
                    "blocks_route_ids": [],
                },
            )
        )
    if selected_type == ArtifactType.LITERATURE_SEARCH:
        search_id = artifact_id or make_id("literature-search-")
        return _validated(
            Artifact(
                artifact_id=search_id,
                artifact_type=ArtifactType.LITERATURE_SEARCH,
                created_by=ActorType.WORKER,
                payload={
                    "search_id": search_id,
                    "route_id": route_id or "route-REPLACE",
                    "target_claim_id": target_claim_id or "claim-REPLACE",
                    "author": author,
                    "metadata_only": True,
                    "source_payload_included": False,
                    "external_api_used": False,
                    "query_plan": [],
                    "query_variants": [],
                    "candidate_papers": [],
                    "citation_neighbors": [],
                    "reading_leads": [],
                    "proof_strategy_leads": [],
                    "possible_variants": [],
                    "possible_counterexample_leads": [],
                    "novelty_risk": "unknown",
                    "source_support_label": str(ProvenanceLabel.UNVERIFIED),
                },
            )
        )
    raise ValueError(f"template not supported for artifact type: {artifact_type}")


def _validated(artifact: Artifact | dict[str, Any]) -> dict[str, Any]:
    row = artifact.to_dict() if isinstance(artifact, Artifact) else to_plain(artifact)
    validate_artifact(row)
    return row
