"""Core UniLab schemas.

These dataclasses intentionally model the blueprint's smallest useful state:
routes, tasks, evidence, and verdicts stored in an append-only ledger.  They do
not preserve AP-3 ProofRun/Subgoal/AgentTurn semantics.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import uuid4


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def make_id(prefix: str) -> str:
    return f"{prefix}{uuid4().hex[:12]}"


def to_plain(value: Any) -> Any:
    if is_dataclass(value):
        return {key: to_plain(child) for key, child in asdict(value).items() if child is not None}
    if isinstance(value, StrEnum):
        return str(value)
    if isinstance(value, list):
        return [to_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_plain(child) for key, child in value.items()}
    return value


class ActorType(StrEnum):
    CONTROLLER = "controller"
    STRATEGY = "strategy"
    WORKER = "worker"
    REFEREE = "referee"
    SYSTEM = "system"


class ProvenanceLabel(StrEnum):
    LKB_SUPPORTED = "LKB-supported"
    EXTERNALLY_SOURCED = "externally sourced"
    ORIGINAL_REASONING = "original reasoning"
    CONJECTURAL = "conjectural"
    UNVERIFIED = "unverified"


class ArtifactType(StrEnum):
    PROPOSITION = "proposition"
    ROUTE = "route"
    ROUTE_STATUS = "route_status"
    TASK_GRAPH = "task_graph"
    TASK = "task"
    TASK_STATUS = "task_status"
    PROOF_ATTEMPT = "proof_attempt"
    COUNTEREXAMPLE = "counterexample"
    EVIDENCE = "evidence"
    ASSUMPTION_MODIFICATION = "assumption_modification"
    OBJECTION = "objection"
    VERDICT = "verdict"
    LKB_FEEDBACK_REQUEST = "lkb_feedback_request"
    LITERATURE_SEARCH = "literature_search"


class EvidenceKind(StrEnum):
    CONTEXT_PACK = "context_pack"
    LKB_STATEMENT = "lkb_statement"
    LKB_PROOF = "lkb_proof"
    EXTERNAL_SOURCE = "external_source"
    EXECUTABLE_RESULT = "executable_result"


@dataclass
class Artifact:
    artifact_id: str
    artifact_type: ArtifactType
    created_by: ActorType
    created_at: str = field(default_factory=now_iso)
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)


@dataclass
class Route:
    proposition_id: str
    kind: str
    title: str
    rationale: str
    target_claim_ids: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    status: str = "proposed"
    priority: str = "medium"
    provenance_label: ProvenanceLabel = ProvenanceLabel.CONJECTURAL
    route_id: str = field(default_factory=lambda: make_id("route-"))

    def artifact(self) -> Artifact:
        return Artifact(
            artifact_id=self.route_id,
            artifact_type=ArtifactType.ROUTE,
            created_by=ActorType.STRATEGY,
            payload=to_plain(self),
        )


@dataclass
class RouteStatus:
    route_id: str
    status: str
    reason: str = ""
    verdict_refs: list[str] = field(default_factory=list)
    status_id: str = field(default_factory=lambda: make_id("route-status-"))

    def artifact(self) -> Artifact:
        return Artifact(
            artifact_id=self.status_id,
            artifact_type=ArtifactType.ROUTE_STATUS,
            created_by=ActorType.CONTROLLER,
            payload=to_plain(self),
        )


@dataclass
class Task:
    route_id: str
    kind: str
    objective: str
    owner: str
    assigned_worker_type: str
    task_graph_id: str | None = None
    depends_on: list[str] = field(default_factory=list)
    input_refs: list[str] = field(default_factory=list)
    expected_outputs: list[str] = field(default_factory=list)
    status: str = "pending"
    task_id: str = field(default_factory=lambda: make_id("task-"))

    def artifact(self) -> Artifact:
        return Artifact(
            artifact_id=self.task_id,
            artifact_type=ArtifactType.TASK,
            created_by=ActorType.CONTROLLER,
            payload=to_plain(self),
        )


@dataclass
class TaskGraph:
    proposition_id: str
    route_id: str
    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    graph_status: str = "proposed"
    stop_conditions: list[str] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=dict)
    priority: dict[str, Any] = field(default_factory=dict)
    confidence: dict[str, Any] = field(default_factory=dict)
    task_graph_id: str = field(default_factory=lambda: make_id("task-graph-"))

    def artifact(self) -> Artifact:
        return Artifact(
            artifact_id=self.task_graph_id,
            artifact_type=ArtifactType.TASK_GRAPH,
            created_by=ActorType.STRATEGY,
            payload=to_plain(self),
        )


@dataclass
class TaskStatus:
    task_id: str
    status: str
    reason: str = ""
    output_refs: list[str] = field(default_factory=list)
    status_id: str = field(default_factory=lambda: make_id("task-status-"))

    def artifact(self) -> Artifact:
        return Artifact(
            artifact_id=self.status_id,
            artifact_type=ArtifactType.TASK_STATUS,
            created_by=ActorType.CONTROLLER,
            payload=to_plain(self),
        )


@dataclass
class EvidenceRef:
    kind: EvidenceKind
    claim_id: str
    supports: str
    provenance_label: ProvenanceLabel
    source_qualified_item_id: str | None = None
    context_pack_id: str | None = None
    dereferenced: bool = False
    local_private: bool = True
    source_payload_included: bool = False
    evidence_id: str = field(default_factory=lambda: make_id("evidence-"))

    def artifact(self) -> Artifact:
        return Artifact(
            artifact_id=self.evidence_id,
            artifact_type=ArtifactType.EVIDENCE,
            created_by=ActorType.WORKER,
            payload=to_plain(self),
        )


@dataclass
class Verdict:
    referee: str
    target_type: str
    target_id: str
    status: str
    rationale: str
    final_label: ProvenanceLabel
    blocking_issues: list[str] = field(default_factory=list)
    accepted_evidence_refs: list[str] = field(default_factory=list)
    rejected_evidence_refs: list[str] = field(default_factory=list)
    required_next_tasks: list[str] = field(default_factory=list)
    verdict_id: str = field(default_factory=lambda: make_id("verdict-"))

    def artifact(self) -> Artifact:
        return Artifact(
            artifact_id=self.verdict_id,
            artifact_type=ArtifactType.VERDICT,
            created_by=ActorType.REFEREE,
            payload=to_plain(self),
        )
