"""Batch projections for UniLab proof ledgers.

ProjectionBuilder is the v1.2 boundary between the append-only ProofLedger and
derived controller/status views.  Phase 1 is deliberately batch-only: rebuild
the projections from artifact rows without storing mutable projection state.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .schema import ArtifactType


@dataclass(frozen=True)
class ProjectionBundle:
    """Derived views rebuilt from a ledger snapshot."""

    status: dict[str, Any]
    tasks: list[dict[str, Any]] = field(default_factory=list)
    routes: list[dict[str, Any]] = field(default_factory=list)
    task_graphs: list[dict[str, Any]] = field(default_factory=list)
    feedback: list[dict[str, Any]] = field(default_factory=list)
    literature: list[dict[str, Any]] = field(default_factory=list)
    task_queue: list[dict[str, Any]] = field(default_factory=list)
    research_memory: dict[str, Any] = field(default_factory=dict)


class ProjectionBuilder:
    """Build read-only projections from append-only ledger artifacts."""

    def build(self, ledger_data: dict[str, Any], *, latest_limit: int = 5) -> ProjectionBundle:
        artifacts = ledger_artifacts(ledger_data)
        tasks = [artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.TASK)]
        task_graphs = [
            artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.TASK_GRAPH)
        ]
        task_status_updates = [
            artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.TASK_STATUS)
        ]
        routes = [artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.ROUTE)]
        route_status_updates = [
            artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.ROUTE_STATUS)
        ]
        verdicts = [artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.VERDICT)]
        proof_attempts = [
            artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.PROOF_ATTEMPT)
        ]
        counterexamples = [
            artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.COUNTEREXAMPLE)
        ]
        objections = [artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.OBJECTION)]
        evidence = [artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.EVIDENCE)]
        feedback_requests = [
            artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.LKB_FEEDBACK_REQUEST)
        ]
        literature_searches = [
            artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.LITERATURE_SEARCH)
        ]

        task_projection = project_tasks(tasks, task_status_updates)
        task_graph_projection = project_task_graphs(task_graphs)
        feedback_projection = project_feedback(feedback_requests)
        literature_projection = project_literature_search(literature_searches)
        route_projection = project_routes(routes, route_status_updates, verdicts)
        task_queue = project_task_queue(tasks, task_projection, feedback_projection)
        research_memory = project_research_memory(
            proof_attempts=proof_attempts,
            counterexamples=counterexamples,
            objections=objections,
            verdicts=verdicts,
            evidence=evidence,
            route_projection=route_projection,
            literature_projection=literature_projection,
            feedback_projection=feedback_projection,
        )
        status = build_status_projection(
            ledger_data=ledger_data,
            artifacts=artifacts,
            task_projection=task_projection,
            route_projection=route_projection,
            feedback_projection=feedback_projection,
            literature_projection=literature_projection,
            verdicts=verdicts,
            latest_limit=latest_limit,
        )
        return ProjectionBundle(
            status=status,
            tasks=task_projection,
            routes=route_projection,
            task_graphs=task_graph_projection,
            feedback=feedback_projection,
            literature=literature_projection,
            task_queue=task_queue,
            research_memory=research_memory,
        )


def ledger_artifacts(ledger_data: dict[str, Any]) -> list[dict[str, Any]]:
    artifacts = ledger_data.get("artifacts", [])
    if not isinstance(artifacts, list):
        return []
    return [artifact for artifact in artifacts if isinstance(artifact, dict)]


def artifact_counts(artifacts: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(str(artifact.get("artifact_type", "unknown")) for artifact in artifacts)
    return dict(sorted(counts.items()))


def build_status_projection(
    *,
    ledger_data: dict[str, Any],
    artifacts: list[dict[str, Any]],
    task_projection: list[dict[str, Any]],
    route_projection: list[dict[str, Any]],
    feedback_projection: list[dict[str, Any]],
    literature_projection: list[dict[str, Any]],
    verdicts: list[dict[str, Any]],
    latest_limit: int = 5,
) -> dict[str, Any]:
    propositions = [
        artifact
        for artifact in artifacts
        if artifact.get("artifact_type") == str(ArtifactType.PROPOSITION)
    ]
    task_statuses = Counter(str(task.get("status", "unknown")) for task in task_projection)
    route_statuses = Counter(str(route.get("status", "unknown")) for route in route_projection)
    verdict_statuses = Counter(str(verdict.get("payload", {}).get("status", "unknown")) for verdict in verdicts)
    feedback_counts = Counter("blocking" if item.get("blocking") else "nonblocking" for item in feedback_projection)
    literature_counts = Counter(str(item.get("novelty_risk", "unknown")) for item in literature_projection)
    latest_artifacts = artifacts[-latest_limit:] if latest_limit > 0 else []

    return {
        "architecture": ledger_data.get("architecture", "unknown"),
        "schema_version": ledger_data.get("schema_version", "unknown"),
        "state_model": ledger_data.get("state_model", "unknown"),
        "total_artifacts": len(artifacts),
        "artifact_counts": artifact_counts(artifacts),
        "propositions": [
            {
                "artifact_id": proposition.get("artifact_id"),
                "proposition_id": proposition.get("payload", {}).get("proposition_id"),
                "status": proposition.get("payload", {}).get("status", "unknown"),
                "statement": proposition.get("payload", {}).get("statement", ""),
            }
            for proposition in propositions
        ],
        "route_statuses": dict(sorted(route_statuses.items())),
        "routes": route_projection,
        "task_statuses": dict(sorted(task_statuses.items())),
        "tasks": task_projection,
        "feedback_counts": dict(sorted(feedback_counts.items())),
        "feedback": feedback_projection,
        "literature_counts": dict(sorted(literature_counts.items())),
        "literature": literature_projection,
        "verdict_statuses": dict(sorted(verdict_statuses.items())),
        "latest_artifacts": [
            {
                "artifact_id": artifact.get("artifact_id"),
                "artifact_type": artifact.get("artifact_type"),
                "created_by": artifact.get("created_by"),
                "created_at": artifact.get("created_at"),
            }
            for artifact in latest_artifacts
        ],
    }


def project_routes(
    routes: list[dict[str, Any]],
    route_status_updates: list[dict[str, Any]],
    verdicts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    latest_by_route_id: dict[str, dict[str, Any]] = {}
    for update in route_status_updates:
        payload = update.get("payload", {})
        if not isinstance(payload, dict):
            continue
        route_id = str(payload.get("route_id") or "")
        if route_id:
            latest_by_route_id[route_id] = update

    verdict_by_route_id: dict[str, dict[str, Any]] = {}
    for verdict in verdicts:
        payload = verdict.get("payload", {})
        if not isinstance(payload, dict):
            continue
        if payload.get("target_type") == "route" and payload.get("target_id"):
            verdict_by_route_id[str(payload["target_id"])] = verdict

    projection = []
    for route in routes:
        payload = route.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        route_id = str(payload.get("route_id") or route.get("artifact_id") or "")
        latest = latest_by_route_id.get(route_id, {})
        latest_payload = latest.get("payload", {}) if isinstance(latest.get("payload"), dict) else {}
        verdict = verdict_by_route_id.get(route_id, {})
        verdict_payload = verdict.get("payload", {}) if isinstance(verdict.get("payload"), dict) else {}
        status = latest_payload.get("status")
        status_source = latest.get("artifact_id")
        if status is None and verdict_payload:
            status = route_status_from_verdict(str(verdict_payload.get("status", "")))
            status_source = verdict.get("artifact_id")
        projection.append(
            {
                "artifact_id": route.get("artifact_id"),
                "route_id": route_id,
                "kind": payload.get("kind"),
                "title": payload.get("title"),
                "status": status or payload.get("status", "unknown"),
                "latest_status_artifact_id": status_source,
                "verdict_refs": latest_payload.get(
                    "verdict_refs",
                    [verdict.get("artifact_id")] if verdict else [],
                ),
            }
        )
    return projection


def route_status_from_verdict(verdict_status: str) -> str:
    if verdict_status in {"valid", "proved"}:
        return "succeeded"
    if verdict_status in {"invalid", "refuted"}:
        return "failed"
    if verdict_status in {"blocked", "needs_fallback"}:
        return "blocked"
    return "proposed"


def project_tasks(
    tasks: list[dict[str, Any]],
    task_status_updates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    latest_by_task_id: dict[str, dict[str, Any]] = {}
    for update in task_status_updates:
        payload = update.get("payload", {})
        if not isinstance(payload, dict):
            continue
        task_id = str(payload.get("task_id") or "")
        if task_id:
            latest_by_task_id[task_id] = update

    projection = []
    for task in tasks:
        payload = task.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        task_id = str(payload.get("task_id") or task.get("artifact_id") or "")
        latest = latest_by_task_id.get(task_id, {})
        latest_payload = latest.get("payload", {}) if isinstance(latest.get("payload"), dict) else {}
        projection.append(
            {
                "artifact_id": task.get("artifact_id"),
                "task_id": task_id,
                "route_id": payload.get("route_id"),
                "task_graph_id": payload.get("task_graph_id"),
                "assigned_worker_type": payload.get("assigned_worker_type"),
                "owner": payload.get("owner"),
                "status": latest_payload.get("status", payload.get("status", "unknown")),
                "latest_status_artifact_id": latest.get("artifact_id"),
                "output_refs": latest_payload.get("output_refs", []),
                "depends_on": list(payload.get("depends_on") or []),
                "input_refs": list(payload.get("input_refs") or []),
            }
        )
    return projection


def project_task_graphs(task_graphs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    projection = []
    for graph in task_graphs:
        payload = graph.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        projection.append(
            {
                "artifact_id": graph.get("artifact_id"),
                "task_graph_id": payload.get("task_graph_id") or graph.get("artifact_id"),
                "proposition_id": payload.get("proposition_id"),
                "route_id": payload.get("route_id"),
                "graph_status": payload.get("graph_status", "unknown"),
                "node_count": len(payload.get("nodes", [])) if isinstance(payload.get("nodes", []), list) else 0,
                "edge_count": len(payload.get("edges", [])) if isinstance(payload.get("edges", []), list) else 0,
                "stop_conditions": list(payload.get("stop_conditions") or []),
            }
        )
    return projection


def project_feedback(feedback_requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    projection = []
    for feedback in feedback_requests:
        payload = feedback.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        severity = str(payload.get("severity") or "medium")
        blocking = bool(payload.get("blocking") is True or severity == "blocking")
        feedback_id = str(payload.get("feedback_id") or feedback.get("artifact_id") or "")
        route_id = payload.get("route_id")
        task_id = payload.get("task_id")
        blocks_route_ids = _string_list(payload.get("blocks_route_ids"))
        blocks_task_ids = _string_list(payload.get("blocks_task_ids"))
        if route_id:
            blocks_route_ids.append(str(route_id))
        if task_id:
            blocks_task_ids.append(str(task_id))
        projection.append(
            {
                "artifact_id": feedback.get("artifact_id"),
                "feedback_id": feedback_id,
                "request_type": payload.get("request_type"),
                "severity": severity,
                "blocking": blocking,
                "status": payload.get("status", "open"),
                "route_id": route_id,
                "task_id": task_id,
                "source_key": payload.get("source_key"),
                "source_qualified_item_id": payload.get("source_qualified_item_id") or payload.get("item_id"),
                "blocks_route_ids": sorted(set(blocks_route_ids)),
                "blocks_task_ids": sorted(set(blocks_task_ids)),
                "reason": payload.get("reason", ""),
            }
        )
    return projection


def project_literature_search(literature_searches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    projection = []
    for artifact in literature_searches:
        payload = artifact.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        candidate_papers = payload.get("candidate_papers", [])
        citation_neighbors = payload.get("citation_neighbors", [])
        possible_variants = payload.get("possible_variants", [])
        possible_counterexample_leads = payload.get("possible_counterexample_leads", [])
        reading_leads = payload.get("reading_leads", [])
        proof_strategy_leads = payload.get("proof_strategy_leads", [])
        query_variants = payload.get("query_variants", [])
        if not isinstance(candidate_papers, list):
            candidate_papers = []
        if not isinstance(citation_neighbors, list):
            citation_neighbors = []
        if not isinstance(possible_variants, list):
            possible_variants = []
        if not isinstance(possible_counterexample_leads, list):
            possible_counterexample_leads = []
        if not isinstance(reading_leads, list):
            reading_leads = []
        if not isinstance(proof_strategy_leads, list):
            proof_strategy_leads = []
        if not isinstance(query_variants, list):
            query_variants = []
        relevance = literature_relevance_summary(candidate_papers)
        projection.append(
            {
                "artifact_id": artifact.get("artifact_id"),
                "search_id": payload.get("search_id") or artifact.get("artifact_id"),
                "route_id": payload.get("route_id"),
                "target_claim_id": payload.get("target_claim_id"),
                "metadata_only": payload.get("metadata_only") is True,
                "source_payload_included": payload.get("source_payload_included") is True,
                "external_api_used": payload.get("external_api_used") is True,
                "backend": payload.get("backend", ""),
                "backend_error": payload.get("backend_error", ""),
                "source_support_label": payload.get("source_support_label", "unknown"),
                "candidate_count": len(candidate_papers),
                "citation_neighbor_count": len(citation_neighbors),
                "query_variant_count": len(query_variants),
                "reading_lead_count": len(reading_leads),
                "proof_strategy_lead_count": len(proof_strategy_leads),
                "high_priority_reading_lead_count": _high_priority_reading_lead_count(reading_leads),
                "top_reading_lead_ids": _top_reading_lead_ids(reading_leads),
                "possible_variant_count": len(possible_variants),
                "possible_counterexample_lead_count": len(possible_counterexample_leads),
                "max_relevance_score": relevance["max_relevance_score"],
                "high_relevance_candidate_count": relevance["high_relevance_candidate_count"],
                "low_relevance_only": relevance["low_relevance_only"],
                "top_candidate_ids": relevance["top_candidate_ids"],
                "candidate_review_refs": relevance["candidate_review_refs"],
                "quality_decision": literature_quality_decision(payload, relevance),
                "novelty_risk": payload.get("novelty_risk", "unknown"),
                "recommended_task_types": literature_recommended_task_types(payload, relevance),
            }
        )
    return projection


def project_research_memory(
    *,
    proof_attempts: list[dict[str, Any]],
    counterexamples: list[dict[str, Any]],
    objections: list[dict[str, Any]],
    verdicts: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    route_projection: list[dict[str, Any]],
    literature_projection: list[dict[str, Any]],
    feedback_projection: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a compact, source-neutral memory view for later campaign turns."""

    blocker_counts: Counter[str] = Counter()
    for artifact in [*proof_attempts, *objections, *verdicts]:
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        for key in ("failure_diagnostics", "blocking_issues", "details"):
            for item in _string_list(payload.get(key)):
                blocker_counts[item] += 1
        summary = str(payload.get("summary") or "").strip()
        if summary:
            blocker_counts[summary] += 1

    proof_memory = []
    for artifact in proof_attempts:
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        proof_steps = payload.get("proof_steps", [])
        if not isinstance(proof_steps, list):
            proof_steps = []
        diagnostics = _string_list(payload.get("failure_diagnostics"))
        proof_memory.append(
            {
                "artifact_id": artifact.get("artifact_id"),
                "route_id": payload.get("route_id"),
                "status": payload.get("status", "unknown"),
                "step_count": len(proof_steps),
                "required_lemmas": _string_list(payload.get("required_lemmas")),
                "failure_diagnostics": diagnostics,
                "quality": {
                    "has_steps": bool(proof_steps),
                    "has_failure_diagnostics": bool(diagnostics),
                    "uses_evidence_refs": bool(_artifact_evidence_refs(payload, proof_steps)),
                },
            }
        )

    counterexample_memory = []
    for artifact in counterexamples:
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        counterexample_memory.append(
            {
                "artifact_id": artifact.get("artifact_id"),
                "route_id": payload.get("route_id"),
                "status": payload.get("status", "unknown"),
                "construction_handle": payload.get("construction_handle", ""),
                "failed_attempts": _string_list(payload.get("failed_attempts")),
            }
        )

    latest_verdict_payload = (
        verdicts[-1].get("payload", {}) if verdicts and isinstance(verdicts[-1].get("payload"), dict) else {}
    )
    support_by_label = Counter(
        str((artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}).get("provenance_label") or "unknown")
        for artifact in evidence
    )
    latest_literature = literature_projection[-1] if literature_projection else {}
    recurring = [
        {"text": text, "count": count}
        for text, count in blocker_counts.most_common(8)
    ]
    unresolved_gap_count = sum(item["count"] for item in recurring)
    return {
        "schema_version": 1,
        "projection_type": "research_memory",
        "route_history": [
            {
                "route_id": route.get("route_id"),
                "status": route.get("status"),
                "latest_status_artifact_id": route.get("latest_status_artifact_id"),
            }
            for route in route_projection
        ],
        "proof_attempts": proof_memory,
        "counterexample_searches": counterexample_memory,
        "recurring_blockers": recurring,
        "latest_required_actions": _string_list(latest_verdict_payload.get("required_next_tasks")),
        "latest_verdict_status": latest_verdict_payload.get("status", "none"),
        "evidence_support": {
            "artifact_count": len(evidence),
            "by_provenance_label": dict(sorted(support_by_label.items())),
            "latest_refs": [
                str(artifact.get("artifact_id") or "")
                for artifact in evidence[-5:]
                if artifact.get("artifact_id")
            ],
        },
        "literature_signals": {
            "latest_artifact_id": latest_literature.get("artifact_id", ""),
            "quality_decision": latest_literature.get("quality_decision", "none"),
            "recommended_task_types": list(latest_literature.get("recommended_task_types") or []),
            "high_relevance_candidate_count": latest_literature.get("high_relevance_candidate_count", 0),
            "possible_variant_count": latest_literature.get("possible_variant_count", 0),
            "possible_counterexample_lead_count": latest_literature.get("possible_counterexample_lead_count", 0),
        },
        "feedback_signals": {
            "blocking_count": sum(1 for item in feedback_projection if item.get("blocking")),
            "nonblocking_count": sum(1 for item in feedback_projection if not item.get("blocking")),
        },
        "quality_signals": {
            "attempted_proof_count": len(proof_attempts),
            "counterexample_search_count": len(counterexamples),
            "objection_count": len(objections),
            "unresolved_gap_count": unresolved_gap_count,
            "failed_or_superseded_route_ids": [
                str(route.get("route_id") or "")
                for route in route_projection
                if route.get("status") in {"failed", "blocked", "superseded"}
            ],
        },
    }


