"""UniLab v2.0 research campaign loop.

The campaign runner is intentionally a thin orchestration layer over the
existing ledger, projection, controller, contract, and task graph primitives.
It supports bounded handoffs, spawned workers and synthetic offline smoke runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import json
import shlex
from urllib.parse import quote
from pathlib import Path
import shutil
from typing import Any

from .controller import append_scheduled_worker_outputs, find_task_by_id, schedule_pending_task
from .execution import (
    WorkerExecutionMode,
    WorkerExecutionStatus,
    execution_for_mode,
    load_worker_output,
    repair_spawned_worker_artifacts,
)
from .ledger import ProofLedger
from .projections import ProjectionBuilder, compact_research_memory
from .schema import (
    ActorType,
    Artifact,
    ArtifactType,
    ProvenanceLabel,
    RouteStatus,
    TaskGraph,
    make_id,
)
from .status import summarize_ledger
from .strategy import (
    REFEREE_ACTION_HUMAN_REVIEW,
    REFEREE_ACTION_ROUTE_REVISION,
    build_referee_directed_route,
    canonical_referee_actions,
    literature_review_outcomes,
    plan_campaign_assumption_review_task_graph,
    plan_campaign_more_evidence_task_graph,
    plan_campaign_required_lemma_task_graph,
    plan_campaign_referee_response_task_graph,
    plan_campaign_revision_task_graph,
    plan_literature_candidate_review_response_task_graph,
    plan_literature_signal_task_graph,
)
from .templates import WorkerType, build_artifact_template, build_task_template
from .validation import UniLabValidationError


class CampaignOutcome(StrEnum):
    PROVED = "proved"
    REFUTED = "refuted"
    BLOCKED = "blocked"
    INCONCLUSIVE = "inconclusive"
    NEEDS_MORE_EVIDENCE = "needs_more_evidence"
    NEEDS_ASSUMPTION_CHANGE = "needs_assumption_change"
    NEEDS_HUMAN_DECISION = "needs_human_decision"
    BUDGET_EXHAUSTED = "budget_exhausted"


class CampaignRunStatus(StrEnum):
    RUNNING = "running"
    AWAITING_WORKER_OUTPUT = "awaiting_worker_output"
    TERMINAL = "terminal"


@dataclass(frozen=True)
class PropositionInput:
    proposition_id: str
    title: str
    statement: str
    domain: str = "unknown"
    assumptions: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    desired_proof_style: str = ""
    source_constraints: list[str] = field(default_factory=list)
    lkb_item_id: str = ""
    lkb_source_key: str = ""
    lkb_card_id: str = ""
    proof_available: bool = False
    selected_from_lkb: bool = False


@dataclass(frozen=True)
class CampaignConfig:
    out_dir: Path
    lkb_root: Path | None = None
    proposition_file: Path | None = None
    proposition_text: str = ""
    proposition_title: str = ""
    proposition_id: str = ""
    proposition_domain: str = "unknown"
    proposition_assumptions: list[str] = field(default_factory=list)
    proposition_keywords: list[str] = field(default_factory=list)
    max_rounds: int = 5
    max_tasks: int = 20
    overwrite: bool = False
    worker_execution_mode: WorkerExecutionMode = WorkerExecutionMode.LOCAL_FALLBACK
    literature_search_enabled: bool = False
    literature_backend: str = "local_fallback"
    literature_max_results: int = 5
    literature_secrets_path: Path | None = None
    spawned_subagent_executor: Any | None = None


@dataclass
class CampaignState:
    proposition: PropositionInput
    route_id: str
    ledger: ProofLedger
    round_count: int = 0
    task_count: int = 0
    worker_roles_used: set[str] = field(default_factory=set)
    outcome: CampaignOutcome = CampaignOutcome.INCONCLUSIVE
    final_reason: str = ""
    lkb_context_pack_path: Path | None = None
    first_referee_seen: bool = False
    revision_appended: bool = False
    literature_response_appended: bool = False
    literature_review_response_appended: bool = False
    run_status: CampaignRunStatus = CampaignRunStatus.RUNNING
    awaiting_task_id: str = ""
    literature_search_enabled: bool = False


class CampaignRunner:
    """Run a private/local multi-round UniLab research campaign."""

    def __init__(self, config: CampaignConfig) -> None:
        self.config = config
        self.execution = execution_for_mode(
            config.worker_execution_mode,
            literature_backend=config.literature_backend,
            literature_max_results=config.literature_max_results,
            literature_secrets_path=config.literature_secrets_path,
            spawned_subagent_executor=config.spawned_subagent_executor,
        )
        self.out_dir = config.out_dir
        self.ledger_path = self.out_dir / "ledger.json"
        self.ledger_jsonl_path = self.out_dir / "ledger.jsonl"
        self.state_path = self.out_dir / "campaign-state.json"
        self.artifacts_dir = self.out_dir / "artifacts"
        self.worker_artifacts_dir = self.out_dir / "worker-artifacts"
        self.handoffs_dir = self.out_dir / "handoffs"
        self.projections_dir = self.out_dir / "projections"
        self.round_reports_dir = self.out_dir / "round-reports"
        self._collected_execution_records: list[dict[str, Any]] = []

    def run(self) -> dict[str, Any]:
        state = self.start()
        if self.config.worker_execution_mode == WorkerExecutionMode.HANDOFF:
            return self.step(state)
        return self.run_until_stop(state)

    def start(self) -> CampaignState:
        self._prepare_out_dir()
        proposition = load_proposition(
            proposition_file=self.config.proposition_file,
            proposition_text=self.config.proposition_text,
            proposition_title=self.config.proposition_title,
            proposition_id=self.config.proposition_id,
            proposition_domain=self.config.proposition_domain,
            proposition_assumptions=self.config.proposition_assumptions,
            proposition_keywords=self.config.proposition_keywords,
            lkb_root=self.config.lkb_root,
        )
        state = self._initialize_campaign(proposition)
        self._write_snapshot_outputs(state)
        return state

    def resume(self) -> CampaignState:
        return self._read_state()

    def step(self, state: CampaignState | None = None) -> dict[str, Any]:
        state = state or self._read_state()
        if self._is_terminal(state):
            state.run_status = CampaignRunStatus.TERMINAL
            self._write_snapshot_outputs(state)
            self._write_report(state)
            return self._result(state)
        if state.run_status == CampaignRunStatus.AWAITING_WORKER_OUTPUT:
            self._write_snapshot_outputs(state)
            self._write_report(state)
            return self._result(state)
        if state.round_count == 0 or not self._has_processed_current_round(state):
            state.round_count += 1
        processed = self._run_until_referee_or_awaiting(state)
        if not processed and not self._is_terminal(state):
            state.outcome = CampaignOutcome.NEEDS_HUMAN_DECISION
            state.final_reason = "No ready tasks remained and no conservative terminal proof/refutation was available."
            state.run_status = CampaignRunStatus.TERMINAL
        self._write_snapshot_outputs(state)
        self._write_report(state)
        return self._result(state)

    def run_until_stop(self, state: CampaignState | None = None) -> dict[str, Any]:
        state = state or self._read_state()

        while state.round_count < self.config.max_rounds and state.task_count < self.config.max_tasks:
            state.round_count += 1
            processed = self._run_until_referee_or_awaiting(state)
            self._write_snapshot_outputs(state)
            self._write_report(state)
            if state.run_status == CampaignRunStatus.AWAITING_WORKER_OUTPUT:
                break
            if self._is_terminal(state):
                break
            if not processed:
                state.outcome = CampaignOutcome.NEEDS_HUMAN_DECISION
                state.final_reason = "No ready tasks remained and no conservative terminal proof/refutation was available."
                state.run_status = CampaignRunStatus.TERMINAL
                break

        if not self._is_terminal(state) and state.run_status != CampaignRunStatus.AWAITING_WORKER_OUTPUT:
            state.outcome = CampaignOutcome.BUDGET_EXHAUSTED
            state.final_reason = "Campaign stopped after reaching the configured round or task budget."
            state.run_status = CampaignRunStatus.TERMINAL

        self._write_snapshot_outputs(state)
        self._write_report(state)
        return self._result(state)

    def collect(self, state: CampaignState | None = None, *, continue_after_collect: bool = True) -> dict[str, Any]:
        state = state or self._read_state()
        if state.run_status != CampaignRunStatus.AWAITING_WORKER_OUTPUT or not state.awaiting_task_id:
            raise UniLabValidationError("campaign is not awaiting worker output")
        spawn_request_path = self.out_dir / "spawn-requests" / f"{state.awaiting_task_id}.json"
        output_path = self.out_dir / "worker-output" / f"{state.awaiting_task_id}.json"
        if not spawn_request_path.exists():
            raise UniLabValidationError(f"missing spawn request: {spawn_request_path}")
        if not output_path.exists():
            raise UniLabValidationError(f"missing worker output: {output_path}")
        spawn_request = json.loads(spawn_request_path.read_text(encoding="utf-8"))
        output_artifacts = load_worker_output(output_path)
        schema_repairs: list[dict[str, Any]] = []
        if self.config.worker_execution_mode == WorkerExecutionMode.SPAWNED_SUBAGENT:
            output_artifacts, schema_repairs = repair_spawned_worker_artifacts(output_artifacts)
        for artifact in output_artifacts:
            artifact.setdefault("payload", {})
            if isinstance(artifact["payload"], dict):
                artifact["payload"].setdefault("worker_execution_mode", str(self.config.worker_execution_mode))
                artifact["payload"].setdefault("collected_via", "campaign_collect")
        append_scheduled_worker_outputs(
            ledger=state.ledger,
            spawn_request=spawn_request,
            output_artifacts=output_artifacts,
            task_status_id=f"task-status-{state.awaiting_task_id}-completed",
        )
        for artifact in output_artifacts:
            self._write_json(self.worker_artifacts_dir / f"{quote(artifact['artifact_id'], safe='')}.json", artifact)
        task = find_task_by_id(state.ledger.to_dict(), state.awaiting_task_id)
        task_payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        self._record_collected_worker_execution(
            task_id=state.awaiting_task_id,
            worker_type=str(task_payload.get("assigned_worker_type") or "unknown"),
            output_path=output_path,
            output_artifacts=output_artifacts,
            schema_repairs=schema_repairs,
        )
        state.worker_roles_used.add(str(task_payload.get("assigned_worker_type") or "unknown"))
        state.task_count += 1
        state.awaiting_task_id = ""
        state.run_status = CampaignRunStatus.RUNNING
        if task_payload.get("assigned_worker_type") == str(WorkerType.LITERATURE_SEARCH_WORKER):
            self._handle_literature_worker_progress(state, output_artifacts)
        if task_payload.get("assigned_worker_type") == str(WorkerType.PROOF_WORKER):
            self._handle_proof_worker_progress(state, task_payload=task_payload, output_artifacts=output_artifacts)
        if task_payload.get("assigned_worker_type") == str(WorkerType.REFEREE):
            self._handle_referee_progress(state, output_artifacts[0])
        self._write_snapshot_outputs(state)
        self._write_report(state)
        if continue_after_collect and not self._is_terminal(state):
            return self.step(state)
        return self._result(state)

    def _prepare_out_dir(self) -> None:
        if self.out_dir.exists() and any(self.out_dir.iterdir()):
            if not self.config.overwrite:
                raise FileExistsError(f"campaign output directory exists and is not empty: {self.out_dir}")
            if self.out_dir.is_symlink() or not (self.state_path.is_file() and self.ledger_path.is_file()):
                raise FileExistsError("overwrite requires an existing UniLab campaign directory")
            shutil.rmtree(self.out_dir)
        self._ensure_output_dirs()

    def _ensure_output_dirs(self) -> None:
        for path in (
            self.artifacts_dir,
            self.worker_artifacts_dir,
            self.handoffs_dir,
            self.projections_dir,
            self.round_reports_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def _initialize_campaign(self, proposition: PropositionInput) -> CampaignState:
        ledger = ProofLedger()
        route_id = "route-campaign-primary"
        state = CampaignState(
            proposition=proposition,
            route_id=route_id,
            ledger=ledger,
            literature_search_enabled=self.config.literature_search_enabled,
        )
        state.lkb_context_pack_path = context_pack_path_for_root(self.config.lkb_root)
        ledger.append(
            Artifact(
                artifact_id=proposition.proposition_id,
                artifact_type=ArtifactType.PROPOSITION,
                created_by=ActorType.SYSTEM,
                payload={
                    "proposition_id": proposition.proposition_id,
                    "title": proposition.title,
                    "statement": proposition.statement,
                    "domain": proposition.domain,
                    "known_assumptions": proposition.assumptions,
                    "keywords": proposition.keywords,
                    "desired_proof_style": proposition.desired_proof_style,
                    "source_constraints": proposition.source_constraints,
                    "lkb_item_id": proposition.lkb_item_id,
                    "lkb_source_key": proposition.lkb_source_key,
                    "lkb_card_id": proposition.lkb_card_id,
                    "selected_from_lkb": proposition.selected_from_lkb,
                    "status": "open",
                    "architecture": "UniLab v2.0",
                },
            )
        )
        route = build_artifact_template(
            artifact_type=ArtifactType.ROUTE,
            proposition_id=proposition.proposition_id,
            artifact_id=route_id,
        )
        route["payload"].update(
            {
                "title": "Primary LKB-grounded research route",
                "rationale": (
                    "Use local/private LKB metadata to gather evidence, audit definitions and assumptions, "
                    "attempt a proof route, search for obstructions, then ask a conservative referee to decide "
                    "whether the campaign can stop or needs another task graph."
                ),
                "target_claim_ids": [proposition.proposition_id],
                "priority": "high",
                "provenance_label": str(ProvenanceLabel.CONJECTURAL),
            }
        )
        ledger.append(route)
        self._write_json(self.artifacts_dir / "route.json", route)
        self._append_initial_task_graph(state)
        return state

    def _append_initial_task_graph(self, state: CampaignState) -> None:
        proposition_id = state.proposition.proposition_id
        task_graph_id = "task-graph-campaign-initial"
        tasks = [
            build_task_template(
                route_id=state.route_id,
                worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
                objective="Retrieve metadata-only LKB evidence refs for the campaign target.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-lkb",
                input_refs=[proposition_id, state.route_id],
            ),
            build_task_template(
                route_id=state.route_id,
                worker_type=WorkerType.DEFINITION_ASSUMPTION_AUDITOR,
                objective="Audit required definitions, notation, assumptions, and well-formedness risks.",
                task_graph_id=task_graph_id,
                task_id="task-campaign-definition-audit",
                input_refs=[proposition_id, state.route_id],
            ),
        ]
        if state.literature_search_enabled:
            tasks.append(
                build_task_template(
                    route_id=state.route_id,
                    worker_type=WorkerType.LITERATURE_SEARCH_WORKER,
                    objective=(
                        "Produce intelligence-first literature reading leads, theorem variants, novelty risks, "
                        "proof-strategy leads, and possible counterexample leads without storing source text."
                    ),
                    task_graph_id=task_graph_id,
                    task_id="task-campaign-literature-search",
                    depends_on=["task-campaign-definition-audit"],
                    input_refs=[proposition_id, state.route_id, "task-campaign-definition-audit"],
                )
            )
        external_discovery_deps = ["task-campaign-definition-audit"]
        counterexample_input_refs = [proposition_id, state.route_id]
        if state.literature_search_enabled:
            external_discovery_deps.append("task-campaign-literature-search")
            counterexample_input_refs.append("task-campaign-literature-search")
        proof_deps = ["task-campaign-lkb", "task-campaign-definition-audit"]
        proof_input_refs = [proposition_id, state.route_id]
        referee_deps = ["task-campaign-proof", "task-campaign-skeptic", "task-campaign-counterexample"]
        referee_input_refs = [proposition_id, state.route_id]
        if state.literature_search_enabled:
            proof_deps.append("task-campaign-literature-search")
            proof_input_refs.append("task-campaign-literature-search")
            referee_input_refs.append("task-campaign-literature-search")
        skeptic_input_refs = [proposition_id, state.route_id, "task-campaign-proof"]
        if state.literature_search_enabled:
            skeptic_input_refs.append("task-campaign-literature-search")
        tasks.extend(
            [
                build_task_template(
                    route_id=state.route_id,
                    worker_type=WorkerType.COUNTEREXAMPLE_WORKER,
                    objective="Search early for obstruction classes or counterexample candidates.",
                    task_graph_id=task_graph_id,
                    task_id="task-campaign-counterexample",
                    depends_on=external_discovery_deps,
                    input_refs=counterexample_input_refs,
                ),
                build_task_template(
                    route_id=state.route_id,
                    worker_type=WorkerType.PROOF_WORKER,
                    objective="Produce a structured proof attempt using evidence refs, audited assumptions, and literature reading leads as non-authoritative research context.",
                    task_graph_id=task_graph_id,
                    task_id="task-campaign-proof",
                    depends_on=proof_deps,
                    input_refs=proof_input_refs,
                ),
                build_task_template(
                    route_id=state.route_id,
                    worker_type=WorkerType.SKEPTIC_WORKER,
                    objective="Critique unsupported proof steps, definition mismatch, and evidence mismatch.",
                    task_graph_id=task_graph_id,
                    task_id="task-campaign-skeptic",
                    depends_on=["task-campaign-proof"],
                    input_refs=skeptic_input_refs,
                ),
                build_task_template(
                    route_id=state.route_id,
                    worker_type=WorkerType.REFEREE,
                    objective="Review evidence, proof attempt, audit, skeptic, counterexample, and optional literature-search artifacts.",
                    task_graph_id=task_graph_id,
                    task_id="task-campaign-referee",
                    depends_on=referee_deps,
                    input_refs=referee_input_refs,
                ),
            ]
        )
        self._append_task_graph(state, task_graph_id=task_graph_id, tasks=tasks, graph_status="active")

    def _append_revision_task_graph(self, state: CampaignState) -> None:
        if state.revision_appended:
            return
        plan = plan_campaign_revision_task_graph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            task_graph_id="task-graph-campaign-revision",
        )
        self._append_strategy_plan(state, plan)
        state.revision_appended = True

    def _append_more_evidence_task_graph(self, state: CampaignState) -> None:
        sequence = self._next_task_graph_sequence(state, "task-graph-campaign-more-evidence")
        suffix = "" if sequence == 1 else f"-{sequence}"
        plan = plan_campaign_more_evidence_task_graph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            task_graph_id=f"task-graph-campaign-more-evidence{suffix}",
            task_suffix=suffix,
        )
        self._append_strategy_plan(state, plan)

    def _append_required_lemma_task_graph(
        self,
        state: CampaignState,
        *,
        proof_artifact_id: str,
        lemma_targets: list[dict[str, Any]],
    ) -> None:
        if self._has_required_lemma_graph_for_proof(state, proof_artifact_id):
            return
        sequence = self._next_task_graph_sequence(state, "task-graph-campaign-required-lemmas")
        suffix = "" if sequence == 1 else f"-{sequence}"
        plan = plan_campaign_required_lemma_task_graph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            task_graph_id=f"task-graph-campaign-required-lemmas{suffix}",
            proof_artifact_id=proof_artifact_id,
            lemma_targets=lemma_targets,
            task_suffix=suffix,
        )
        if plan.tasks:
            self._append_strategy_plan(state, plan)

    def _append_assumption_review_task_graph(self, state: CampaignState) -> None:
        sequence = self._next_task_graph_sequence(state, "task-graph-campaign-assumption-review")
        suffix = "" if sequence == 1 else f"-{sequence}"
        plan = plan_campaign_assumption_review_task_graph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            task_graph_id=f"task-graph-campaign-assumption-review{suffix}",
            task_suffix=suffix,
        )
        self._append_strategy_plan(state, plan)

    @staticmethod
    def _next_task_graph_sequence(state: CampaignState, base_id: str) -> int:
        existing_ids = {
            str(artifact.get("artifact_id") or "")
            for artifact in state.ledger.by_type(ArtifactType.TASK_GRAPH)
        }
        if base_id not in existing_ids:
            return 1
        sequence = 2
        while f"{base_id}-{sequence}" in existing_ids:
            sequence += 1
        return sequence

    def _append_strategy_plan(self, state: CampaignState, plan: Any) -> None:
        state.ledger.append(plan.task_graph)
        graph_id = str(plan.task_graph.get("artifact_id") or plan.task_graph.get("payload", {}).get("task_graph_id"))
        self._write_json(self.artifacts_dir / f"{graph_id}.json", plan.task_graph)
        for task in plan.tasks:
            self._decorate_task_execution_context(state, task)
            state.ledger.append(task)
            self._write_json(self.artifacts_dir / f"{task['payload']['task_id']}.json", task)

    def _decorate_task_execution_context(self, state: CampaignState, task: dict[str, Any]) -> None:
        payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        memory = compact_research_memory(ProjectionBuilder().build(state.ledger.to_dict()).research_memory)
        payload["research_memory_digest"] = memory
        payload["quality_expectations"] = {
            "address_prior_blockers": bool(memory.get("recurring_blockers")),
            "avoid_repeating_failed_routes": bool(memory.get("failed_or_superseded_route_ids")),
            "use_dependency_outputs_when_present": True,
            "record_remaining_gaps": True,
        }
        if payload.get("assigned_worker_type") != str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER):
            return
        payload["local_context"] = _metadata_safe_lkb_context(
            lkb_root=self.config.lkb_root,
            context_pack_path=state.lkb_context_pack_path,
        )
        payload["feedback_policy"] = {
            "blocking_allowed": False,
            "default_delivery": "asynchronous",
        }

    @staticmethod
    def _has_required_lemma_graph_for_proof(state: CampaignState, proof_artifact_id: str) -> bool:
        for graph in state.ledger.by_type(ArtifactType.TASK_GRAPH):
            payload = graph.get("payload", {}) if isinstance(graph.get("payload"), dict) else {}
            if str(payload.get("strategy_source_proof_id") or "") == proof_artifact_id:
                return True
        return False

    def _append_task_graph(
        self,
        state: CampaignState,
        *,
        task_graph_id: str,
        tasks: list[dict[str, Any]],
        graph_status: str,
    ) -> None:
        nodes = []
        edges = []
        for task in tasks:
            payload = task["payload"]
            task_id = payload["task_id"]
            nodes.append(
                {
                    "task_id": task_id,
                    "worker_type": payload["assigned_worker_type"],
                    "depends_on": list(payload.get("depends_on") or []),
                    "expected_outputs": list(payload.get("expected_outputs") or []),
                }
            )
            for dependency in payload.get("depends_on") or []:
                edges.append({"from": dependency, "to": task_id, "kind": "task_dependency"})
        graph = TaskGraph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            nodes=nodes,
            edges=edges,
            graph_status=graph_status,
            stop_conditions=["proved", "refuted", "blocked", "needs_human_decision", "budget_exhausted"],
            budget={"max_rounds": self.config.max_rounds, "max_tasks": self.config.max_tasks},
            priority={"campaign": "high"},
            confidence={"planner": str(self.config.worker_execution_mode)},
            task_graph_id=task_graph_id,
        ).artifact().to_dict()
        state.ledger.append(graph)
        self._write_json(self.artifacts_dir / f"{task_graph_id}.json", graph)
        for task in tasks:
            self._decorate_task_execution_context(state, task)
            state.ledger.append(task)
            self._write_json(self.artifacts_dir / f"{task['payload']['task_id']}.json", task)

    def _has_processed_current_round(self, state: CampaignState) -> bool:
        return state.task_count > 0 and state.run_status != CampaignRunStatus.AWAITING_WORKER_OUTPUT

    def _run_until_referee_or_awaiting(self, state: CampaignState) -> int:
        processed = 0
        while state.task_count < self.config.max_tasks:
            queue = ProjectionBuilder().build(state.ledger.to_dict()).task_queue
            if not queue:
                break
            task = self._select_next_task(queue)
            task_payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
            task_id = str(task_payload.get("task_id") or task.get("artifact_id") or "")
            scheduled = schedule_pending_task(
                ledger=state.ledger,
                ledger_path=self.ledger_path,
                out_dir=self.out_dir,
                task_id=task_id,
                spawn_id=f"spawn-{task_id}",
                task_status_id=f"task-status-{task_id}-running",
                private_worker_context=self._private_worker_context(state, task),
            )
            self._write_handoff_files(task_id, scheduled)
            execution_result = self.execution.execute_scheduled(
                state=state,
                task=task,
                scheduled=scheduled,
            )
            if execution_result.status == WorkerExecutionStatus.AWAITING_WORKER_OUTPUT:
                state.awaiting_task_id = execution_result.awaiting_task_id
                state.run_status = CampaignRunStatus.AWAITING_WORKER_OUTPUT
                processed += 1
                break
            output_artifacts = execution_result.output_artifacts
            self._write_json(Path(scheduled["expected_output_path"]), output_artifacts)
            append_scheduled_worker_outputs(
                ledger=state.ledger,
                spawn_request=scheduled["spawn_request"],
                output_artifacts=output_artifacts,
                task_status_id=f"task-status-{task_id}-completed",
            )
            for artifact in output_artifacts:
                self._write_json(self.worker_artifacts_dir / f"{quote(artifact['artifact_id'], safe='')}.json", artifact)
            state.task_count += 1
            processed += 1
            state.worker_roles_used.add(str(task_payload.get("assigned_worker_type") or "unknown"))
            if task_payload.get("assigned_worker_type") == str(WorkerType.LITERATURE_SEARCH_WORKER):
                self._handle_literature_worker_progress(state, output_artifacts)
            if task_payload.get("assigned_worker_type") == str(WorkerType.PROOF_WORKER):
                self._handle_proof_worker_progress(state, task_payload=task_payload, output_artifacts=output_artifacts)
            if task_payload.get("assigned_worker_type") == str(WorkerType.REFEREE):
                self._handle_referee_progress(state, output_artifacts[0])
                break
        return processed

    def _select_next_task(self, queue: list[dict[str, Any]]) -> dict[str, Any]:
        for task in queue:
            payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
            if str(payload.get("task_graph_id") or "") in {
                "task-graph-campaign-literature-response",
                "task-graph-campaign-literature-review-response",
            }:
                return task
        for task in queue:
            payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
            if str(payload.get("task_graph_id") or "").startswith("task-graph-campaign-required-lemmas"):
                return task
        return queue[0]

    def _private_worker_context(self, state: CampaignState, task: dict[str, Any]) -> dict[str, Any]:
        payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        if payload.get("assigned_worker_type") != str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER):
            return {}
        context: dict[str, Any] = {
            "local_private": True,
            "metadata_only": True,
            "source_payload_allowed": False,
            "source_or_proof_text_allowed": False,
        }
        if self.config.lkb_root is not None:
            context["lkb_root"] = str(self.config.lkb_root)
        if state.lkb_context_pack_path is not None:
            context["context_pack_path"] = str(state.lkb_context_pack_path)
        return context

    def _write_handoff_files(self, task_id: str, scheduled: dict[str, Any]) -> None:
        self._write_json(Path(scheduled["task_artifact_path"]), scheduled["task"])
        self._write_json(Path(scheduled["spawn_request_path"]), scheduled["spawn_request"])
        Path(scheduled["instructions_path"]).parent.mkdir(parents=True, exist_ok=True)
        Path(scheduled["instructions_path"]).write_text(scheduled["worker_instructions"], encoding="utf-8")
        handoff = {
            "task_id": task_id,
            "spawn_request_path": scheduled["spawn_request_path"],
            "instructions_path": scheduled["instructions_path"],
            "expected_output_path": scheduled["expected_output_path"],
            "worker_execution_mode": str(self.config.worker_execution_mode),
        }
        self._write_json(self.handoffs_dir / f"{task_id}.json", handoff)

    def _handle_referee_progress(self, state: CampaignState, verdict: dict[str, Any]) -> None:
        payload = verdict.get("payload", {}) if isinstance(verdict.get("payload"), dict) else {}
        status = str(payload.get("status") or "")
        verdict_id = str(verdict.get("artifact_id") or "")
        state.first_referee_seen = True
        if status in {str(CampaignOutcome.PROVED), str(CampaignOutcome.REFUTED), str(CampaignOutcome.BLOCKED)}:
            state.outcome = CampaignOutcome(status)
            state.final_reason = str(payload.get("rationale") or "")
            state.run_status = CampaignRunStatus.TERMINAL
            route_status = {
                str(CampaignOutcome.PROVED): "succeeded",
                str(CampaignOutcome.REFUTED): "failed",
                str(CampaignOutcome.BLOCKED): "blocked",
            }[status]
            state.ledger.append(
                RouteStatus(
                    route_id=state.route_id,
                    status=route_status,
                    reason=state.final_reason,
                    verdict_refs=[str(verdict.get("artifact_id"))],
                    status_id=f"route-status-{status}",
                ).artifact()
            )
            return
        if status in {
            str(CampaignOutcome.NEEDS_MORE_EVIDENCE),
            str(CampaignOutcome.NEEDS_ASSUMPTION_CHANGE),
            str(CampaignOutcome.NEEDS_HUMAN_DECISION),
            str(CampaignOutcome.INCONCLUSIVE),
        }:
            state.outcome = CampaignOutcome(status)
            state.final_reason = str(payload.get("rationale") or "")
        if status in {
            str(CampaignOutcome.NEEDS_MORE_EVIDENCE),
            str(CampaignOutcome.NEEDS_ASSUMPTION_CHANGE),
        } and self._referee_outcome_count(state, status) >= 2 and not self._has_progress_since_previous_same_referee_outcome(
            state,
            status=status,
            current_verdict_id=verdict_id,
        ):
            state.outcome = CampaignOutcome.NEEDS_HUMAN_DECISION
            state.final_reason = (
                f"Repeated referee outcome {status} made no new evidence, route, or proof-obligation progress. "
                f"{state.final_reason}"
            ).strip()
            state.run_status = CampaignRunStatus.TERMINAL
            return
        if status == str(CampaignOutcome.NEEDS_HUMAN_DECISION):
            state.run_status = CampaignRunStatus.TERMINAL
            return
        if status in {
            str(CampaignOutcome.INCONCLUSIVE),
            str(CampaignOutcome.NEEDS_MORE_EVIDENCE),
            str(CampaignOutcome.NEEDS_ASSUMPTION_CHANGE),
        }:
            self._append_referee_response_task_graph(
                state,
                verdict_id=verdict_id,
                verdict_payload=payload,
            )

    def _append_referee_response_task_graph(
        self,
        state: CampaignState,
        *,
        verdict_id: str,
        verdict_payload: dict[str, Any],
    ) -> None:
        sequence = self._next_task_graph_sequence(state, "task-graph-campaign-followup")
        actions = canonical_referee_actions(verdict_payload)
        if REFEREE_ACTION_HUMAN_REVIEW in actions and len(actions) == 1:
            state.outcome = CampaignOutcome.NEEDS_HUMAN_DECISION
            state.run_status = CampaignRunStatus.TERMINAL
            return

        if REFEREE_ACTION_ROUTE_REVISION in actions:
            prior_route_id = state.route_id
            new_route_id = f"route-campaign-alternative-{sequence}"
            route = build_referee_directed_route(
                proposition_id=state.proposition.proposition_id,
                prior_route_id=prior_route_id,
                route_id=new_route_id,
                verdict_payload=verdict_payload,
            )
            state.ledger.append(
                RouteStatus(
                    route_id=prior_route_id,
                    status="superseded",
                    reason="StrategyPlanner replaced this route after referee-directed route revision.",
                    verdict_refs=[verdict_id],
                    status_id=f"route-status-{prior_route_id}-superseded-{sequence}",
                ).artifact()
            )
            state.ledger.append(route)
            self._write_json(self.artifacts_dir / f"{new_route_id}.json", route)
            state.route_id = new_route_id

        graph_id = "task-graph-campaign-followup" if sequence == 1 else f"task-graph-campaign-followup-{sequence}"
        plan = plan_campaign_referee_response_task_graph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            task_graph_id=graph_id,
            prior_verdict_id=verdict_id,
            verdict_payload=verdict_payload,
            sequence=sequence,
            latest_artifact_refs=self._latest_research_artifact_refs(state),
            literature_search_enabled=state.literature_search_enabled,
            research_memory_digest=compact_research_memory(
                ProjectionBuilder().build(state.ledger.to_dict()).research_memory
            ),
        )
        if not plan.tasks:
            state.outcome = CampaignOutcome.NEEDS_HUMAN_DECISION
            state.final_reason = (
                f"{state.final_reason} StrategyPlanner found no executable follow-up actions in the referee verdict."
            ).strip()
            state.run_status = CampaignRunStatus.TERMINAL
            return
        self._append_strategy_plan(state, plan)

    @staticmethod
    def _latest_research_artifact_refs(state: CampaignState) -> list[str]:
        refs: list[str] = []
        for artifact_type in (
            ArtifactType.PROOF_ATTEMPT,
            ArtifactType.COUNTEREXAMPLE,
            ArtifactType.OBJECTION,
            ArtifactType.ASSUMPTION_MODIFICATION,
            ArtifactType.EVIDENCE,
            ArtifactType.LITERATURE_SEARCH,
        ):
            artifacts = state.ledger.by_type(artifact_type)
            if artifacts:
                artifact_id = str(artifacts[-1].get("artifact_id") or "")
                if artifact_id:
                    refs.append(artifact_id)
        return refs

    @staticmethod
    def _referee_outcome_count(state: CampaignState, status: str) -> int:
        return sum(
            1
            for verdict in state.ledger.by_type(ArtifactType.VERDICT)
            if isinstance(verdict.get("payload"), dict)
            and str(verdict["payload"].get("status") or "") == status
        )

    @staticmethod
    def _has_progress_since_previous_same_referee_outcome(
        state: CampaignState,
        *,
        status: str,
        current_verdict_id: str,
    ) -> bool:
        artifacts = state.ledger.to_dict().get("artifacts", [])
        current_index = _artifact_index(artifacts, current_verdict_id)
        if current_index is None:
            return True
        previous_id = ""
        for artifact in reversed(artifacts[:current_index]):
            payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
            if artifact.get("artifact_type") == str(ArtifactType.VERDICT) and str(payload.get("status") or "") == status:
                previous_id = str(artifact.get("artifact_id") or "")
                break
        if not previous_id:
            return True
        previous_signature = _referee_progress_signature(artifacts, before_artifact_id=previous_id)
        current_signature = _referee_progress_signature(artifacts, before_artifact_id=current_verdict_id)
        return previous_signature != current_signature

    def _handle_literature_worker_progress(self, state: CampaignState, output_artifacts: list[dict[str, Any]]) -> None:
        has_literature_search = any(
            artifact.get("artifact_type") == str(ArtifactType.LITERATURE_SEARCH) for artifact in output_artifacts
        )
        if has_literature_search:
            self._handle_literature_search_progress(state)
        review_artifacts = [
            artifact
            for artifact in output_artifacts
            if artifact.get("artifact_type") == str(ArtifactType.OBJECTION)
            and _literature_review_payload(artifact.get("payload", {}))
        ]
        if review_artifacts:
            self._handle_literature_candidate_review_progress(state, review_artifacts)

    def _handle_literature_search_progress(self, state: CampaignState) -> None:
        if state.literature_response_appended:
            return
        bundle = ProjectionBuilder().build(state.ledger.to_dict())
        if not bundle.literature:
            return
        plan = plan_literature_signal_task_graph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            task_graph_id="task-graph-campaign-literature-response",
            literature_projection=bundle.literature,
        )
        if not plan.tasks:
            return
        self._append_strategy_plan(state, plan)
        state.literature_response_appended = True

    def _handle_literature_candidate_review_progress(
        self,
        state: CampaignState,
        review_artifacts: list[dict[str, Any]],
    ) -> None:
        if state.literature_review_response_appended:
            return
        plan = plan_literature_candidate_review_response_task_graph(
            proposition_id=state.proposition.proposition_id,
            route_id=state.route_id,
            task_graph_id="task-graph-campaign-literature-review-response",
            review_artifacts=review_artifacts,
        )
        if not plan.tasks:
            return
        self._append_strategy_plan(state, plan)
        state.literature_review_response_appended = True

    def _handle_proof_worker_progress(
        self,
        state: CampaignState,
        *,
        task_payload: dict[str, Any],
        output_artifacts: list[dict[str, Any]],
    ) -> None:
        if isinstance(task_payload.get("lemma_resolution_scope"), dict):
            return
        for artifact in output_artifacts:
            if artifact.get("artifact_type") != str(ArtifactType.PROOF_ATTEMPT):
                continue
            proof_artifact_id = str(artifact.get("artifact_id") or "")
            lemma_targets = _required_lemma_targets_from_proof(artifact)
            if proof_artifact_id and lemma_targets:
                self._append_required_lemma_task_graph(
                    state,
                    proof_artifact_id=proof_artifact_id,
                    lemma_targets=lemma_targets,
                )
                return

    def _is_terminal(self, state: CampaignState) -> bool:
        if state.outcome in {
            CampaignOutcome.PROVED,
            CampaignOutcome.REFUTED,
            CampaignOutcome.BLOCKED,
            CampaignOutcome.NEEDS_HUMAN_DECISION,
        }:
            return state.first_referee_seen and (state.outcome != CampaignOutcome.INCONCLUSIVE)
        return False

    def _evidence_ids(self, state: CampaignState) -> list[str]:
        return [
            str(artifact.get("artifact_id"))
            for artifact in state.ledger.by_type(ArtifactType.EVIDENCE)
            if artifact.get("payload", {}).get("kind") in {"lkb_statement", "lkb_proof"}
        ]

    def _write_snapshot_outputs(self, state: CampaignState) -> None:
        ledger_data = state.ledger.to_dict()
        execution_records = self._execution_records()
        state.ledger.write_json(self.ledger_path)
        self._write_jsonl(self.ledger_jsonl_path, ledger_data["artifacts"])
        self._write_json(self.state_path, self._state_to_dict(state))
        bundle = ProjectionBuilder().build(ledger_data)
        self._write_json(self.out_dir / "status.json", summarize_ledger(ledger_data))
        self._write_json(
            self.out_dir / "worker-execution.json",
            {
                "worker_execution_mode": str(self.config.worker_execution_mode),
                "record_count": len(execution_records),
                "records": execution_records,
            },
        )
        self._write_json(self.projections_dir / "status.json", bundle.status)
        self._write_json(self.projections_dir / "task-queue.json", {"task_queue": bundle.task_queue})
        self._write_json(self.projections_dir / "routes.json", {"routes": bundle.routes})
        self._write_json(self.projections_dir / "feedback.json", {"feedback": bundle.feedback})
        self._write_json(self.projections_dir / "literature.json", {"literature": bundle.literature})
        self._write_json(self.projections_dir / "research-memory.json", bundle.research_memory)
        self._write_json(
            self.out_dir / "research-memory.json",
            compact_research_memory(bundle.research_memory),
        )
        task_graphs = state.ledger.by_type(ArtifactType.TASK_GRAPH)
        evidence = state.ledger.by_type(ArtifactType.EVIDENCE)
        literature_searches = state.ledger.by_type(ArtifactType.LITERATURE_SEARCH)
        verdicts = state.ledger.by_type(ArtifactType.VERDICT)
        self._write_json(self.out_dir / "task-graph.json", {"task_graphs": task_graphs, "latest": task_graphs[-1] if task_graphs else None})
        self._write_json(self.out_dir / "evidence.json", {"evidence": evidence})
        self._write_json(
            self.out_dir / "literature-search.json",
            {"literature_searches": literature_searches, "latest": literature_searches[-1] if literature_searches else None},
        )
        self._write_json(self.out_dir / "verdict.json", {"verdicts": verdicts, "latest": verdicts[-1] if verdicts else None})

    def _write_report(self, state: CampaignState) -> Path:
        status = summarize_ledger(state.ledger.to_dict())
        evidence = state.ledger.by_type(ArtifactType.EVIDENCE)
        verdicts = state.ledger.by_type(ArtifactType.VERDICT)
        objections = state.ledger.by_type(ArtifactType.OBJECTION)
        literature_review_objections = [
            artifact
            for artifact in objections
            if _literature_review_payload(artifact.get("payload", {}))
        ]
        counterexamples = state.ledger.by_type(ArtifactType.COUNTEREXAMPLE)
        proof_attempts = state.ledger.by_type(ArtifactType.PROOF_ATTEMPT)
        routes = state.ledger.by_type(ArtifactType.ROUTE)
        task_graphs = state.ledger.by_type(ArtifactType.TASK_GRAPH)
        literature_searches = state.ledger.by_type(ArtifactType.LITERATURE_SEARCH)
        bundle = ProjectionBuilder().build(state.ledger.to_dict())
        literature_projection = bundle.literature
        memory = bundle.research_memory
        latest_proof = proof_attempts[-1] if proof_attempts else {}
        latest_proof_payload = latest_proof.get("payload", {}) if isinstance(latest_proof.get("payload"), dict) else {}
        latest_literature = literature_searches[-1] if literature_searches else {}
        latest_literature_payload = (
            latest_literature.get("payload", {}) if isinstance(latest_literature.get("payload"), dict) else {}
        )
        latest_literature_projection = literature_projection[-1] if literature_projection else {}
        latest_verdict = verdicts[-1] if verdicts else {}
        latest_verdict_payload = latest_verdict.get("payload", {}) if isinstance(latest_verdict.get("payload"), dict) else {}
        latest_route = next(
            (
                route
                for route in reversed(routes)
                if str(route.get("artifact_id") or route.get("payload", {}).get("route_id") or "") == state.route_id
            ),
            routes[-1] if routes else {},
        )
        latest_route_payload = latest_route.get("payload", {}) if isinstance(latest_route.get("payload"), dict) else {}
        latest_graph = task_graphs[-1] if task_graphs else {}
        latest_graph_payload = latest_graph.get("payload", {}) if isinstance(latest_graph.get("payload"), dict) else {}
        required_lemma_graphs = [
            graph
            for graph in task_graphs
            if str(graph.get("artifact_id") or "").startswith("task-graph-campaign-required-lemmas")
        ]
        latest_required_lemma_graph = required_lemma_graphs[-1] if required_lemma_graphs else {}
        latest_required_lemma_payload = (
            latest_required_lemma_graph.get("payload", {})
            if isinstance(latest_required_lemma_graph.get("payload"), dict)
            else {}
        )
        latest_counterexample = counterexamples[-1] if counterexamples else {}
        latest_counterexample_payload = (
            latest_counterexample.get("payload", {})
            if isinstance(latest_counterexample.get("payload"), dict)
            else {}
        )
        auditor_objections = [
            artifact
            for artifact in objections
            if str(artifact.get("payload", {}).get("author") or "") == str(WorkerType.DEFINITION_ASSUMPTION_AUDITOR)
        ]
        latest_audit_payload = (
            auditor_objections[-1].get("payload", {})
            if auditor_objections and isinstance(auditor_objections[-1].get("payload"), dict)
            else {}
        )
        main_gaps = latest_verdict_payload.get("blocking_issues", [])
        if not isinstance(main_gaps, list) or not main_gaps:
            main_gaps = latest_proof_payload.get("failure_diagnostics", [])
        if not isinstance(main_gaps, list):
            main_gaps = []
        next_action = self._next_recommended_action(state, latest_verdict_payload=latest_verdict_payload)
        evidence_by_kind = _count_payload_values(evidence, "kind")
        evidence_by_label = _count_payload_values(evidence, "provenance_label")
        objection_by_severity = _count_payload_values(objections, "severity")
        literature_review_outcomes_for_report = literature_review_outcomes(literature_review_objections)
        proof_steps = latest_proof_payload.get("proof_steps", []) if isinstance(latest_proof_payload.get("proof_steps"), list) else []
        cited_proof_refs = _proof_evidence_refs(latest_proof_payload, proof_steps)
        latest_alignment = (
            latest_proof_payload.get("evidence_alignment", {})
            if isinstance(latest_proof_payload.get("evidence_alignment"), dict)
            else {}
        )
        unverified_steps = [
            step
            for step in proof_steps
            if isinstance(step, dict) and str(step.get("provenance_label") or "") == str(ProvenanceLabel.UNVERIFIED)
        ]
        expected_roles = {
            str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER),
            str(WorkerType.DEFINITION_ASSUMPTION_AUDITOR),
            str(WorkerType.COUNTEREXAMPLE_WORKER),
            str(WorkerType.PROOF_WORKER),
            str(WorkerType.SKEPTIC_WORKER),
            str(WorkerType.REFEREE),
        }
        if state.literature_search_enabled:
            expected_roles.add(str(WorkerType.LITERATURE_SEARCH_WORKER))
        used_roles = set(state.worker_roles_used)
        outcome_basis = [
            artifact_id
            for artifact_id in [
                latest_verdict.get("artifact_id"),
                latest_proof.get("artifact_id"),
                *(artifact.get("artifact_id") for artifact in objections[-3:]),
            ]
            if artifact_id
        ]
        lines = [
            "# UniLab Research Campaign Report",
            "",
            "## Campaign Goal",
            f"- Title: {state.proposition.title}",
            f"- Proposition ID: {state.proposition.proposition_id}",
            f"- Domain: {state.proposition.domain}",
            f"- Selected from LKB: {state.proposition.selected_from_lkb}",
            f"- LKB root used: {self.config.lkb_root or ''}",
            f"- LKB item id: {state.proposition.lkb_item_id or ''}",
            f"- LKB source key: {state.proposition.lkb_source_key or ''}",
            "",
            "## Run Summary",
            f"- Round count: {state.round_count}",
            f"- Task count: {state.task_count}",
            f"- Worker execution mode: {self.config.worker_execution_mode}",
            f"- Literature search enabled: {state.literature_search_enabled}",
            f"- Run status: {state.run_status}",
            f"- Awaiting task: {state.awaiting_task_id}",
            f"- Worker roles used: {', '.join(sorted(state.worker_roles_used))}",
            f"- Final outcome: {state.outcome}",
            f"- Final reason: {state.final_reason}",
            f"- Next recommended worker: {next_action['worker_type']}",
            f"- Next recommended action: {next_action['action']}",
            "",
            "## Current Research State",
            f"- Latest proof status: {latest_proof_payload.get('status', 'none')}",
            f"- Latest verdict status: {latest_verdict_payload.get('status', 'none')}",
            f"- LKB statement refs aligned to latest proof: {latest_alignment.get('lkb_statement_ref_count', 0)}",
            f"- LKB proof refs aligned to latest proof: {latest_alignment.get('lkb_proof_ref_count', 0)}",
            f"- Main blocker: {_safe_report_text(main_gaps[0] if main_gaps else state.final_reason)}",
            f"- Next worker to run: {next_action['worker_type']}",
            "",
            "## Evidence Summary",
            f"- Evidence artifacts: {len(evidence)}",
            f"- LKB-supported refs: {len(self._evidence_ids(state))}",
            "- Source/proof text included: false",
            "",
            "## Research Memory",
            f"- Attempted proof count: {memory.get('quality_signals', {}).get('attempted_proof_count', 0)}",
            f"- Counterexample search count: {memory.get('quality_signals', {}).get('counterexample_search_count', 0)}",
            f"- Unresolved gap count: {memory.get('quality_signals', {}).get('unresolved_gap_count', 0)}",
            f"- Failed/superseded routes: {json.dumps(memory.get('quality_signals', {}).get('failed_or_superseded_route_ids', []), sort_keys=True)}",
            f"- Recurring blockers: {json.dumps(memory.get('recurring_blockers', [])[:5], sort_keys=True)}",
            "",
            *_round_narrative(state.ledger.to_dict()),
            "",
            *_academic_content_timeline(state.ledger.to_dict()),
            "",
            "## Validation Summary",
            "- Semantic validation version: v2.3",
            f"- Accepted worker-output artifacts: {sum(len(task.get('output_refs', [])) for task in status.get('tasks', []) if task.get('status') == 'completed')}",
            "- Rejected worker-output artifacts: not persisted in ledger",
            "- Validation errors: see CLI stderr for rejected collection attempts",
            "",
            "## Evidence Quality",
            f"- By kind: {json.dumps(evidence_by_kind, sort_keys=True)}",
            f"- By provenance_label: {json.dumps(evidence_by_label, sort_keys=True)}",
            f"- Dereferenced LKB refs: {', '.join(self._evidence_ids(state)) or 'none'}",
            "- Missing/invalid refs: rejected by Controller semantic validation",
            "",
            "## Proof Route Summary",
            f"- Route: {_safe_report_text(latest_route_payload.get('title') or state.route_id)}",
            f"- Strategy: {_safe_report_text(latest_route_payload.get('rationale') or '')}",
            f"- Latest StrategyPlanner actions: {json.dumps(latest_graph_payload.get('strategy_actions', []), sort_keys=True)}",
            "",
            "## Proof Attempt Summary",
            f"- Proof attempts: {len(proof_attempts)}",
            f"- Current status: {latest_proof_payload.get('status', 'none')}",
            "",
            "## Proof Quality",
            f"- Latest proof artifact: {latest_proof.get('artifact_id') or 'none'}",
            f"- Latest proof status: {latest_proof_payload.get('status', 'none')}",
            f"- Proof steps: {len(proof_steps)}",
            f"- Required lemmas: {json.dumps(latest_proof_payload.get('required_lemmas', []), sort_keys=True)}",
            f"- Unverified steps: {len(unverified_steps)}",
            f"- Cited evidence refs: {json.dumps(cited_proof_refs, sort_keys=True)}",
            f"- Literature lead refs: {json.dumps(latest_proof_payload.get('literature_lead_refs', []), sort_keys=True)}",
            f"- Literature next actions: {json.dumps(latest_proof_payload.get('literature_next_actions', []), sort_keys=True)}",
            "",
            "## Required Lemma Resolution",
            f"- Required-lemma task graphs: {len(required_lemma_graphs)}",
            f"- Latest source proof: {latest_required_lemma_payload.get('strategy_source_proof_id', 'none')}",
            f"- Latest lemma targets: {json.dumps(latest_required_lemma_payload.get('lemma_targets', []), sort_keys=True)}",
            "",
            "## Obstruction / Gap Summary",
            f"- Objection artifacts: {len(objections)}",
            f"- Main gaps: {json.dumps(main_gaps, sort_keys=True)}",
            "",
            "## Objection Quality",
            f"- By severity: {json.dumps(objection_by_severity, sort_keys=True)}",
            f"- Targeted artifact IDs: {json.dumps([artifact.get('payload', {}).get('target_id') for artifact in objections], sort_keys=True)}",
            "",
            "## Counterexample Search Summary",
            f"- Counterexample artifacts: {len(counterexamples)}",
            f"- Latest status: {latest_counterexample_payload.get('status', 'none')}",
            f"- Latest construction/search handle: {_safe_report_text(latest_counterexample_payload.get('construction_handle') or 'none')}",
            f"- Failed attempts: {json.dumps(latest_counterexample_payload.get('failed_attempts', []), sort_keys=True)}",
            "",
            "## Definition / Assumption Audit Summary",
            f"- Latest audit: {_safe_report_text(latest_audit_payload.get('summary') or 'none')}",
            f"- Audit details: {json.dumps(latest_audit_payload.get('details', []), sort_keys=True)}",
            "",
            "## Literature Search Summary",
            f"- Literature search artifacts: {len(literature_searches)}",
            f"- Latest literature search artifact: {latest_literature.get('artifact_id') or 'none'}",
            f"- Metadata only: {latest_literature_payload.get('metadata_only', True)}",
            f"- Source payload included: {latest_literature_payload.get('source_payload_included', False)}",
            f"- External API used: {latest_literature_payload.get('external_api_used', False)}",
            f"- Query variants: {json.dumps(latest_literature_payload.get('query_variants', []), sort_keys=True)}",
            f"- Candidate papers: {len(latest_literature_payload.get('candidate_papers', [])) if isinstance(latest_literature_payload.get('candidate_papers', []), list) else 0}",
            f"- Reading leads: {len(latest_literature_payload.get('reading_leads', [])) if isinstance(latest_literature_payload.get('reading_leads', []), list) else 0}",
            f"- Proof strategy leads: {len(latest_literature_payload.get('proof_strategy_leads', [])) if isinstance(latest_literature_payload.get('proof_strategy_leads', []), list) else 0}",
            f"- Quality decision: {latest_literature_projection.get('quality_decision', 'none')}",
            f"- Max relevance score: {latest_literature_projection.get('max_relevance_score', 0)}",
            f"- High-relevance candidates: {latest_literature_projection.get('high_relevance_candidate_count', 0)}",
            f"- Top candidate IDs: {json.dumps(latest_literature_projection.get('top_candidate_ids', []), sort_keys=True)}",
            f"- Top reading lead IDs: {json.dumps(latest_literature_projection.get('top_reading_lead_ids', []), sort_keys=True)}",
            f"- Recommended follow-up tasks: {json.dumps(latest_literature_projection.get('recommended_task_types', []), sort_keys=True)}",
            f"- Possible variants: {len(latest_literature_payload.get('possible_variants', [])) if isinstance(latest_literature_payload.get('possible_variants', []), list) else 0}",
            f"- Possible counterexample leads: {len(latest_literature_payload.get('possible_counterexample_leads', [])) if isinstance(latest_literature_payload.get('possible_counterexample_leads', []), list) else 0}",
            f"- Novelty risk: {latest_literature_payload.get('novelty_risk', 'not_checked')}",
            f"- Candidate review artifacts: {len(literature_review_objections)}",
            f"- Candidate review labels: {json.dumps([outcome.get('review_label') for outcome in literature_review_outcomes_for_report], sort_keys=True)}",
            "",
            "## Referee Verdicts",
        ]
        for verdict in verdicts:
            payload = verdict.get("payload", {}) if isinstance(verdict.get("payload"), dict) else {}
            lines.append(f"- {verdict.get('artifact_id')}: {payload.get('status')} - {payload.get('rationale')}")
        lines.extend(
            [
                "",
                "## Referee Quality",
                f"- Latest verdict artifact: {latest_verdict.get('artifact_id') or 'none'}",
                f"- Latest verdict status: {latest_verdict_payload.get('status', 'none')}",
                f"- Final label: {latest_verdict_payload.get('final_label', 'none')}",
                f"- Accepted evidence refs: {json.dumps(latest_verdict_payload.get('accepted_evidence_refs', []), sort_keys=True)}",
                f"- Rejected evidence refs: {json.dumps(latest_verdict_payload.get('rejected_evidence_refs', []), sort_keys=True)}",
                f"- Reviewed literature lead refs: {json.dumps(latest_verdict_payload.get('reviewed_literature_lead_refs', []), sort_keys=True)}",
                f"- Literature next actions: {json.dumps(latest_verdict_payload.get('literature_next_actions', []), sort_keys=True)}",
                f"- Required next tasks: {json.dumps(latest_verdict_payload.get('required_next_tasks', []), sort_keys=True)}",
                "",
                "## Role Coverage",
                f"- Expected roles: {', '.join(sorted(expected_roles))}",
                f"- Used roles: {', '.join(sorted(used_roles)) or 'none'}",
                f"- Missing roles: {', '.join(sorted(expected_roles - used_roles)) or 'none'}",
                "",
                "## Outcome Basis",
                f"- Supporting artifact IDs: {', '.join(outcome_basis) or 'none'}",
                f"- Outcome: {state.outcome}",
                "",
                "## Next Recommended Actions",
                f"- Worker: {next_action['worker_type']}",
                f"- Action: {next_action['action']}",
                f"- Reason: {next_action['reason']}",
                f"- Command hint: {next_action['command_hint']}",
                "",
                "## Safety Notes",
                "- Generated campaign output is local/private and should not be committed.",
                "- No source text, proof text, OCR output, or external API result is included in campaign artifacts.",
                "- LKB feedback artifacts, if present, are metadata-only.",
                "",
                "## Status Projection",
                f"- Total artifacts: {status['total_artifacts']}",
                f"- Artifact counts: {json.dumps(status['artifact_counts'], sort_keys=True)}",
            ]
        )
        path = self.out_dir / "campaign-report.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if state.round_count > 0:
            round_path = self.round_reports_dir / f"round-{state.round_count:03d}.md"
            round_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def _result(self, state: CampaignState) -> dict[str, Any]:
        report = self.out_dir / "campaign-report.md"
        verdicts = state.ledger.by_type(ArtifactType.VERDICT)
        latest_verdict = verdicts[-1] if verdicts else {}
        latest_verdict_payload = latest_verdict.get("payload", {}) if isinstance(latest_verdict.get("payload"), dict) else {}
        return {
            "out_dir": str(self.out_dir),
            "ledger_path": str(self.ledger_jsonl_path),
            "ledger_json_path": str(self.ledger_path),
            "state_path": str(self.state_path),
            "status_path": str(self.out_dir / "status.json"),
            "worker_execution_path": str(self.out_dir / "worker-execution.json"),
            "worker_execution_record_count": len(self._execution_records()),
            "task_graph_path": str(self.out_dir / "task-graph.json"),
            "evidence_path": str(self.out_dir / "evidence.json"),
            "literature_search_path": str(self.out_dir / "literature-search.json"),
            "verdict_path": str(self.out_dir / "verdict.json"),
            "report_path": str(report),
            "round_count": state.round_count,
            "task_count": state.task_count,
            "worker_roles_used": sorted(state.worker_roles_used),
            "worker_execution_mode": str(self.config.worker_execution_mode),
            "literature_search_enabled": state.literature_search_enabled,
            "literature_backend": self.config.literature_backend,
            "run_status": str(state.run_status),
            "awaiting_task_id": state.awaiting_task_id,
            "outcome": str(state.outcome),
            "next_recommended_action": self._next_recommended_action(
                state,
                latest_verdict_payload=latest_verdict_payload,
            ),
            "host_supervisor_plan": self._host_supervisor_plan(state),
            "proposition": {
                "proposition_id": state.proposition.proposition_id,
                "title": state.proposition.title,
                "domain": state.proposition.domain,
                "selected_from_lkb": state.proposition.selected_from_lkb,
                "lkb_item_id": state.proposition.lkb_item_id,
                "lkb_source_key": state.proposition.lkb_source_key,
                "lkb_card_id": state.proposition.lkb_card_id,
            },
        }

    def _host_supervisor_plan(self, state: CampaignState) -> dict[str, Any] | None:
        if self.config.worker_execution_mode != WorkerExecutionMode.SPAWNED_SUBAGENT:
            return None
        if state.run_status != CampaignRunStatus.AWAITING_WORKER_OUTPUT or not state.awaiting_task_id:
            return None
        handoff_path = self.handoffs_dir / f"{state.awaiting_task_id}.json"
        handoff: dict[str, Any] = {}
        if handoff_path.exists():
            handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        spawn_request_path = Path(
            str(handoff.get("spawn_request_path") or self.out_dir / "spawn-requests" / f"{state.awaiting_task_id}.json")
        )
        worker_instructions_path = Path(
            str(
                handoff.get("instructions_path")
                or self.out_dir / "worker-tasks" / state.awaiting_task_id / "instructions.md"
            )
        )
        output_path = Path(
            str(handoff.get("expected_output_path") or self.out_dir / "worker-output" / f"{state.awaiting_task_id}.json")
        )
        spawn_request: dict[str, Any] = {}
        if spawn_request_path.exists():
            spawn_request = json.loads(spawn_request_path.read_text(encoding="utf-8"))
        task = find_task_by_id(state.ledger.to_dict(), state.awaiting_task_id)
        payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        worker_type = str(spawn_request.get("worker_type") or payload.get("assigned_worker_type") or "unknown")
        collect_command = (
            f"python3 scripts/unilab_run_research_campaign.py --resume {shlex.quote(str(self.out_dir))} "
            f"--worker-execution-mode {self.config.worker_execution_mode} --collect "
            f"--max-rounds {self.config.max_rounds} --max-tasks {self.config.max_tasks} --json"
        )
        host_policy = _host_supervisor_worker_policy(worker_type=worker_type, output_path=output_path)
        return {
            "plan_type": "codex_host_supervisor_loop",
            "task_id": state.awaiting_task_id,
            "worker_type": worker_type,
            "spawn_request_path": str(spawn_request_path),
            "worker_instructions_path": str(worker_instructions_path),
            "expected_output_path": str(output_path),
            "preferred_output_delivery": "agent_response_json",
            "supported_output_delivery": ["agent_response_json", "shared_file_json"],
            "host_persists_agent_response": True,
            "skill_ref": str(spawn_request.get("skill_ref") or ""),
            "draft_first": host_policy["draft_first"],
            "first_output_timeout_seconds": host_policy["first_output_timeout_seconds"],
            "final_output_timeout_seconds": host_policy["final_output_timeout_seconds"],
            "max_interrupts": 1,
            "max_replacements": 1,
            "interrupt_message": host_policy["interrupt_message"],
            "replacement_message": host_policy["replacement_message"],
            "collect_command": collect_command,
            "controller_validates_collect": True,
            "schema_repair_on_spawned_collect": True,
            "close_worker_after_output_or_timeout": True,
        }

    def _next_recommended_action(
        self,
        state: CampaignState,
        *,
        latest_verdict_payload: dict[str, Any],
    ) -> dict[str, str]:
        if state.run_status == CampaignRunStatus.AWAITING_WORKER_OUTPUT and state.awaiting_task_id:
            task = find_task_by_id(state.ledger.to_dict(), state.awaiting_task_id)
            payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
            worker_type = str(payload.get("assigned_worker_type") or "unknown")
            return {
                "worker_type": worker_type,
                "action": f"Produce and collect metadata-safe output for awaiting task {state.awaiting_task_id}.",
                "reason": "Campaign is paused awaiting a bounded worker artifact.",
                "command_hint": (
                    f"python3 scripts/unilab_run_research_campaign.py --resume {shlex.quote(str(self.out_dir))} "
                    f"--worker-execution-mode {self.config.worker_execution_mode} --collect --json"
                ),
            }
        required_next_tasks = [
            str(item)
            for item in latest_verdict_payload.get("required_next_tasks", [])
            if str(item)
        ] if isinstance(latest_verdict_payload.get("required_next_tasks", []), list) else []
        if state.outcome == CampaignOutcome.NEEDS_MORE_EVIDENCE:
            return {
                "worker_type": str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER),
                "action": "Retrieve or select stronger metadata-only LKB evidence refs, then rerun referee review.",
                "reason": "The latest referee verdict requires more evidence before proof certification.",
                "command_hint": "python3 scripts/unilab_run_research_campaign.py --resume <run-dir> --json",
            }
        if state.outcome == CampaignOutcome.NEEDS_ASSUMPTION_CHANGE:
            return {
                "worker_type": str(WorkerType.DEFINITION_ASSUMPTION_AUDITOR),
                "action": "Resolve the definition or assumption blocker before attempting another proof route.",
                "reason": "The latest referee verdict found an assumption-level blocker.",
                "command_hint": "python3 scripts/unilab_run_research_campaign.py --resume <run-dir> --json",
            }
        if state.outcome == CampaignOutcome.NEEDS_HUMAN_DECISION:
            return {
                "worker_type": "human_mathematical_review",
                "action": (
                    "Escalate the localized gaps to human mathematical review and choose whether to add evidence, "
                    "revise assumptions, open another route, or authorize a real proof worker."
                ),
                "reason": "The bounded autonomous campaign reached a conservative human-decision boundary.",
                "command_hint": "",
            }
        if state.outcome == CampaignOutcome.INCONCLUSIVE or "proof_revision" in required_next_tasks:
            return {
                "worker_type": str(WorkerType.PROOF_WORKER),
                "action": "Run a revised proof attempt using the current evidence, objections, and referee diagnostics.",
                "reason": "The route is not terminal but needs a stronger proof attempt.",
                "command_hint": "python3 scripts/unilab_run_research_campaign.py --resume <run-dir> --json",
            }
        if state.outcome in {CampaignOutcome.PROVED, CampaignOutcome.REFUTED, CampaignOutcome.BLOCKED}:
            return {
                "worker_type": "none",
                "action": "No next worker is required for the current terminal route outcome.",
                "reason": "The referee produced a terminal verdict.",
                "command_hint": "",
            }
        return {
            "worker_type": str(WorkerType.REFEREE),
            "action": "Continue the autonomous campaign until a referee verdict or task budget stop.",
            "reason": "No terminal outcome or specific blocker is available yet.",
            "command_hint": "python3 scripts/unilab_run_research_campaign.py --resume <run-dir> --json",
        }

    def _state_to_dict(self, state: CampaignState) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "architecture": "UniLab v2 campaign",
            "route_id": state.route_id,
            "round_count": state.round_count,
            "task_count": state.task_count,
            "worker_roles_used": sorted(state.worker_roles_used),
            "outcome": str(state.outcome),
            "final_reason": state.final_reason,
            "lkb_context_pack_path": str(state.lkb_context_pack_path or ""),
            "first_referee_seen": state.first_referee_seen,
            "revision_appended": state.revision_appended,
            "literature_response_appended": state.literature_response_appended,
            "literature_review_response_appended": state.literature_review_response_appended,
            "run_status": str(state.run_status),
            "awaiting_task_id": state.awaiting_task_id,
            "config": {
                "lkb_root": str(self.config.lkb_root or ""),
                "max_rounds": self.config.max_rounds,
                "max_tasks": self.config.max_tasks,
                "worker_execution_mode": str(self.config.worker_execution_mode),
                "literature_search_enabled": state.literature_search_enabled,
                "literature_backend": self.config.literature_backend,
                "literature_max_results": self.config.literature_max_results,
                "literature_secrets_path": str(self.config.literature_secrets_path or ""),
            },
            "proposition": {
                "proposition_id": state.proposition.proposition_id,
                "title": state.proposition.title,
                "statement": state.proposition.statement,
                "domain": state.proposition.domain,
                "assumptions": state.proposition.assumptions,
                "keywords": state.proposition.keywords,
                "desired_proof_style": state.proposition.desired_proof_style,
                "source_constraints": state.proposition.source_constraints,
                "lkb_item_id": state.proposition.lkb_item_id,
                "lkb_source_key": state.proposition.lkb_source_key,
                "lkb_card_id": state.proposition.lkb_card_id,
                "proof_available": state.proposition.proof_available,
                "selected_from_lkb": state.proposition.selected_from_lkb,
            },
        }

    def _read_state(self) -> CampaignState:
        self._ensure_output_dirs()
        if not self.state_path.exists():
            raise UniLabValidationError(f"missing campaign state: {self.state_path}")
        if not self.ledger_path.exists():
            raise UniLabValidationError(f"missing campaign ledger: {self.ledger_path}")
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        proposition_data = data.get("proposition", {}) if isinstance(data.get("proposition"), dict) else {}
        state = CampaignState(
            proposition=PropositionInput(
                proposition_id=str(proposition_data.get("proposition_id") or ""),
                title=str(proposition_data.get("title") or ""),
                statement=str(proposition_data.get("statement") or ""),
                domain=str(proposition_data.get("domain") or "unknown"),
                assumptions=_string_list(proposition_data.get("assumptions") or []),
                keywords=_string_list(proposition_data.get("keywords") or []),
                desired_proof_style=str(proposition_data.get("desired_proof_style") or ""),
                source_constraints=_string_list(proposition_data.get("source_constraints") or []),
                lkb_item_id=str(proposition_data.get("lkb_item_id") or ""),
                lkb_source_key=str(proposition_data.get("lkb_source_key") or ""),
                lkb_card_id=str(proposition_data.get("lkb_card_id") or ""),
                proof_available=bool(proposition_data.get("proof_available") is True),
                selected_from_lkb=bool(proposition_data.get("selected_from_lkb") is True),
            ),
            route_id=str(data.get("route_id") or "route-campaign-primary"),
            ledger=ProofLedger.read_json(self.ledger_path),
            round_count=int(data.get("round_count") or 0),
            task_count=int(data.get("task_count") or 0),
            worker_roles_used=set(_string_list(data.get("worker_roles_used") or [])),
            outcome=CampaignOutcome(str(data.get("outcome") or CampaignOutcome.INCONCLUSIVE)),
            final_reason=str(data.get("final_reason") or ""),
            lkb_context_pack_path=Path(str(data.get("lkb_context_pack_path"))) if data.get("lkb_context_pack_path") else None,
            first_referee_seen=bool(data.get("first_referee_seen") is True),
            revision_appended=bool(data.get("revision_appended") is True),
            literature_response_appended=bool(data.get("literature_response_appended") is True),
            literature_review_response_appended=bool(data.get("literature_review_response_appended") is True),
            run_status=CampaignRunStatus(str(data.get("run_status") or CampaignRunStatus.RUNNING)),
            awaiting_task_id=str(data.get("awaiting_task_id") or ""),
            literature_search_enabled=bool(data.get("config", {}).get("literature_search_enabled") is True)
            if isinstance(data.get("config"), dict)
            else False,
        )
        self._reconcile_state_from_ledger(state)
        return state

    def _reconcile_state_from_ledger(self, state: CampaignState) -> None:
        bundle = ProjectionBuilder().build(state.ledger.to_dict())
        completed_tasks = [task for task in bundle.tasks if task.get("status") == "completed"]
        state.task_count = max(state.task_count, len(completed_tasks))
        task_artifacts = {
            str((artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}).get("task_id") or artifact.get("artifact_id") or ""): artifact
            for artifact in state.ledger.by_type(ArtifactType.TASK)
        }
        for task in completed_tasks:
            artifact = task_artifacts.get(str(task.get("task_id") or ""))
            payload = artifact.get("payload", {}) if artifact and isinstance(artifact.get("payload"), dict) else {}
            worker_type = str(payload.get("assigned_worker_type") or task.get("assigned_worker_type") or "")
            if worker_type:
                state.worker_roles_used.add(worker_type)
        running_tasks = [task for task in bundle.tasks if task.get("status") == "running"]
        if running_tasks and not state.awaiting_task_id:
            state.awaiting_task_id = str(running_tasks[-1].get("task_id") or "")
            state.run_status = CampaignRunStatus.AWAITING_WORKER_OUTPUT

    def _write_json(self, path: Path, data: dict[str, Any] | list[Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def _execution_records(self) -> list[dict[str, Any]]:
        records_path = self.out_dir / "worker-execution.json"
        existing: list[dict[str, Any]] = []
        if records_path.is_file():
            data = json.loads(records_path.read_text(encoding="utf-8"))
            rows = data.get("records", []) if isinstance(data, dict) else []
            if isinstance(rows, list):
                existing = [row for row in rows if isinstance(row, dict)]
        current = [*self.execution.execution_records(), *self._collected_execution_records]
        by_task = {
            str(record.get("task_id") or f"existing-{index}"): record
            for index, record in enumerate(existing)
        }
        for index, record in enumerate(current):
            if isinstance(record, dict):
                by_task[str(record.get("task_id") or f"current-{index}")] = record
        return list(by_task.values())

    def _record_collected_worker_execution(
        self,
        *,
        task_id: str,
        worker_type: str,
        output_path: Path,
        output_artifacts: list[dict[str, Any]],
        schema_repairs: list[dict[str, Any]] | None = None,
    ) -> None:
        schema_repairs = schema_repairs or []
        used_fallback = any(
            str(artifact.get("artifact_id") or "").startswith("fallback-")
            or bool(
                artifact.get("payload", {}).get("supervisor_fallback")
                if isinstance(artifact.get("payload"), dict)
                else False
            )
            for artifact in output_artifacts
        )
        self._collected_execution_records.append(
            {
                "task_id": task_id,
                "worker_type": worker_type,
                "agent_id": "",
                "status": "completed",
                "used_fallback": used_fallback,
                "timeout_seconds": None,
                "elapsed_ms": None,
                "expected_output_path": str(output_path),
                "output_artifact_ids": [
                    str(artifact.get("artifact_id") or "") for artifact in output_artifacts
                ],
                "schema_repair_count": len(schema_repairs),
                "schema_repairs": schema_repairs,
                "collection_source": "campaign_collect",
                "message": "External host worker output collected through Controller validation.",
            }
        )

    def _write_jsonl(self, path: Path, rows: list[dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8")


def run_research_campaign(
    *,
    out_dir: Path,
    lkb_root: Path | None = None,
    proposition_file: Path | None = None,
    proposition_text: str = "",
    proposition_title: str = "",
    proposition_id: str = "",
    proposition_domain: str = "unknown",
    proposition_assumptions: list[str] | None = None,
    proposition_keywords: list[str] | None = None,
    max_rounds: int = 5,
    max_tasks: int = 20,
    overwrite: bool = False,
    worker_execution_mode: WorkerExecutionMode | str = WorkerExecutionMode.LOCAL_FALLBACK,
    literature_search_enabled: bool = False,
    literature_backend: str = "local_fallback",
    literature_max_results: int = 5,
    literature_secrets_path: Path | None = None,
    spawned_subagent_executor: Any | None = None,
) -> dict[str, Any]:
    return CampaignRunner(
        CampaignConfig(
            out_dir=out_dir,
            lkb_root=lkb_root,
            proposition_file=proposition_file,
            proposition_text=proposition_text,
            proposition_title=proposition_title,
            proposition_id=proposition_id,
            proposition_domain=proposition_domain,
            proposition_assumptions=proposition_assumptions or [],
            proposition_keywords=proposition_keywords or [],
            max_rounds=max_rounds,
            max_tasks=max_tasks,
            overwrite=overwrite,
            worker_execution_mode=WorkerExecutionMode(str(worker_execution_mode)),
            literature_search_enabled=literature_search_enabled,
            literature_backend=literature_backend,
            literature_max_results=literature_max_results,
            literature_secrets_path=literature_secrets_path,
            spawned_subagent_executor=spawned_subagent_executor,
        )
    ).run()


def load_proposition(
    *,
    proposition_file: Path | None,
    proposition_text: str = "",
    proposition_title: str = "",
    proposition_id: str = "",
    proposition_domain: str = "unknown",
    proposition_assumptions: list[str] | None = None,
    proposition_keywords: list[str] | None = None,
    lkb_root: Path | None,
) -> PropositionInput:
    if proposition_file:
        return load_proposition_file(proposition_file)
    if proposition_text.strip():
        return load_proposition_text(
            proposition_text,
            title=proposition_title,
            proposition_id=proposition_id,
            domain=proposition_domain,
            assumptions=proposition_assumptions or [],
            keywords=proposition_keywords or [],
        )
    if lkb_root:
        return select_lkb_target(lkb_root)
    return PropositionInput(
        proposition_id="prop-campaign-user-needed",
        title="Human-specified proposition required",
        statement="No proposition file or LKB root was supplied.",
        domain="unknown",
        selected_from_lkb=False,
    )


def load_proposition_text(
    text: str,
    *,
    title: str = "",
    proposition_id: str = "",
    domain: str = "unknown",
    assumptions: list[str] | None = None,
    keywords: list[str] | None = None,
) -> PropositionInput:
    statement = text.strip()
    if not statement:
        raise UniLabValidationError("proposition text requires a non-empty statement")
    normalized_title = title.strip() or _title_from_statement(statement)
    return PropositionInput(
        proposition_id=proposition_id.strip() or make_id("prop-inline-"),
        title=normalized_title,
        statement=statement,
        domain=domain or "unknown",
        assumptions=_string_list(assumptions or []),
        keywords=_string_list(keywords or []),
        selected_from_lkb=False,
    )


def load_proposition_file(path: Path) -> PropositionInput:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UniLabValidationError("proposition file must contain a JSON object")
    title = str(data.get("title") or "User proposition")
    statement = str(data.get("statement") or "").strip()
    if not statement:
        raise UniLabValidationError("proposition file requires statement")
    return PropositionInput(
        proposition_id=str(data.get("proposition_id") or make_id("prop-")),
        title=title,
        statement=statement,
        domain=str(data.get("domain") or "unknown"),
        assumptions=_string_list(data.get("known_assumptions") or data.get("assumptions") or []),
        keywords=_string_list(data.get("keywords") or []),
        desired_proof_style=str(data.get("desired_proof_style") or ""),
        source_constraints=_string_list(data.get("source_constraints") or []),
        selected_from_lkb=False,
    )


def select_lkb_target(lkb_root: Path) -> PropositionInput:
    context_pack = context_pack_path_for_root(lkb_root)
    if context_pack is None:
        raise UniLabValidationError(f"could not find LKB context pack under: {lkb_root}")
    data = json.loads(context_pack.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UniLabValidationError(f"LKB context pack must be a JSON object: {context_pack}")
    candidates = []
    for section in ("primary_cards", "supporting_cards", "background_definitions", "context_items"):
        cards = data.get(section) or []
        if isinstance(cards, list):
            candidates.extend(card for card in cards if isinstance(card, dict))
    selected = select_modest_card(candidates)
    item_id = str(selected.get("item_id") or selected.get("card_id") or make_id("lkb-item-"))
    title = safe_title(selected)
    return PropositionInput(
        proposition_id=f"prop-lkb-{_slug(item_id)}",
        title=title,
        statement=title,
        domain=infer_domain(selected),
        assumptions=[],
        keywords=_string_list(selected.get("keywords") or []),
        lkb_item_id=item_id,
        lkb_source_key=str(selected.get("source_key") or ""),
        lkb_card_id=str(selected.get("card_id") or selected.get("original_card_id") or ""),
        proof_available=bool(selected.get("proof_available") is True or selected.get("proof_pointer")),
        selected_from_lkb=True,
    )


def context_pack_path_for_root(lkb_root: Path | None) -> Path | None:
    if lkb_root is None:
        return None
    candidates = [
        lkb_root / "ebook-tex-context-pack.jsonl",
        lkb_root / "paper-workspace-context-pack.jsonl",
        lkb_root / "codegraph-context-pack.jsonl",
        lkb_root / "context-pack.json",
        lkb_root / "context-pack.jsonl",
        lkb_root / "context_pack.json",
        lkb_root / "context_pack.jsonl",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    matches = sorted(
        path
        for path in lkb_root.glob("*context*pack*.json*")
        if "validation-report" not in path.name and "schema-validation" not in path.name
    )
    return matches[0] if matches else None


def _metadata_safe_lkb_context(*, lkb_root: Path | None, context_pack_path: Path | None) -> dict[str, Any]:
    return {
        "lkb_root_configured": lkb_root is not None,
        "context_pack_available": context_pack_path is not None,
        "context_pack_id": _metadata_safe_path_id(context_pack_path),
        "context_pack_name": context_pack_path.name if context_pack_path is not None else "",
        "metadata_only": True,
        "source_payload_allowed": False,
    }


def _metadata_safe_path_id(path: Path | None) -> str:
    if path is None:
        return ""
    parent = path.parent.name or "context"
    return f"{parent}/{path.name}"


def select_modest_card(cards: list[dict[str, Any]]) -> dict[str, Any]:
    eligible = [card for card in cards if is_modest_card(card)]
    if eligible:
        return sorted(eligible, key=card_rank)[0]
    fallback = [card for card in cards if safe_title(card)]
    if fallback:
        return sorted(fallback, key=card_rank)[0]
    raise UniLabValidationError("LKB context pack did not contain a usable target card")


def is_modest_card(card: dict[str, Any]) -> bool:
    if card.get("needs_range_review") is True:
        return False
    if not bool(card.get("proof_available") is True or card.get("proof_pointer")):
        return False
    if int(card.get("statement_line_count") or 0) > 12:
        return False
    if not safe_title(card):
        return False
    title = safe_title(card).lower()
    modest_terms = (
        "definition",
        "lemma",
        "proposition",
        "theorem",
        "boolean",
        "set",
        "recursive",
        "recursion",
        "model",
        "measure",
        "category",
        "basis",
        "closure",
    )
    return any(term in title for term in modest_terms)


def card_rank(card: dict[str, Any]) -> tuple[int, int, str]:
    title = safe_title(card).lower()
    modest_bonus = 0 if any(term in title for term in ("lemma", "proposition", "definition")) else 1
    line_count = int(card.get("statement_line_count") or 99)
    return (modest_bonus, line_count, title)


def safe_title(card: dict[str, Any]) -> str:
    for key in ("display_title", "generated_title", "semantic_title", "title"):
        value = str(card.get(key) or "").strip()
        if value:
            return value
    return ""


def infer_domain(card: dict[str, Any]) -> str:
    text = " ".join([safe_title(card), " ".join(_string_list(card.get("keywords") or []))]).lower()
    domains = [
        ("boolean", "Boolean algebra"),
        ("recursive", "recursion theory"),
        ("recursion", "recursion theory"),
        ("descriptive", "descriptive set theory"),
        ("model", "model theory"),
        ("measure", "measure/category"),
        ("category", "measure/category"),
        ("set", "elementary set theory"),
    ]
    for needle, domain in domains:
        if needle in text:
            return domain
    return "mathematics"


def _host_supervisor_worker_policy(*, worker_type: str, output_path: Path) -> dict[str, Any]:
    if worker_type == str(WorkerType.PROOF_WORKER):
        return {
            "draft_first": True,
            "first_output_timeout_seconds": 20,
            "final_output_timeout_seconds": 180,
            "interrupt_message": (
                "Draft-First guard: immediately construct a minimal real contract-valid partial or blocked "
                "proof_attempt. Include at least one proof step, required lemmas, and failure diagnostics "
                "from analysis already completed. Return exactly that artifact JSON with no markdown or "
                "commentary; the host will persist it before Controller collect. Use fallback only for safety, "
                "contract, or input-access blockers. Do not include source/proof/private text."
            ),
            "replacement_message": (
                "Replacement UniLab proof worker for one bounded task. Read the spawn request first, then "
                "immediately construct a minimal real partial or blocked proof_attempt. "
                "Include proof_steps, required_lemmas, derived_claims, and failure_diagnostics. "
                "Return exactly the artifact JSON with no markdown or commentary; the host will persist it to "
                f"{output_path}. Use fallback only for safety, contract, or input-access blockers. Do not append "
                "to the ledger or include source/proof/private text."
            ),
        }
    if worker_type == str(WorkerType.REFEREE):
        return {
            "draft_first": True,
            "first_output_timeout_seconds": 20,
            "final_output_timeout_seconds": 180,
            "interrupt_message": (
                "Draft-First guard: immediately construct a real contract-valid non-accepting verdict. "
                "Review the submitted proof/counterexample/objection metadata and include "
                "rationale, concrete blocking_issues, and required_next_tasks. Continue refinement only after "
                "the draft exists. Return exactly the artifact JSON with no markdown or commentary; the host "
                f"will persist it to {output_path}. Use fallback only for safety, contract, or input-access "
                "blockers. Do not include source/proof/private text."
            ),
            "replacement_message": (
                "Replacement UniLab referee for one bounded task. Read the spawn request and submitted artifacts, "
                "then immediately construct a real non-accepting verdict. Include rationale, "
                "blocking_issues, required_next_tasks, accepted_evidence_refs, and rejected_evidence_refs. "
                "Return exactly the artifact JSON with no markdown or commentary; the host will persist it to "
                f"{output_path}. Use fallback only for safety, contract, or input-access blockers. Do not append "
                "to the ledger or include source/proof/private text."
            ),
        }
    return {
        "draft_first": True,
        "first_output_timeout_seconds": 20,
        "final_output_timeout_seconds": 180,
        "interrupt_message": (
            "Draft-First guard: immediately construct a real role-appropriate contract-valid artifact. "
            "A blocked, negative, or missing-evidence result must contain concrete diagnostics rather than copied "
            "fallback content. Return exactly the artifact JSON with no markdown or commentary; the host will "
            f"persist it to {output_path}. Do not include source-derived or private text."
        ),
        "replacement_message": (
            "Replacement UniLab worker for one bounded task. Read the spawn request first. "
            "Immediately produce a real role-appropriate artifact with concrete diagnostics and return exactly "
            f"that JSON with no markdown or commentary. The host will persist it to {output_path}. "
            "Do not copy fallback artifacts, append to the ledger, or include source-derived/private text."
        ),
    }


def _academic_content_timeline(ledger_data: dict[str, Any]) -> list[str]:
    artifacts = ledger_data.get("artifacts", [])
    if not isinstance(artifacts, list):
        artifacts = []
    lines = [
        "## Academic Content Timeline",
        "",
        "This section records the mathematical content produced during the campaign. It omits controller/task plumbing and source/proof text.",
    ]
    rendered_count = 0
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        rendered = _render_academic_artifact(artifact, index=rendered_count + 1)
        if not rendered:
            continue
        if rendered_count:
            lines.append("")
        lines.extend(rendered)
        rendered_count += 1
    if rendered_count == 0:
        lines.extend(["", "- No academic worker artifacts have been collected yet."])
    return lines


def _round_narrative(ledger_data: dict[str, Any]) -> list[str]:
    artifacts = ledger_data.get("artifacts", [])
    if not isinstance(artifacts, list):
        artifacts = []
    artifact_by_id = {str(artifact.get("artifact_id") or ""): artifact for artifact in artifacts if isinstance(artifact, dict)}
    task_outputs = _task_output_refs(artifacts)
    task_graphs = [artifact for artifact in artifacts if artifact.get("artifact_type") == str(ArtifactType.TASK_GRAPH)]
    lines = [
        "## Round Narrative",
        "",
        "This section summarizes the actual research content produced in each research cycle. A cycle corresponds to one TaskGraph; literature-response and referee-follow-up cycles may occur inside the same controller round.",
    ]
    if not task_graphs:
        lines.append("- No task graph has been executed yet.")
        return lines
    for index, graph in enumerate(task_graphs, start=1):
        payload = graph.get("payload", {}) if isinstance(graph.get("payload"), dict) else {}
        graph_id = str(graph.get("artifact_id") or payload.get("task_graph_id") or f"round-{index}")
        task_ids = _task_ids_from_graph(payload)
        outputs = [
            artifact_by_id[ref]
            for task_id in task_ids
            for ref in task_outputs.get(task_id, [])
            if ref in artifact_by_id
        ]
        if not outputs and not task_ids:
            continue
        lines.extend(
            [
                "",
                f"### Round {index}: {_safe_report_text(graph_id, max_length=120)}",
                f"- Strategy actions: {', '.join(_string_list(payload.get('strategy_actions', []))) or 'initial route execution'}",
                f"- Workers scheduled: {', '.join(_worker_roles_for_graph(payload)) or 'none'}",
            ]
        )
        lines.extend(_round_evidence_summary(outputs))
        lines.extend(_round_literature_summary(outputs))
        lines.extend(_round_proof_summary(outputs))
        lines.extend(_round_objection_summary(outputs))
        lines.extend(_round_counterexample_summary(outputs))
        lines.extend(_round_verdict_summary(outputs))
    return lines


def _task_output_refs(artifacts: list[dict[str, Any]]) -> dict[str, list[str]]:
    outputs: dict[str, list[str]] = {}
    for artifact in artifacts:
        if artifact.get("artifact_type") != str(ArtifactType.TASK_STATUS):
            continue
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        task_id = str(payload.get("task_id") or "")
        if not task_id:
            continue
        refs = _string_list(payload.get("output_refs", []))
        if refs:
            outputs[task_id] = refs
    return outputs


def _task_ids_from_graph(payload: dict[str, Any]) -> list[str]:
    task_ids: list[str] = []
    nodes = payload.get("nodes", [])
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, dict) and str(node.get("task_id") or ""):
                task_ids.append(str(node.get("task_id")))
    return task_ids


def _worker_roles_for_graph(payload: dict[str, Any]) -> list[str]:
    roles: list[str] = []
    nodes = payload.get("nodes", [])
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict):
                continue
            role = str(node.get("worker_type") or "")
            if role and role not in roles:
                roles.append(role)
    return roles


def _round_evidence_summary(outputs: list[dict[str, Any]]) -> list[str]:
    evidence = [artifact for artifact in outputs if artifact.get("artifact_type") == str(ArtifactType.EVIDENCE)]
    if not evidence:
        return ["- Evidence: none produced in this round."]
    counts: dict[str, int] = {}
    for artifact in evidence:
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        kind = str(payload.get("kind") or "unknown")
        counts[kind] = counts.get(kind, 0) + 1
    sample_refs = [
        str(artifact.get("artifact_id") or "")
        for artifact in evidence
        if str(artifact.get("artifact_id") or "")
    ][:5]
    return [
        f"- Evidence: {json.dumps(dict(sorted(counts.items())), sort_keys=True)}",
        f"- Evidence refs: {', '.join(sample_refs) or 'none'}",
    ]


def _round_literature_summary(outputs: list[dict[str, Any]]) -> list[str]:
    searches = [artifact for artifact in outputs if artifact.get("artifact_type") == str(ArtifactType.LITERATURE_SEARCH)]
    if not searches:
        return []
    lines = ["- Literature:"]
    for search in searches:
        payload = search.get("payload", {}) if isinstance(search.get("payload"), dict) else {}
        leads = payload.get("reading_leads", [])
        candidates = payload.get("candidate_papers", [])
        lines.append(
            "  "
            f"{search.get('artifact_id')}: "
            f"{len(candidates) if isinstance(candidates, list) else 0} candidates, "
            f"{len(leads) if isinstance(leads, list) else 0} reading leads, "
            f"novelty risk {payload.get('novelty_risk', 'unknown')}"
        )
        if isinstance(leads, list):
            for lead in leads[:3]:
                if isinstance(lead, dict):
                    lines.append(
                        f"  Lead: {_safe_report_text(lead.get('title_or_query') or lead.get('lead_id'), max_length=180)}"
                    )
    return lines


def _round_proof_summary(outputs: list[dict[str, Any]]) -> list[str]:
    proofs = [artifact for artifact in outputs if artifact.get("artifact_type") == str(ArtifactType.PROOF_ATTEMPT)]
    if not proofs:
        return []
    lines = ["- Proof attempts:"]
    for proof in proofs:
        payload = proof.get("payload", {}) if isinstance(proof.get("payload"), dict) else {}
        steps = payload.get("proof_steps", [])
        required_lemmas = payload.get("required_lemmas", [])
        diagnostics = payload.get("failure_diagnostics", [])
        alignment = payload.get("evidence_alignment", {}) if isinstance(payload.get("evidence_alignment"), dict) else {}
        lines.append(
            "  "
            f"{proof.get('artifact_id')}: status {payload.get('status', 'unknown')}; "
            f"{len(steps) if isinstance(steps, list) else 0} steps; "
            f"LKB statement refs {alignment.get('lkb_statement_ref_count', 0)}; "
            f"LKB proof refs {alignment.get('lkb_proof_ref_count', 0)}"
        )
        if isinstance(steps, list) and steps:
            first_step = steps[0] if isinstance(steps[0], dict) else {}
            lines.append(f"  First step: {_safe_report_text(first_step.get('claim'), max_length=240)}")
        if isinstance(required_lemmas, list) and required_lemmas:
            lines.append(f"  Required lemmas: {_safe_report_text(required_lemmas, max_length=300)}")
        if isinstance(diagnostics, list) and diagnostics:
            lines.append(f"  Main diagnostic: {_safe_report_text(diagnostics[0], max_length=260)}")
    return lines


def _round_objection_summary(outputs: list[dict[str, Any]]) -> list[str]:
    objections = [artifact for artifact in outputs if artifact.get("artifact_type") == str(ArtifactType.OBJECTION)]
    if not objections:
        return []
    lines = ["- Objections / audits:"]
    for objection in objections:
        payload = objection.get("payload", {}) if isinstance(objection.get("payload"), dict) else {}
        lines.append(
            "  "
            f"{objection.get('artifact_id')}: {payload.get('severity', 'needs_review')} - "
            f"{_safe_report_text(payload.get('summary'), max_length=260)}"
        )
    return lines


def _round_counterexample_summary(outputs: list[dict[str, Any]]) -> list[str]:
    counterexamples = [artifact for artifact in outputs if artifact.get("artifact_type") == str(ArtifactType.COUNTEREXAMPLE)]
    if not counterexamples:
        return []
    lines = ["- Counterexample search:"]
    for counterexample in counterexamples:
        payload = counterexample.get("payload", {}) if isinstance(counterexample.get("payload"), dict) else {}
        lines.append(
            "  "
            f"{counterexample.get('artifact_id')}: status {payload.get('status', 'unknown')}; "
            f"{_safe_report_text(payload.get('construction_handle'), max_length=220)}"
        )
    return lines


def _round_verdict_summary(outputs: list[dict[str, Any]]) -> list[str]:
    verdicts = [artifact for artifact in outputs if artifact.get("artifact_type") == str(ArtifactType.VERDICT)]
    if not verdicts:
        return []
    lines = ["- Referee:"]
    for verdict in verdicts:
        payload = verdict.get("payload", {}) if isinstance(verdict.get("payload"), dict) else {}
        lines.append(
            "  "
            f"{verdict.get('artifact_id')}: {payload.get('status', 'unknown')} - "
            f"{_safe_report_text(payload.get('rationale'), max_length=320)}"
        )
        blockers = payload.get("blocking_issues", [])
        if isinstance(blockers, list) and blockers:
            lines.append(f"  Main blocker: {_safe_report_text(blockers[0], max_length=300)}")
        next_tasks = payload.get("required_next_tasks", [])
        if isinstance(next_tasks, list) and next_tasks:
            lines.append(f"  Next tasks requested: {', '.join(str(task) for task in next_tasks[:6])}")
    return lines


def _render_academic_artifact(artifact: dict[str, Any], *, index: int) -> list[str]:
    artifact_type = str(artifact.get("artifact_type") or "")
    payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
    artifact_id = str(artifact.get("artifact_id") or "")
    if artifact_type == str(ArtifactType.PROPOSITION):
        return [
            f"### {index}. Proposition",
            "",
            f"- Title: {_safe_report_text(payload.get('title') or payload.get('statement') or artifact_id)}",
            f"- Claim: {_safe_report_text(payload.get('statement') or payload.get('title') or '')}",
            *_render_report_list("Assumptions", payload.get("assumptions", [])),
        ]
    if artifact_type == str(ArtifactType.ROUTE):
        return [
            f"### {index}. Strategy Route",
            "",
            f"- Route: {_safe_report_text(payload.get('title') or artifact_id)}",
            f"- Plan: {_safe_report_text(payload.get('rationale') or payload.get('kind') or '')}",
            *_render_report_list("Dependencies", payload.get("dependencies", [])),
        ]
    if artifact_type == str(ArtifactType.EVIDENCE):
        return [
            f"### {index}. Evidence Signal",
            "",
            f"- Kind: {_safe_report_text(payload.get('kind'))}",
            f"- Supports: {_safe_report_text(payload.get('supports'))}",
            f"- Provenance: {_safe_report_text(payload.get('provenance_label'))}",
        ]
    if artifact_type == str(ArtifactType.LKB_FEEDBACK_REQUEST):
        return [
            f"### {index}. LKB Feedback Request",
            "",
            f"- Request: {_safe_report_text(payload.get('request_type'))}",
            f"- Reason: {_safe_report_text(payload.get('reason'))}",
            f"- Blocking: {_safe_report_text(payload.get('blocking'))}",
        ]
    if artifact_type == str(ArtifactType.ASSUMPTION_MODIFICATION):
        return [
            f"### {index}. Assumption / Definition Adjustment",
            "",
            f"- Kind: {_safe_report_text(payload.get('kind'))}",
            f"- Motivation: {_safe_report_text(payload.get('motivation_type'))}",
            f"- Proposed statement: {_safe_report_text(payload.get('proposed_statement') or 'not specified')}",
        ]
    if artifact_type == str(ArtifactType.COUNTEREXAMPLE):
        return [
            f"### {index}. Counterexample Search",
            "",
            f"- Status: {_safe_report_text(payload.get('status'))}",
            f"- Construction handle: {_safe_report_text(payload.get('construction_handle'))}",
            f"- Claim targeted: {_safe_report_text(payload.get('violates_claim'))}",
            *_render_report_list("Assumptions used", payload.get("assumptions_used", [])),
            *_render_report_list("Suggested repairs", payload.get("suggested_repairs", [])),
            *_render_report_list("Failed attempts", payload.get("failed_attempts", [])),
        ]
    if artifact_type == str(ArtifactType.PROOF_ATTEMPT):
        lines = [
            f"### {index}. Proof Attempt",
            "",
            f"- Status: {_safe_report_text(payload.get('status'))}",
            f"- Provenance: {_safe_report_text(payload.get('provenance_label'))}",
        ]
        proof_steps = payload.get("proof_steps", [])
        if isinstance(proof_steps, list) and proof_steps:
            lines.extend(["", "Proof steps:"])
            for step_index, step in enumerate(proof_steps, start=1):
                if not isinstance(step, dict):
                    continue
                claim = _safe_report_text(step.get("claim") or step.get("description") or "")
                justification = _safe_report_text(step.get("justification") or "")
                if claim:
                    lines.append(f"- {step_index}. {claim}")
                if justification:
                    lines.append(f"  Justification: {justification}")
        lines.extend(_render_report_list("Derived claims", payload.get("derived_claims", [])))
        lines.extend(_render_report_list("Required lemmas", payload.get("required_lemmas", [])))
        alignment = payload.get("evidence_alignment")
        if isinstance(alignment, dict):
            lines.extend(
                [
                    "",
                    "Evidence alignment:",
                    f"- Claim id: {_safe_report_text(alignment.get('claim_id'))}",
                    f"- LKB statement refs: {_safe_report_text(alignment.get('lkb_statement_ref_count'))}",
                    f"- LKB proof refs: {_safe_report_text(alignment.get('lkb_proof_ref_count'))}",
                    f"- Cited refs: {_safe_report_text(len(alignment.get('cited_evidence_refs', [])) if isinstance(alignment.get('cited_evidence_refs'), list) else 0)}",
                    f"- Uncited refs: {_safe_report_text(len(alignment.get('uncited_evidence_refs', [])) if isinstance(alignment.get('uncited_evidence_refs'), list) else 0)}",
                ]
            )
        lines.extend(_render_report_list("Literature lead refs", payload.get("literature_lead_refs", [])))
        lines.extend(_render_report_list("Literature context evidence refs", payload.get("literature_context_evidence_refs", [])))
        lines.extend(_render_report_list("Literature next actions", payload.get("literature_next_actions", [])))
        lines.extend(_render_report_list("Failure diagnostics", payload.get("failure_diagnostics", [])))
        return lines
    if artifact_type == str(ArtifactType.OBJECTION):
        return [
            f"### {index}. Objection / Skeptic Note",
            "",
            f"- Severity: {_safe_report_text(payload.get('severity'))}",
            f"- Summary: {_safe_report_text(payload.get('summary'))}",
            *_render_report_list("Details", payload.get("details", [])),
            *_render_report_list("Suggested next tasks", payload.get("suggested_next_tasks", [])),
        ]
    if artifact_type == str(ArtifactType.LITERATURE_SEARCH):
        lines = [
            f"### {index}. Literature Search Signal",
            "",
            f"- Backend: {_safe_report_text(payload.get('backend'))}",
            f"- Novelty risk: {_safe_report_text(payload.get('novelty_risk'))}",
            *_render_report_list("Query variants", payload.get("query_variants", []), limit=5),
        ]
        candidates = payload.get("candidate_papers", [])
        if isinstance(candidates, list) and candidates:
            lines.extend(["", "Candidate metadata:"])
            for candidate in candidates[:5]:
                if not isinstance(candidate, dict):
                    continue
                title = _safe_report_text(candidate.get("title") or candidate.get("candidate_id") or "")
                reason = _safe_report_text(candidate.get("why_relevant") or "")
                if title:
                    lines.append(f"- {title}")
                if reason:
                    lines.append(f"  Relevance: {reason}")
        reading_leads = payload.get("reading_leads", [])
        if isinstance(reading_leads, list) and reading_leads:
            lines.extend(["", "Reading leads for downstream workers:"])
            for lead in reading_leads[:5]:
                if not isinstance(lead, dict):
                    continue
                title = _safe_report_text(lead.get("title_or_query") or lead.get("title") or lead.get("lead_id") or "")
                possible_use = _safe_report_text(lead.get("possible_use") or "")
                why_read = _safe_report_text(lead.get("why_read") or "")
                if title:
                    suffix = f" [{possible_use}]" if possible_use else ""
                    lines.append(f"- {title}{suffix}")
                if why_read:
                    lines.append(f"  Why read: {why_read}")
        lines.extend(_render_report_list("Proof strategy leads", payload.get("proof_strategy_leads", []), limit=5))
        lines.extend(_render_report_list("Possible variants", payload.get("possible_variants", []), limit=5))
        lines.extend(_render_report_list("Possible counterexample leads", payload.get("possible_counterexample_leads", []), limit=5))
        return lines
    if artifact_type == str(ArtifactType.VERDICT):
        return [
            f"### {index}. Referee Verdict",
            "",
            f"- Status: {_safe_report_text(payload.get('status'))}",
            f"- Final label: {_safe_report_text(payload.get('final_label'))}",
            f"- Rationale: {_safe_report_text(payload.get('rationale'))}",
            *_render_report_list("Blocking issues", payload.get("blocking_issues", [])),
            *_render_report_list("Reviewed literature lead refs", payload.get("reviewed_literature_lead_refs", [])),
            *_render_report_list("Reviewed literature evidence refs", payload.get("reviewed_literature_evidence_refs", [])),
            *_render_report_list("Literature next actions", payload.get("literature_next_actions", [])),
            *_render_report_list("Required next tasks", payload.get("required_next_tasks", [])),
        ]
    return []


def _render_report_list(label: str, value: Any, *, limit: int = 8) -> list[str]:
    items = _report_items(value)
    if not items:
        return []
    lines = [f"- {label}:"]
    for item in items[:limit]:
        lines.append(f"  - {_safe_report_text(item)}")
    if len(items) > limit:
        lines.append(f"  - ... {len(items) - limit} more")
    return lines


def _report_items(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if value is None or value == "":
        return []
    return [value]


def _safe_report_text(value: Any, *, max_length: int = 600) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        allowed_parts = []
        for key, child in value.items():
            key_text = str(key)
            if _forbidden_report_key(key_text):
                continue
            rendered = _safe_report_text(child, max_length=180)
            if rendered:
                allowed_parts.append(f"{key_text}: {rendered}")
        text = "; ".join(allowed_parts)
    elif isinstance(value, list):
        text = "; ".join(_safe_report_text(item, max_length=180) for item in value)
    else:
        text = str(value)
    text = " ".join(text.split())
    if len(text) > max_length:
        return text[: max_length - 3].rstrip() + "..."
    return text


def _forbidden_report_key(key: str) -> bool:
    normalized = key.lower()
    forbidden = {
        "source_excerpt",
        "statement_excerpt",
        "proof_excerpt",
        "statement_text",
        "proof_text",
        "raw_source_text",
        "retrieval_text",
        "source_payload",
    }
    return normalized in forbidden or normalized.endswith("_text")


def _count_payload_values(artifacts: list[dict[str, Any]], field_name: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for artifact in artifacts:
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        value = str(payload.get(field_name) or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def _proof_evidence_refs(payload: dict[str, Any], proof_steps: list[Any]) -> list[str]:
    refs: list[str] = []
    refs.extend(_string_list(payload.get("evidence_refs", [])))
    for step in proof_steps:
        if not isinstance(step, dict):
            continue
        refs.extend(_string_list(step.get("evidence_refs", [])))
    return sorted(set(refs))


def _literature_review_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    review = payload.get("literature_candidate_review")
    return review if isinstance(review, dict) else {}


def _artifact_index(artifacts: list[dict[str, Any]], artifact_id: str) -> int | None:
    for index, artifact in enumerate(artifacts):
        if str(artifact.get("artifact_id") or "") == artifact_id:
            return index
    return None


def _referee_progress_signature(
    artifacts: list[dict[str, Any]],
    *,
    before_artifact_id: str,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    limit = _artifact_index(artifacts, before_artifact_id)
    scoped = artifacts if limit is None else artifacts[:limit]
    signature: dict[str, set[str]] = {
        "lkb_statement_sources": set(),
        "lkb_proof_sources": set(),
        "external_sources": set(),
        "route_ids": set(),
        "required_lemma_targets": set(),
        "proof_shapes": set(),
        "literature_leads": set(),
    }
    evidence_ref_sources: dict[str, str] = {}
    for artifact in scoped:
        artifact_type = str(artifact.get("artifact_type") or "")
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        if artifact_type == str(ArtifactType.EVIDENCE):
            kind = str(payload.get("kind") or "")
            claim_id = str(payload.get("claim_id") or "")
            source_id = str(payload.get("source_qualified_item_id") or payload.get("context_pack_id") or "")
            if not source_id:
                continue
            key = f"{claim_id}:{source_id}"
            artifact_id = str(artifact.get("artifact_id") or "")
            if artifact_id:
                evidence_ref_sources[artifact_id] = f"{kind}:{key}"
            if kind == "lkb_statement":
                signature["lkb_statement_sources"].add(key)
            elif kind == "lkb_proof":
                signature["lkb_proof_sources"].add(key)
            elif kind == "external_source":
                signature["external_sources"].add(key)
        elif artifact_type == str(ArtifactType.ROUTE):
            route_id = str(payload.get("route_id") or artifact.get("artifact_id") or "")
            if route_id:
                signature["route_ids"].add(route_id)
        elif artifact_type == str(ArtifactType.PROOF_ATTEMPT):
            proof_status = str(payload.get("status") or "")
            evidence_refs = ",".join(
                sorted({evidence_ref_sources.get(ref, ref) for ref in _string_list(payload.get("evidence_refs", []))})
            )
            required_lemmas = payload.get("required_lemmas", [])
            if isinstance(required_lemmas, list):
                for lemma in required_lemmas:
                    if isinstance(lemma, dict):
                        text = str(
                            lemma.get("lemma_id")
                            or lemma.get("statement")
                            or lemma.get("statement_shape")
                            or lemma.get("claim")
                            or ""
                        ).strip()
                    else:
                        text = str(lemma or "").strip()
                    if text and not _is_operational_required_lemma(text):
                        signature["required_lemma_targets"].add(text)
            signature["proof_shapes"].add(f"{proof_status}:{evidence_refs}:{len(signature['required_lemma_targets'])}")
        elif artifact_type == str(ArtifactType.LITERATURE_SEARCH):
            leads = payload.get("reading_leads", [])
            if isinstance(leads, list):
                for lead in leads:
                    if not isinstance(lead, dict):
                        continue
                    lead_id = str(lead.get("lead_id") or lead.get("candidate_id") or "").strip()
                    if lead_id:
                        signature["literature_leads"].add(lead_id)
    return tuple((key, tuple(sorted(values))) for key, values in sorted(signature.items()))


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if item is not None and str(item).strip()]


def _title_from_statement(statement: str) -> str:
    words = statement.replace("\n", " ").split()
    if not words:
        return "User proposition"
    title = " ".join(words[:12])
    if len(words) > 12:
        title += "..."
    return title


def _required_lemma_targets_from_proof(proof_artifact: dict[str, Any]) -> list[dict[str, Any]]:
    payload = proof_artifact.get("payload", {}) if isinstance(proof_artifact.get("payload"), dict) else {}
    raw_lemmas = payload.get("required_lemmas", [])
    if not isinstance(raw_lemmas, list):
        return []
    proof_artifact_id = str(proof_artifact.get("artifact_id") or payload.get("proof_attempt_id") or "")
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_lemmas, start=1):
        target = _required_lemma_target(raw, index=index, proof_artifact_id=proof_artifact_id)
        if not target:
            continue
        key = str(target.get("lemma_id") or target.get("query") or "")
        if key in seen:
            continue
        seen.add(key)
        targets.append(target)
        if len(targets) >= 5:
            break
    return targets


def _required_lemma_target(raw: Any, *, index: int, proof_artifact_id: str) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        statement = str(
            raw.get("statement_shape")
            or raw.get("statement")
            or raw.get("claim")
            or raw.get("title")
            or raw.get("description")
            or ""
        ).strip()
        if not statement:
            return None
        lemma_id = str(raw.get("lemma_id") or raw.get("id") or raw.get("claim_id") or "").strip()
        if not lemma_id:
            lemma_id = f"lemma-{index}-{_slug(statement)[:48]}"
        target = {
            "target_type": "required_lemma",
            "lemma_id": lemma_id,
            "statement": statement,
            "query": statement,
            "source_proof_attempt_ref": proof_artifact_id,
            "metadata_only": True,
        }
        for field in ("role", "status", "priority", "confidence"):
            if raw.get(field):
                target[field] = str(raw[field])
        return target
    statement = str(raw or "").strip()
    if not statement or _is_operational_required_lemma(statement):
        return None
    return {
        "target_type": "required_lemma",
        "lemma_id": f"lemma-{index}-{_slug(statement)[:48]}",
        "statement": statement,
        "query": statement,
        "source_proof_attempt_ref": proof_artifact_id,
        "metadata_only": True,
    }


def _is_operational_required_lemma(statement: str) -> bool:
    normalized = statement.strip().lower()
    operational_markers = (
        "dereferenced lkb",
        "evidence ref",
        "real proof worker",
        "human reviewer",
        "referee review",
        "literature reading leads",
        "resolved blocker",
        "proof continuation",
        "proof_obligations_unresolved",
    )
    return any(marker in normalized for marker in operational_markers)


def _slug(value: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "-" for ch in value)[:80].strip("-") or "target"
