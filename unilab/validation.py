"""UniLab validation and governance gates."""

from __future__ import annotations

from typing import Any

from ap3.validation import validate_no_forbidden_claims

from .schema import ActorType, ArtifactType, EvidenceKind, ProvenanceLabel


class UniLabValidationError(ValueError):
    """Raised when a UniLab artifact violates blueprint constraints."""


ROLE_ALLOWED_ARTIFACTS = {
    ActorType.CONTROLLER: {ArtifactType.ROUTE_STATUS, ArtifactType.TASK, ArtifactType.TASK_STATUS},
    ActorType.STRATEGY: {ArtifactType.ROUTE, ArtifactType.TASK_GRAPH, ArtifactType.ASSUMPTION_MODIFICATION},
    ActorType.WORKER: {
        ArtifactType.PROOF_ATTEMPT,
        ArtifactType.COUNTEREXAMPLE,
        ArtifactType.EVIDENCE,
        ArtifactType.OBJECTION,
        ArtifactType.LKB_FEEDBACK_REQUEST,
        ArtifactType.LITERATURE_SEARCH,
    },
    ActorType.REFEREE: {ArtifactType.VERDICT},
    ActorType.SYSTEM: {ArtifactType.PROPOSITION},
}


def coerce_actor(value: Any) -> ActorType:
    try:
        return ActorType(str(value))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid UniLab actor type: {value}") from exc


def coerce_artifact_type(value: Any) -> ArtifactType:
    try:
        return ArtifactType(str(value))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid UniLab artifact type: {value}") from exc


def validate_file_id(value: Any, label: str) -> None:
    """Artifact and task IDs are later used as single file or directory names."""
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise UniLabValidationError(f"{label} must be a nonempty identifier")
    forbidden = '/\\<>"|?*' if label == 'artifact_id' else '/\\:<>"|?*'
    if any(c in forbidden or ord(c) < 32 for c in value) or value.endswith((".", " ")):
        raise UniLabValidationError(f"{label} must be a portable filename component")


def validate_artifact(artifact: dict[str, Any]) -> None:
    required = {"artifact_id", "artifact_type", "created_by", "payload"}
    missing = sorted(required - artifact.keys())
    if missing:
        raise UniLabValidationError(f"artifact missing required fields: {', '.join(missing)}")

    validate_file_id(artifact["artifact_id"], "artifact_id")
    actor = coerce_actor(artifact["created_by"])
    artifact_type = coerce_artifact_type(artifact["artifact_type"])
    if artifact_type not in ROLE_ALLOWED_ARTIFACTS[actor]:
        raise UniLabValidationError(f"{actor} cannot append {artifact_type} artifacts")

    payload = artifact.get("payload")
    if not isinstance(payload, dict):
        raise UniLabValidationError("artifact payload must be an object")
    validate_no_forbidden_claims(payload)

    if artifact_type == ArtifactType.ROUTE_STATUS:
        validate_route_status(payload)
    elif artifact_type == ArtifactType.TASK_GRAPH:
        validate_task_graph(payload)
    elif artifact_type == ArtifactType.TASK:
        validate_task(payload)
    elif artifact_type == ArtifactType.TASK_STATUS:
        validate_task_status(payload)
    elif artifact_type == ArtifactType.EVIDENCE:
        validate_evidence(payload)
    elif artifact_type == ArtifactType.VERDICT:
        validate_verdict(payload)
    elif artifact_type == ArtifactType.LKB_FEEDBACK_REQUEST:
        validate_lkb_feedback_request(payload)
    elif artifact_type == ArtifactType.LITERATURE_SEARCH:
        validate_literature_search(payload)