def compact_research_memory(memory: dict[str, Any], *, blocker_limit: int = 5) -> dict[str, Any]:
    """Return a bounded worker-safe digest of the research memory projection."""

    return {
        "schema_version": 1,
        "projection_type": "compact_research_memory",
        "latest_verdict_status": memory.get("latest_verdict_status", "none"),
        "latest_required_actions": list(memory.get("latest_required_actions") or []),
        "recurring_blockers": list(memory.get("recurring_blockers") or [])[:blocker_limit],
        "quality_signals": dict(memory.get("quality_signals") or {}),
        "latest_proof_attempt_refs": [
            str(item.get("artifact_id") or "")
            for item in list(memory.get("proof_attempts") or [])[-3:]
            if item.get("artifact_id")
        ],
        "latest_counterexample_refs": [
            str(item.get("artifact_id") or "")
            for item in list(memory.get("counterexample_searches") or [])[-3:]
            if item.get("artifact_id")
        ],
        "failed_or_superseded_route_ids": list(
            (memory.get("quality_signals") or {}).get("failed_or_superseded_route_ids") or []
        ),
        "evidence_support": dict(memory.get("evidence_support") or {}),
        "literature_signals": dict(memory.get("literature_signals") or {}),
    }


def _artifact_evidence_refs(payload: dict[str, Any], proof_steps: list[Any]) -> list[str]:
    refs = _string_list(payload.get("evidence_refs"))
    for step in proof_steps:
        if isinstance(step, dict):
            refs.extend(_string_list(step.get("evidence_refs")))
    return list(dict.fromkeys(refs))


