"""Minimal StrategyPlanner skeleton for UniLab task graphs.

This is not proof intelligence.  It turns a selected route into a deterministic
TaskGraph plus concrete controller-owned task artifacts so the rest of UniLab
can exercise graph-driven scheduling.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .schema import ProvenanceLabel, Route, TaskGraph
from .templates import WorkerType, build_task_template


ALLOWED_LITERATURE_REVIEW_LABELS = {
    "same_claim",
    "variant",
    "background",
    "counterexample_lead",
    "noise",
    "needs_followup_search",
}

REFEREE_ACTION_PROOF_REVISION = "proof_revision"
REFEREE_ACTION_LKB_RETRIEVAL = "lkb_retrieval"
REFEREE_ACTION_DEFINITION_AUDIT = "definition_assumption_audit"
REFEREE_ACTION_COUNTEREXAMPLE_SEARCH = "counterexample_search"
REFEREE_ACTION_SKEPTIC_REVIEW = "skeptic_review"
REFEREE_ACTION_ROUTE_REVISION = "route_strategy_revision"
REFEREE_ACTION_LITERATURE_SEARCH = "literature_search"
REFEREE_ACTION_HUMAN_REVIEW = "human_mathematical_review"

REFEREE_ACTION_IDS = {
    REFEREE_ACTION_PROOF_REVISION,
    REFEREE_ACTION_LKB_RETRIEVAL,
    REFEREE_ACTION_DEFINITION_AUDIT,
    REFEREE_ACTION_COUNTEREXAMPLE_SEARCH,
    REFEREE_ACTION_SKEPTIC_REVIEW,
    REFEREE_ACTION_ROUTE_REVISION,
    REFEREE_ACTION_LITERATURE_SEARCH,
    REFEREE_ACTION_HUMAN_REVIEW,
}

_REFEREE_ACTION_ALIASES = {
    "proof_worker_revision": REFEREE_ACTION_PROOF_REVISION,
    "real_subagent_proof_worker": REFEREE_ACTION_PROOF_REVISION,
    "lkb_retrieval_dereference_worker": REFEREE_ACTION_LKB_RETRIEVAL,
    "real_lkb_worker": REFEREE_ACTION_LKB_RETRIEVAL,
    "definition_assumption_auditor": REFEREE_ACTION_DEFINITION_AUDIT,
    "counterexample_worker": REFEREE_ACTION_COUNTEREXAMPLE_SEARCH,
    "skeptic_worker": REFEREE_ACTION_SKEPTIC_REVIEW,
    "literature_search_worker": REFEREE_ACTION_LITERATURE_SEARCH,
    "strategy_revision": REFEREE_ACTION_ROUTE_REVISION,
    "alternative_route": REFEREE_ACTION_ROUTE_REVISION,
    "referee": "",
    "referee_review": "",
    "final_referee_review": "",
}


@dataclass(frozen=True)
class StrategyPlan:
    task_graph: dict[str, Any]
    tasks: list[dict[str, Any]]


def canonical_referee_actions(verdict_payload: dict[str, Any]) -> list[str]:
    """Normalize referee requests to the stable StrategyPlanner action ontology."""

    raw_actions = verdict_payload.get("required_next_tasks", [])
    if not isinstance(raw_actions, list):
        raw_actions = []
    actions: list[str] = []
    for raw_action in raw_actions:
        normalized = str(raw_action or "").strip().lower().replace("-", "_").replace(" ", "_")
        action = normalized if normalized in REFEREE_ACTION_IDS else _REFEREE_ACTION_ALIASES.get(normalized)
        if action and action not in actions:
            actions.append(action)
    if actions:
        return actions

    status = str(verdict_payload.get("status") or "")
    defaults = {
        "inconclusive": [REFEREE_ACTION_PROOF_REVISION, REFEREE_ACTION_SKEPTIC_REVIEW],
        "needs_more_evidence": [REFEREE_ACTION_LKB_RETRIEVAL, REFEREE_ACTION_PROOF_REVISION],
        "needs_assumption_change": [
            REFEREE_ACTION_DEFINITION_AUDIT,
            REFEREE_ACTION_PROOF_REVISION,
            REFEREE_ACTION_SKEPTIC_REVIEW,
        ],
        "needs_human_decision": [REFEREE_ACTION_HUMAN_REVIEW],
    }
    return list(defaults.get(status, []))


def build_referee_directed_route(
    *,
    proposition_id: str,
    prior_route_id: str,
    route_id: str,
    verdict_payload: dict[str, Any],
) -> dict[str, Any]:
    """Create a source-neutral alternative route from referee diagnostics."""

    blocking_issues = verdict_payload.get("blocking_issues", [])
    if not isinstance(blocking_issues, list):
        blocking_issues = []
    rationale = str(verdict_payload.get("rationale") or "").strip()
    issue_summary = "; ".join(str(item) for item in blocking_issues[:3] if str(item).strip())
    if issue_summary:
        rationale = f"{rationale} Address prior route blockers: {issue_summary}".strip()
    return Route(
        proposition_id=proposition_id,
        kind="proof",
        title="Referee-directed alternative research route",
        rationale=rationale or "Revise the prior route using the latest referee diagnostics.",
        target_claim_ids=[proposition_id],
        dependencies=[prior_route_id],
        status="proposed",
        priority="high",
        provenance_label=ProvenanceLabel.CONJECTURAL,
        route_id=route_id,
    ).artifact().to_dict()


def plan_campaign_referee_response_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    prior_verdict_id: str,
    verdict_payload: dict[str, Any],
    sequence: int,
    latest_artifact_refs: list[str] | None = None,
    literature_search_enabled: bool = False,
    research_memory_digest: dict[str, Any] | None = None,
) -> StrategyPlan:
    """Compile referee actions into the next bounded worker task graph."""

    actions = canonical_referee_actions(verdict_payload)
    executable_actions = [action for action in actions if action != REFEREE_ACTION_HUMAN_REVIEW]
    if REFEREE_ACTION_ROUTE_REVISION in executable_actions:
        executable_actions.remove(REFEREE_ACTION_ROUTE_REVISION)
        if REFEREE_ACTION_PROOF_REVISION not in executable_actions:
            executable_actions.append(REFEREE_ACTION_PROOF_REVISION)
    if not literature_search_enabled:
        executable_actions = [
            action for action in executable_actions if action != REFEREE_ACTION_LITERATURE_SEARCH
        ]

    prefix = f"task-campaign-followup-{sequence}"
    common_refs = [
        proposition_id,
        route_id,
        prior_verdict_id,
        *(latest_artifact_refs or []),
    ]
    tasks: list[dict[str, Any]] = []
    task_by_action: dict[str, dict[str, Any]] = {}
    action_specs = [
        (
            REFEREE_ACTION_LKB_RETRIEVAL,
            WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
            "Retrieve metadata-only LKB evidence requested by the latest referee.",
            "lkb",
        ),
        (
            REFEREE_ACTION_DEFINITION_AUDIT,
            WorkerType.DEFINITION_ASSUMPTION_AUDITOR,
            "Resolve the latest referee's definition, scope, quantifier, or assumption diagnostics.",
            "definition-audit",
        ),
        (
            REFEREE_ACTION_COUNTEREXAMPLE_SEARCH,
            WorkerType.COUNTEREXAMPLE_WORKER,
            "Test the latest referee's obstruction and counterexample diagnostics.",
            "counterexample",
        ),
        (
            REFEREE_ACTION_LITERATURE_SEARCH,
            WorkerType.LITERATURE_SEARCH_WORKER,
            "Run metadata-only literature discovery requested by the latest referee.",
            "literature",
        ),
        (
            REFEREE_ACTION_PROOF_REVISION,
            WorkerType.PROOF_WORKER,
            "Revise the proof using the latest referee diagnostics and completed follow-up artifacts.",
            "proof",
        ),
        (
            REFEREE_ACTION_SKEPTIC_REVIEW,
            WorkerType.SKEPTIC_WORKER,
            "Critique the revised route or latest proof using the latest referee diagnostics.",
            "skeptic",
        ),
    ]
    for action, worker_type, objective, suffix in action_specs:
        if action not in executable_actions:
            continue
        dependencies: list[str] = []
        if action == REFEREE_ACTION_PROOF_REVISION:
            dependencies = [
                _task_id(task_by_action[dependency])
                for dependency in (
                    REFEREE_ACTION_LKB_RETRIEVAL,
                    REFEREE_ACTION_DEFINITION_AUDIT,
                    REFEREE_ACTION_COUNTEREXAMPLE_SEARCH,
                    REFEREE_ACTION_LITERATURE_SEARCH,
                )
                if dependency in task_by_action
            ]
        elif action == REFEREE_ACTION_SKEPTIC_REVIEW and REFEREE_ACTION_PROOF_REVISION in task_by_action:
            dependencies = [_task_id(task_by_action[REFEREE_ACTION_PROOF_REVISION])]
        task = build_task_template(
            route_id=route_id,
            worker_type=worker_type,
            objective=objective,
            task_graph_id=task_graph_id,
            task_id=f"{prefix}-{suffix}",
            depends_on=dependencies,
            input_refs=list(dict.fromkeys(common_refs)),
        )
        task["payload"]["strategy_action"] = action
        task["payload"]["referee_verdict_ref"] = prior_verdict_id
        if research_memory_digest:
            task["payload"]["research_memory_digest"] = research_memory_digest
        tasks.append(task)
        task_by_action[action] = task

    if tasks:
        referee_dependencies = [_task_id(task) for task in tasks]
        referee_task = build_task_template(
            route_id=route_id,
            worker_type=WorkerType.REFEREE,
            objective="Adjudicate the route after completing the latest referee-directed follow-up graph.",
            task_graph_id=task_graph_id,
            task_id=f"{prefix}-referee",
            depends_on=referee_dependencies,
            input_refs=list(dict.fromkeys([*common_refs, *referee_dependencies])),
        )
        referee_task["payload"]["strategy_action"] = "referee_reassessment"
        if research_memory_digest:
            referee_task["payload"]["research_memory_digest"] = research_memory_digest
        tasks.append(referee_task)

    internal_ids = {_task_id(task) for task in tasks}
    edges = [
        {"from": dependency, "to": _task_id(task), "kind": "referee_response_dependency"}
        for task in tasks
        for dependency in task["payload"].get("depends_on", [])
        if dependency in internal_ids
    ]
    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=tasks,
        edges=edges,
        stop_conditions=["referee_verdict", "proved", "refuted", "needs_human_decision"],
    )
    graph["payload"]["strategy_source_verdict_id"] = prior_verdict_id
    graph["payload"]["strategy_actions"] = actions
    if research_memory_digest:
        graph["payload"]["research_memory_digest"] = research_memory_digest
    return StrategyPlan(task_graph=graph, tasks=tasks)


def plan_direct_proof_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    proof_task_id: str,
    proof_objective: str,
    referee_task_id: str | None = None,
    referee_objective: str | None = None,
    input_refs: list[str] | None = None,
) -> StrategyPlan:
    resolved_referee_task_id = referee_task_id or f"{proof_task_id}-referee"
    proof_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.PROOF_WORKER,
        objective=proof_objective,
        task_graph_id=task_graph_id,
        task_id=proof_task_id,
        input_refs=input_refs or [proposition_id, route_id],
    )
    referee_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.REFEREE,
        objective=referee_objective or "Review the proof worker output and produce a route verdict.",
        task_graph_id=task_graph_id,
        depends_on=[proof_task_id],
        task_id=resolved_referee_task_id,
        input_refs=[proposition_id, route_id, proof_task_id],
    )
    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=[proof_task, referee_task],
        edges=[{"from": proof_task_id, "to": resolved_referee_task_id, "kind": "verdict_dependency"}],
        stop_conditions=["referee_verdict", "route_refuted"],
    )
    return StrategyPlan(task_graph=graph, tasks=[proof_task, referee_task])


def plan_lkb_then_proof_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    lkb_task_id: str,
    proof_task_id: str,
    lkb_objective: str,
    proof_objective: str,
    referee_task_id: str | None = None,
    referee_objective: str | None = None,
    lkb_input_refs: list[str] | None = None,
    proof_input_refs: list[str] | None = None,
) -> StrategyPlan:
    resolved_referee_task_id = referee_task_id or f"{proof_task_id}-referee"
    lkb_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
        objective=lkb_objective,
        task_graph_id=task_graph_id,
        task_id=lkb_task_id,
        input_refs=lkb_input_refs or [proposition_id, route_id],
    )
    proof_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.PROOF_WORKER,
        objective=proof_objective,
        task_graph_id=task_graph_id,
        depends_on=[lkb_task_id],
        task_id=proof_task_id,
        input_refs=proof_input_refs or [proposition_id, route_id],
    )
    referee_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.REFEREE,
        objective=referee_objective or "Review the LKB-supported proof worker output and produce a route verdict.",
        task_graph_id=task_graph_id,
        depends_on=[proof_task_id],
        task_id=resolved_referee_task_id,
        input_refs=[proposition_id, route_id, proof_task_id],
    )
    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=[lkb_task, proof_task, referee_task],
        edges=[
            {"from": lkb_task_id, "to": proof_task_id, "kind": "evidence_dependency"},
            {"from": proof_task_id, "to": resolved_referee_task_id, "kind": "verdict_dependency"},
        ],
        stop_conditions=["lkb_blocker", "referee_verdict", "route_refuted"],
    )
    return StrategyPlan(task_graph=graph, tasks=[lkb_task, proof_task, referee_task])


def plan_campaign_revision_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    prior_referee_task_id: str = "task-campaign-referee",
) -> StrategyPlan:
    proof_task_id = "task-campaign-proof-revision"
    referee_task_id = "task-campaign-referee-final"
    proof_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.PROOF_WORKER,
        objective="Revise the proof route after the first referee verdict and localize remaining gaps.",
        task_graph_id=task_graph_id,
        task_id=proof_task_id,
        input_refs=[proposition_id, route_id, prior_referee_task_id],
    )
    referee_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.REFEREE,
        objective="Review the revised proof state and assign a conservative campaign outcome.",
        task_graph_id=task_graph_id,
        task_id=referee_task_id,
        depends_on=[proof_task_id],
        input_refs=[proposition_id, route_id, proof_task_id],
    )
    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=[proof_task, referee_task],
        edges=[{"from": proof_task_id, "to": referee_task_id, "kind": "verdict_dependency"}],
        stop_conditions=["referee_verdict", "needs_human_decision"],
    )
    return StrategyPlan(task_graph=graph, tasks=[proof_task, referee_task])


def plan_campaign_more_evidence_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    task_suffix: str = "",
) -> StrategyPlan:
    lkb_task_id = f"task-campaign-lkb-more-evidence{task_suffix}"
    referee_task_id = f"task-campaign-referee-more-evidence{task_suffix}"
    lkb_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
        objective="Retrieve additional metadata-only LKB evidence requested by the referee.",
        task_graph_id=task_graph_id,
        task_id=lkb_task_id,
        input_refs=[proposition_id, route_id],
    )
    referee_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.REFEREE,
        objective="Review the additional evidence and decide the next campaign state.",
        task_graph_id=task_graph_id,
        task_id=referee_task_id,
        depends_on=[lkb_task_id],
        input_refs=[proposition_id, route_id, lkb_task_id],
    )
    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=[lkb_task, referee_task],
        edges=[{"from": lkb_task_id, "to": referee_task_id, "kind": "evidence_dependency"}],
        stop_conditions=["additional_evidence_reviewed", "referee_verdict"],
    )
    return StrategyPlan(task_graph=graph, tasks=[lkb_task, referee_task])


def plan_campaign_required_lemma_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    proof_artifact_id: str,
    lemma_targets: list[dict[str, Any]],
    task_suffix: str = "",
) -> StrategyPlan:
    """Plan a bounded LKB-backed attempt to resolve proof-required lemmas."""

    if not lemma_targets:
        graph = _task_graph_artifact(
            proposition_id=proposition_id,
            route_id=route_id,
            task_graph_id=task_graph_id,
            tasks=[],
            edges=[],
            stop_conditions=["no_required_lemmas"],
        )
        graph["payload"]["strategy_source_proof_id"] = proof_artifact_id
        graph["payload"]["lemma_targets"] = []
        return StrategyPlan(task_graph=graph, tasks=[])

    lkb_task_id = f"task-campaign-lkb-required-lemmas{task_suffix}"
    proof_task_id = f"task-campaign-proof-required-lemmas{task_suffix}"
    referee_task_id = f"task-campaign-referee-required-lemmas{task_suffix}"
    input_refs = [proposition_id, route_id, proof_artifact_id]

    lkb_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
        objective="Retrieve metadata-only LKB evidence for proof-required lemma targets.",
        task_graph_id=task_graph_id,
        task_id=lkb_task_id,
        input_refs=input_refs,
    )
    lkb_task["payload"]["retrieval_targets"] = lemma_targets
    lkb_task["payload"]["strategy_action"] = "required_lemma_lkb_retrieval"
    lkb_task["payload"]["source_proof_attempt_ref"] = proof_artifact_id

    proof_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.PROOF_WORKER,
        objective="Attempt the required lemma derivations using retrieved LKB evidence before revising the main proof.",
        task_graph_id=task_graph_id,
        task_id=proof_task_id,
        depends_on=[lkb_task_id],
        input_refs=[*input_refs, lkb_task_id],
    )
    proof_task["payload"]["lemma_resolution_scope"] = {
        "source_proof_attempt_ref": proof_artifact_id,
        "lemma_targets": lemma_targets,
        "expected_result": "proof_attempt for required lemmas; do not repeat the main proof unless lemma progress is explicit",
        "metadata_only": True,
    }
    proof_task["payload"]["strategy_action"] = "required_lemma_proof_attempt"

    referee_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.REFEREE,
        objective="Review whether the required lemma attempt is usable by the main proof route.",
        task_graph_id=task_graph_id,
        task_id=referee_task_id,
        depends_on=[proof_task_id],
        input_refs=[*input_refs, lkb_task_id, proof_task_id],
    )
    referee_task["payload"]["lemma_resolution_scope"] = {
        "source_proof_attempt_ref": proof_artifact_id,
        "lemma_targets": lemma_targets,
        "verdict_scope": "required_lemma_resolution",
    }
    referee_task["payload"]["strategy_action"] = "required_lemma_referee_review"

    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=[lkb_task, proof_task, referee_task],
        edges=[
            {"from": lkb_task_id, "to": proof_task_id, "kind": "lemma_evidence_dependency"},
            {"from": proof_task_id, "to": referee_task_id, "kind": "lemma_verdict_dependency"},
        ],
        stop_conditions=["required_lemma_reviewed", "lemma_evidence_blocked", "referee_verdict"],
    )
    graph["payload"]["strategy_source_proof_id"] = proof_artifact_id
    graph["payload"]["strategy_actions"] = [
        "required_lemma_lkb_retrieval",
        "required_lemma_proof_attempt",
        "required_lemma_referee_review",
    ]
    graph["payload"]["lemma_targets"] = lemma_targets
    return StrategyPlan(task_graph=graph, tasks=[lkb_task, proof_task, referee_task])


def plan_campaign_assumption_review_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    task_suffix: str = "",
) -> StrategyPlan:
    audit_task_id = f"task-campaign-assumption-review{task_suffix}"
    referee_task_id = f"task-campaign-referee-assumption-review{task_suffix}"
    audit_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.DEFINITION_ASSUMPTION_AUDITOR,
        objective="Review the referee's assumption-change request and propose a bounded route repair.",
        task_graph_id=task_graph_id,
        task_id=audit_task_id,
        input_refs=[proposition_id, route_id],
    )
    referee_task = build_task_template(
        route_id=route_id,
        worker_type=WorkerType.REFEREE,
        objective="Review the assumption audit and decide whether the campaign can continue safely.",
        task_graph_id=task_graph_id,
        task_id=referee_task_id,
        depends_on=[audit_task_id],
        input_refs=[proposition_id, route_id, audit_task_id],
    )
    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=[audit_task, referee_task],
        edges=[{"from": audit_task_id, "to": referee_task_id, "kind": "assumption_review_dependency"}],
        stop_conditions=["assumption_reviewed", "referee_verdict"],
    )
    return StrategyPlan(task_graph=graph, tasks=[audit_task, referee_task])


def plan_literature_signal_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    literature_projection: list[dict[str, Any]],
) -> StrategyPlan:
    """Convert literature-search projections into bounded follow-up tasks.

    This is deterministic strategy plumbing, not mathematical judgment.  The
    returned tasks surface search signals for later workers and referees without
    treating literature-search artifacts as proof evidence.
    """

    latest = literature_projection[-1] if literature_projection else {}
    search_artifact_id = str(latest.get("artifact_id") or "")
    recommended = set(str(item) for item in latest.get("recommended_task_types", []) if item)
    tasks: list[dict[str, Any]] = []
    if "literature_candidate_review" in recommended:
        review_task = build_task_template(
            route_id=route_id,
            worker_type=WorkerType.LITERATURE_SEARCH_WORKER,
            objective=(
                "Review high-relevance literature candidate metadata and classify each candidate as same claim, "
                "variant, background, counterexample lead, or noise without using source text."
            ),
            task_graph_id=task_graph_id,
            task_id="task-campaign-literature-candidate-review",
            depends_on=["task-campaign-literature-search"],
            input_refs=[proposition_id, route_id, search_artifact_id],
        )
        review_task["payload"]["literature_review_scope"] = {
            "quality_decision": latest.get("quality_decision", ""),
            "max_relevance_score": latest.get("max_relevance_score", 0),
            "top_candidate_ids": list(latest.get("top_candidate_ids") or []),
            "candidate_review_refs": list(latest.get("candidate_review_refs") or []),
            "metadata_only": True,
            "source_payload_included": False,
            "allowed_review_labels": [
                "same_claim",
                "variant",
                "background",
                "counterexample_lead",
                "noise",
                "needs_followup_search",
            ],
        }
        tasks.append(review_task)
        graph = _task_graph_artifact(
            proposition_id=proposition_id,
            route_id=route_id,
            task_graph_id=task_graph_id,
            tasks=tasks,
            edges=[],
            stop_conditions=["literature_candidates_reviewed", "metadata_followup_required"],
        )
        return StrategyPlan(task_graph=graph, tasks=tasks)
    if "definition_assumption_auditor" in recommended:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.DEFINITION_ASSUMPTION_AUDITOR,
                objective="Review literature-search theorem-variant leads for definition, scope, and assumption changes.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-variant-audit",
                depends_on=["task-campaign-literature-search"],
                input_refs=[proposition_id, route_id, search_artifact_id],
            )
        )
    if "counterexample_worker" in recommended:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.COUNTEREXAMPLE_WORKER,
                objective="Review literature-search counterexample leads and localize obstruction classes.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-counterexample-review",
                depends_on=["task-campaign-literature-search"],
                input_refs=[proposition_id, route_id, search_artifact_id],
            )
        )
    if "literature_search_worker" in recommended:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.LITERATURE_SEARCH_WORKER,
                objective="Run a second metadata-only literature search pass for unresolved query variants.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-followup",
                depends_on=["task-campaign-literature-search"],
                input_refs=[proposition_id, route_id, search_artifact_id],
            )
        )
    if "human_novelty_review" in recommended:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.SKEPTIC_WORKER,
                objective="Assess novelty-risk literature signals and prepare a metadata-only human novelty review objection if needed.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-novelty-review",
                depends_on=[_task_id(task) for task in tasks] or ["task-campaign-literature-search"],
                input_refs=[proposition_id, route_id, search_artifact_id],
            )
        )
    internal_task_ids = {_task_id(task) for task in tasks}
    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=tasks,
        edges=[
            {"from": dependency, "to": _task_id(task), "kind": "literature_signal_dependency"}
            for task in tasks
            for dependency in task["payload"].get("depends_on", [])
            if dependency in internal_task_ids
        ],
        stop_conditions=["literature_signals_reviewed", "human_novelty_review_required"],
    )
    return StrategyPlan(task_graph=graph, tasks=tasks)


def plan_literature_candidate_review_response_task_graph(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    review_artifacts: list[dict[str, Any]],
) -> StrategyPlan:
    """Plan follow-up tasks from metadata-only literature candidate reviews."""

    outcomes = literature_review_outcomes(review_artifacts)
    if not outcomes:
        graph = _task_graph_artifact(
            proposition_id=proposition_id,
            route_id=route_id,
            task_graph_id=task_graph_id,
            tasks=[],
            edges=[],
            stop_conditions=["no_valid_literature_candidate_review"],
        )
        return StrategyPlan(task_graph=graph, tasks=[])
    review_artifact_ids = [
        str(artifact.get("artifact_id"))
        for artifact in review_artifacts
        if str(artifact.get("artifact_id") or "")
    ]
    input_refs = [proposition_id, route_id, *review_artifact_ids]
    labels = {str(outcome.get("review_label") or "") for outcome in outcomes}
    tasks: list[dict[str, Any]] = []

    if labels & {"same_claim", "variant"}:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.DEFINITION_ASSUMPTION_AUDITOR,
                objective="Audit candidate-review same-claim or variant labels for definition, scope, and assumption differences.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-reviewed-variant-audit",
                input_refs=input_refs,
            )
        )
    if "same_claim" in labels:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.SKEPTIC_WORKER,
                objective="Review same-claim literature candidate labels as metadata-only novelty risk; do not issue a verdict.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-reviewed-novelty",
                input_refs=input_refs,
            )
        )
    if "counterexample_lead" in labels:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.COUNTEREXAMPLE_WORKER,
                objective="Review literature candidate labels that indicate a metadata-only counterexample lead.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-reviewed-counterexample",
                input_refs=input_refs,
            )
        )
    if labels & {"noise", "needs_followup_search"} or not tasks:
        tasks.append(
            build_task_template(
                route_id=route_id,
                worker_type=WorkerType.LITERATURE_SEARCH_WORKER,
                objective="Run refined metadata-only literature search after candidate review classified prior results as noise or needing follow-up.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-literature-reviewed-followup",
                input_refs=input_refs,
            )
        )

    graph = _task_graph_artifact(
        proposition_id=proposition_id,
        route_id=route_id,
        task_graph_id=task_graph_id,
        tasks=tasks,
        edges=[],
        stop_conditions=["literature_candidate_review_processed", "metadata_followup_required"],
    )
    return StrategyPlan(task_graph=graph, tasks=tasks)


def literature_review_outcomes(review_artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    for artifact in review_artifacts:
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        review = payload.get("literature_candidate_review")
        if not isinstance(review, dict):
            continue
        raw_outcomes = review.get("candidate_outcomes", [])
        if not isinstance(raw_outcomes, list):
            continue
        for raw in raw_outcomes:
            if not isinstance(raw, dict):
                continue
            label = str(raw.get("review_label") or "")
            if label not in ALLOWED_LITERATURE_REVIEW_LABELS:
                continue
            outcomes.append(
                {
                    "candidate_id": str(raw.get("candidate_id") or ""),
                    "review_label": label,
                    "rationale": str(raw.get("rationale") or ""),
                }
            )
    return outcomes


def _task_graph_artifact(
    *,
    proposition_id: str,
    route_id: str,
    task_graph_id: str,
    tasks: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    stop_conditions: list[str],
) -> dict[str, Any]:
    nodes = []
    for task in tasks:
        payload = task["payload"]
        nodes.append(
            {
                "task_id": payload["task_id"],
                "worker_type": payload["assigned_worker_type"],
                "depends_on": list(payload.get("depends_on") or []),
                "expected_outputs": list(payload.get("expected_outputs") or []),
            }
        )
    return TaskGraph(
        proposition_id=proposition_id,
        route_id=route_id,
        nodes=nodes,
        edges=edges,
        stop_conditions=stop_conditions,
        task_graph_id=task_graph_id,
    ).artifact().to_dict()


def _task_id(task: dict[str, Any]) -> str:
    payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
    return str(payload.get("task_id") or task.get("artifact_id") or "")