def validate_task(payload: dict[str, Any]) -> None:
    validate_file_id(payload.get("task_id"), "task_id")
    owner = str(payload.get("owner") or "").strip()
    if not owner:
        raise UniLabValidationError("task must have exactly one owner")
    if "," in owner or isinstance(payload.get("owner"), list):
        raise UniLabValidationError("task owner must be one scalar owner")
    if not payload.get("assigned_worker_type"):
        raise UniLabValidationError("task must have an assigned_worker_type")
    depends_on = payload.get("depends_on", [])
    if not isinstance(depends_on, list):
        raise UniLabValidationError("task depends_on must be a list")
    task_id = str(payload.get("task_id") or "").strip()
    if task_id and task_id in {str(item) for item in depends_on}:
        raise UniLabValidationError("task cannot depend on itself")
    if payload.get("task_graph_id") is not None and not str(payload.get("task_graph_id") or "").strip():
        raise UniLabValidationError("task task_graph_id must be non-empty when present")


def validate_task_graph(payload: dict[str, Any]) -> None:
    if not str(payload.get("task_graph_id") or "").strip():
        raise UniLabValidationError("task_graph requires task_graph_id")
    if not str(payload.get("proposition_id") or "").strip():
        raise UniLabValidationError("task_graph requires proposition_id")
    if not str(payload.get("route_id") or "").strip():
        raise UniLabValidationError("task_graph requires route_id")
    status = str(payload.get("graph_status") or "").strip()
    allowed = {"proposed", "active", "completed", "blocked", "superseded"}
    if status not in allowed:
        raise UniLabValidationError(f"invalid task_graph graph_status: {status}")
    nodes = payload.get("nodes", [])
    edges = payload.get("edges", [])
    stop_conditions = payload.get("stop_conditions", [])
    if not isinstance(nodes, list):
        raise UniLabValidationError("task_graph nodes must be a list")
    if not isinstance(edges, list):
        raise UniLabValidationError("task_graph edges must be a list")
    if not isinstance(stop_conditions, list):
        raise UniLabValidationError("task_graph stop_conditions must be a list")
    node_ids = []
    for node in nodes:
        if not isinstance(node, dict):
            raise UniLabValidationError("task_graph nodes must be objects")
        node_id = str(node.get("task_id") or node.get("node_id") or "").strip()
        if not node_id:
            raise UniLabValidationError("task_graph node requires task_id or node_id")
        node_ids.append(node_id)
    if len(node_ids) != len(set(node_ids)):
        raise UniLabValidationError("task_graph node ids must be unique")
    for edge in edges:
        if not isinstance(edge, dict):
            raise UniLabValidationError("task_graph edges must be objects")
        source = str(edge.get("from") or edge.get("source") or "").strip()
        target = str(edge.get("to") or edge.get("target") or "").strip()
        if not source or not target:
            raise UniLabValidationError("task_graph edge requires from/to or source/target")
        if source == target:
            raise UniLabValidationError("task_graph edge cannot be self-referential")
        if node_ids and (source not in node_ids or target not in node_ids):
            raise UniLabValidationError("task_graph edge endpoints must reference graph nodes")


def validate_route_status(payload: dict[str, Any]) -> None:
    if not str(payload.get("route_id") or "").strip():
        raise UniLabValidationError("route_status requires route_id")
    status = str(payload.get("status") or "").strip()
    allowed = {"proposed", "active", "succeeded", "failed", "blocked", "superseded"}
    if status not in allowed:
        raise UniLabValidationError(f"invalid route_status status: {status}")
    verdict_refs = payload.get("verdict_refs", [])
    if not isinstance(verdict_refs, list):
        raise UniLabValidationError("route_status verdict_refs must be a list")


def validate_task_status(payload: dict[str, Any]) -> None:
    if not str(payload.get("task_id") or "").strip():
        raise UniLabValidationError("task_status requires task_id")
    status = str(payload.get("status") or "").strip()
    allowed = {"pending", "running", "completed", "failed", "cancelled"}
    if status not in allowed:
        raise UniLabValidationError(f"invalid task_status status: {status}")
    output_refs = payload.get("output_refs", [])
    if not isinstance(output_refs, list):
        raise UniLabValidationError("task_status output_refs must be a list")