def literature_relevance_summary(candidate_papers: list[Any]) -> dict[str, Any]:
    candidates = [candidate for candidate in candidate_papers if isinstance(candidate, dict)]
    scored = sorted(
        candidates,
        key=lambda candidate: _int(candidate.get("relevance_score")),
        reverse=True,
    )
    max_score = _int(scored[0].get("relevance_score")) if scored else 0
    high_candidates = [candidate for candidate in scored if _is_high_relevance_candidate(candidate)]
    return {
        "max_relevance_score": max_score,
        "high_relevance_candidate_count": len(high_candidates),
        "low_relevance_only": bool(candidates) and not high_candidates,
        "top_candidate_ids": [str(candidate.get("candidate_id") or "") for candidate in scored[:3] if candidate.get("candidate_id")],
        "candidate_review_refs": [_candidate_review_ref(candidate) for candidate in high_candidates[:3]],
    }


def _high_priority_reading_lead_count(reading_leads: list[Any]) -> int:
    return sum(
        1
        for lead in reading_leads
        if isinstance(lead, dict) and str(lead.get("priority") or "").lower() in {"high", "urgent"}
    )


def _top_reading_lead_ids(reading_leads: list[Any]) -> list[str]:
    ranked = [lead for lead in reading_leads if isinstance(lead, dict)]
    priority_rank = {"urgent": 3, "high": 2, "medium": 1, "low": 0}
    ranked.sort(key=lambda lead: priority_rank.get(str(lead.get("priority") or "").lower(), 0), reverse=True)
    return [str(lead.get("lead_id") or lead.get("candidate_id") or "") for lead in ranked[:5] if lead.get("lead_id") or lead.get("candidate_id")]


def literature_quality_decision(payload: dict[str, Any], relevance: dict[str, Any]) -> str:
    if payload.get("backend_error"):
        return "retry_backend"
    if relevance.get("high_relevance_candidate_count", 0) > 0:
        return "review_high_relevance_candidates"
    candidate_papers = payload.get("candidate_papers", [])
    if candidate_papers:
        return "refine_low_relevance_search"
    if payload.get("query_variants"):
        return "run_followup_search"
    return "no_literature_signal"


def literature_recommended_task_types(payload: dict[str, Any], relevance: dict[str, Any] | None = None) -> list[str]:
    relevance = relevance or literature_relevance_summary(payload.get("candidate_papers", []))
    recommended: list[str] = []
    novelty_risk = str(payload.get("novelty_risk") or "").lower()
    quality_decision = literature_quality_decision(payload, relevance)
    if quality_decision == "review_high_relevance_candidates":
        recommended.append("literature_candidate_review")
    if quality_decision in {"retry_backend", "refine_low_relevance_search", "run_followup_search"}:
        recommended.append("literature_search_worker")
    if payload.get("reading_leads") or payload.get("proof_strategy_leads"):
        recommended.append("proof_worker")
        recommended.append("skeptic_worker")
    if novelty_risk in {
        "high",
        "medium",
        "known_result_risk",
        "unknown_without_external_metadata_search",
        "unknown_backend_error",
    }:
        recommended.append("human_novelty_review")
    if payload.get("possible_variants"):
        recommended.append("definition_assumption_auditor")
    if payload.get("possible_counterexample_leads"):
        recommended.append("counterexample_worker")
    return sorted(set(recommended))