def validate_evidence(payload: dict[str, Any]) -> None:
    try:
        kind = EvidenceKind(str(payload.get("kind")))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid evidence kind: {payload.get('kind')}") from exc
    try:
        label = ProvenanceLabel(str(payload.get("provenance_label")))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid provenance label: {payload.get('provenance_label')}") from exc

    if payload.get("source_payload_included") is not False:
        raise UniLabValidationError("evidence must not include source payload")

    if kind == EvidenceKind.CONTEXT_PACK and label == ProvenanceLabel.LKB_SUPPORTED:
        raise UniLabValidationError("context_pack evidence cannot be LKB-supported")
    if kind in {EvidenceKind.LKB_STATEMENT, EvidenceKind.LKB_PROOF}:
        if not payload.get("dereferenced"):
            raise UniLabValidationError("LKB statement/proof evidence must be dereferenced")
        if label != ProvenanceLabel.LKB_SUPPORTED:
            raise UniLabValidationError("dereferenced LKB statement/proof evidence must be LKB-supported")
        if not payload.get("source_qualified_item_id"):
            raise UniLabValidationError("LKB evidence requires source_qualified_item_id")
    if kind == EvidenceKind.EXTERNAL_SOURCE and label == ProvenanceLabel.LKB_SUPPORTED:
        raise UniLabValidationError("external_source evidence cannot be LKB-supported")


def validate_verdict(payload: dict[str, Any]) -> None:
    try:
        ProvenanceLabel(str(payload.get("final_label")))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid verdict final_label: {payload.get('final_label')}") from exc
    if not str(payload.get("referee") or "").strip():
        raise UniLabValidationError("verdict requires referee")


def validate_lkb_feedback_request(payload: dict[str, Any]) -> None:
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

    walk(payload)
    forbidden = {
        "source_excerpt",
        "statement_excerpt",
        "proof_excerpt",
        "statement_text",
        "proof_text",
        "raw_source_text",
        "retrieval_text",
    }
    for path in serialized_keys:
        key = path.split(".")[-1].split("[")[0]
        if key in forbidden:
            raise UniLabValidationError(f"LKB feedback request is not metadata-only: {path}")
    if payload.get("metadata_only") is not True:
        raise UniLabValidationError("LKB feedback request must set metadata_only=true")
    severity = str(payload.get("severity") or "medium")
    allowed_severities = {"low", "medium", "high", "blocking"}
    if severity not in allowed_severities:
        raise UniLabValidationError(f"invalid LKB feedback severity: {severity}")
    blocking = payload.get("blocking")
    if blocking is not None and not isinstance(blocking, bool):
        raise UniLabValidationError("LKB feedback blocking must be a boolean when present")
    for field in ("blocks_task_ids", "blocks_route_ids"):
        value = payload.get(field, [])
        if not isinstance(value, list):
            raise UniLabValidationError(f"LKB feedback {field} must be a list")


def validate_literature_search(payload: dict[str, Any]) -> None:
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

    walk(payload)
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
            raise UniLabValidationError(f"literature search artifact is not metadata-only: {path}")
    if payload.get("metadata_only") is not True:
        raise UniLabValidationError("literature search must set metadata_only=true")
    if payload.get("source_payload_included") is not False:
        raise UniLabValidationError("literature search must not include source payload")
    try:
        label = ProvenanceLabel(str(payload.get("source_support_label")))
    except ValueError as exc:
        raise UniLabValidationError(f"invalid literature search source_support_label: {payload.get('source_support_label')}") from exc
    if label == ProvenanceLabel.LKB_SUPPORTED:
        raise UniLabValidationError("literature search cannot be LKB-supported")
    for field in (
        "query_plan",
        "query_variants",
        "candidate_papers",
        "citation_neighbors",
        "reading_leads",
        "proof_strategy_leads",
        "possible_variants",
        "possible_counterexample_leads",
    ):
        if not isinstance(payload.get(field, []), list):
            raise UniLabValidationError(f"literature search {field} must be a list")
    if not str(payload.get("search_id") or "").strip():
        raise UniLabValidationError("literature search requires search_id")