def _is_high_relevance_candidate(candidate: dict[str, Any]) -> bool:
    score = _int(candidate.get("relevance_score"))
    matched_terms = candidate.get("matched_terms", [])
    matched_count = len(matched_terms) if isinstance(matched_terms, list) else 0
    query_source = str(candidate.get("query_source") or "")
    title = str(candidate.get("title") or "")
    return score >= 7 or (matched_count >= 2 and _has_contiguous_match(title, query_source))


def _candidate_review_ref(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": str(candidate.get("candidate_id") or ""),
        "title": str(candidate.get("title") or ""),
        "source": str(candidate.get("source") or ""),
        "paper_id": str(candidate.get("paper_id") or ""),
        "url": str(candidate.get("url") or ""),
        "doi": str(candidate.get("doi") or ""),
        "query_source": str(candidate.get("query_source") or ""),
        "relevance_score": _int(candidate.get("relevance_score")),
        "matched_terms": [str(item) for item in candidate.get("matched_terms", [])]
        if isinstance(candidate.get("matched_terms"), list)
        else [],
        "support_status": str(candidate.get("support_status") or ""),
    }


def _has_contiguous_match(title: str, query: str) -> bool:
    title_tokens = _projection_terms(title)
    query_tokens = _projection_terms(query)
    if len(query_tokens) < 2:
        return False
    title_joined = " ".join(title_tokens)
    for index in range(len(query_tokens) - 1):
        phrase = f"{query_tokens[index]} {query_tokens[index + 1]}"
        if phrase in title_joined:
            return True
    return False


def _projection_terms(value: str) -> list[str]:
    terms = []
    for token in str(value).replace("_", " ").replace("-", " ").split():
        cleaned = "".join(ch.lower() for ch in token if ch.isalnum())
        if len(cleaned) >= 3:
            terms.append(cleaned)
    return terms


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def project_task_queue(
    task_artifacts: list[dict[str, Any]],
    task_projection: list[dict[str, Any]],
    feedback_projection: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    feedback_projection = feedback_projection or []
    completed_ids = {
        str(task["task_id"])
        for task in task_projection
        if task.get("task_id") and task.get("status") == "completed"
    }
    blocked_task_ids = {
        task_id
        for feedback in feedback_projection
        if feedback.get("blocking")
        for task_id in _string_list(feedback.get("blocks_task_ids"))
    }
    blocked_route_ids = {
        route_id
        for feedback in feedback_projection
        if feedback.get("blocking")
        for route_id in _string_list(feedback.get("blocks_route_ids"))
    }
    ready_ids = set()
    for task in task_projection:
        task_id = str(task.get("task_id") or "")
        if not task_id or task.get("status") != "pending":
            continue
        if task_id in blocked_task_ids or str(task.get("route_id") or "") in blocked_route_ids:
            continue
        dependencies = [str(item) for item in task.get("depends_on", [])]
        if all(dependency in completed_ids for dependency in dependencies):
            ready_ids.add(task_id)
    return [
        task
        for task in task_artifacts
        if _task_identity(task) in ready_ids
    ]


def _task_identity(task: dict[str, Any]) -> str:
    payload = task.get("payload", {})
    if not isinstance(payload, dict):
        payload = {}
    return str(payload.get("task_id") or task.get("artifact_id") or "")


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if item is not None and str(item).strip()]
