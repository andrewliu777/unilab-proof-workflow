"""UniLab adapter around reusable legacy AP/LKB interface code."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ap3.dereference import build_expanded_item, build_expansion_artifact, validate_input_root
from ap3.retrieval import (
    CandidateItem,
    compact_context_packet,
    diversify_ranked_candidates,
    parse_context_pack_path,
    score_candidates,
)

from .schema import EvidenceKind, EvidenceRef, ProvenanceLabel, make_id


def context_pack_evidence_ref(
    *,
    claim_id: str,
    context_pack_id: str,
    supports: str = "background",
) -> EvidenceRef:
    """Represent a context pack as retrieval context, not proof evidence."""

    return EvidenceRef(
        kind=EvidenceKind.CONTEXT_PACK,
        claim_id=claim_id,
        context_pack_id=context_pack_id,
        dereferenced=False,
        supports=supports,
        provenance_label=ProvenanceLabel.CONJECTURAL,
        local_private=True,
        source_payload_included=False,
    )


def dereferenced_lkb_evidence_ref(
    *,
    claim_id: str,
    item_id: str,
    kind: EvidenceKind,
    supports: str = "direct",
) -> EvidenceRef:
    if kind not in {EvidenceKind.LKB_STATEMENT, EvidenceKind.LKB_PROOF}:
        raise ValueError("dereferenced LKB evidence must be lkb_statement or lkb_proof")
    return EvidenceRef(
        kind=kind,
        claim_id=claim_id,
        source_qualified_item_id=item_id,
        dereferenced=True,
        supports=supports,
        provenance_label=ProvenanceLabel.LKB_SUPPORTED,
        local_private=True,
        source_payload_included=False,
    )


def build_context_packet_from_lkb_pack(
    *,
    proof_run_like: dict[str, Any],
    subgoal_id: str,
    context_pack_path: Path,
    max_core: int = 5,
    max_aux: int = 3,
    max_context: int = 0,
) -> dict[str, Any]:
    """Reuse AP-3 retrieval parsing behind a UniLab LKB worker adapter."""

    _sections, candidates, _omitted = parse_context_pack_path(context_pack_path)
    return compact_context_packet(
        proof_run_like,
        subgoal_id,
        candidates,
        max_core=max_core,
        max_aux=max_aux,
        max_context=max_context,
    )


def build_local_dereference_artifact(
    *,
    packet: dict[str, Any],
    selected_items: list[dict[str, Any]],
    lkb_root: str,
    source_key_hint: str | None = None,
    expansion_type: str = "metadata_only",
    include_proof: bool = False,
) -> dict[str, Any]:
    """Build a local/private dereference artifact through the legacy adapter."""

    root = validate_input_root(lkb_root, label="LKB root")
    return build_expansion_artifact(
        packet=packet,
        selected_items=selected_items,
        expansion_type=expansion_type,
        lkb_root=root,
        source_key_hint=source_key_hint,
        max_chars_per_item=4000,
        max_total_chars=4000 * len(selected_items),
        include_proof=include_proof,
    )


def evidence_refs_from_expansion(
    *,
    claim_id: str,
    expansion: dict[str, Any],
) -> list[EvidenceRef]:
    """Convert dereference metadata into UniLab EvidenceRef records.

    The refs deliberately omit source payload; the expansion artifact remains
    local/private and can be inspected separately when permitted.
    """

    refs: list[EvidenceRef] = []
    for item in expansion.get("expanded_items", []):
        if not isinstance(item, dict) or not item.get("item_id"):
            continue
        if item.get("statement_pointer") and item.get("statement_resolved") is True:
            refs.append(
                dereferenced_lkb_evidence_ref(
                    claim_id=claim_id,
                    item_id=str(item["item_id"]),
                    kind=EvidenceKind.LKB_STATEMENT,
                )
            )
        if item.get("proof_pointer") and item.get("proof_resolved") is True:
            refs.append(
                dereferenced_lkb_evidence_ref(
                    claim_id=claim_id,
                    item_id=str(item["item_id"]),
                    kind=EvidenceKind.LKB_PROOF,
                    supports="indirect",
                )
            )
    if not refs and expansion.get("packet_id"):
        refs.append(
            context_pack_evidence_ref(
                claim_id=claim_id,
                context_pack_id=str(expansion.get("packet_id") or make_id("context-pack-")),
            )
        )
    return refs


def evidence_refs_from_context_pack_metadata(
    *,
    claim_id: str,
    query: str,
    context_pack_path: Path,
    evidence_id_prefix: str,
    limit: int = 3,
    desired_dependency_roles: list[str] | None = None,
    required_item_types: list[str] | None = None,
    supports: str = "metadata evidence candidate",
) -> list[EvidenceRef]:
    """Select metadata-only LKB evidence candidates for a claim.

    This is deliberately a generic metadata scorer.  It uses AP-3's context
    pack parser and ranking fields such as title, keywords, retrieval text,
    statement summary, item type, dependency role, and source metadata.
    Selected pointers must resolve in the local source before they become
    proof evidence. The returned refs never include source text.
    """

    if not query.strip():
        return []
    _sections, candidates, _omitted = parse_context_pack_path(context_pack_path)
    return evidence_refs_from_context_pack_candidates(
        claim_id=claim_id,
        query=query,
        candidates=candidates,
        lkb_root=context_pack_path.parent,
        evidence_id_prefix=evidence_id_prefix,
        limit=limit,
        desired_dependency_roles=desired_dependency_roles,
        required_item_types=required_item_types,
        supports=supports,
    )


def evidence_refs_from_context_pack_candidates(
    *,
    claim_id: str,
    query: str,
    candidates: list[CandidateItem],
    lkb_root: Path | None = None,
    evidence_id_prefix: str,
    limit: int = 3,
    desired_dependency_roles: list[str] | None = None,
    required_item_types: list[str] | None = None,
    supports: str = "metadata evidence candidate",
) -> list[EvidenceRef]:
    if not query.strip() or not candidates:
        return []
    intent = {
        "query": query,
        "desired_dependency_roles": desired_dependency_roles or ["lemma", "theorem", "definition", "proof"],
        "required_item_types": required_item_types or ["lemma", "theorem", "proposition", "definition"],
    }
    ranked = [
        candidate
        for candidate in score_candidates(list(candidates), intent)
        if candidate.score > 0
    ]
    selected = diversify_ranked_candidates(ranked, limit)[:limit]
    refs: list[EvidenceRef] = []
    for index, item in enumerate(selected, start=1):
        if not item.item_id:
            continue
        note = _support_note(
            supports=supports, score=item.score, confidence=item.confidence, item_type=item.item_type,
        )
        resolved: list[EvidenceRef] = []
        if lkb_root is not None and item.has_pointer:
            row, _, _, _ = build_expanded_item(
                packet_item=item.to_packet_item(),
                lkb_root=lkb_root,
                source_key_hint=item.metadata.get("source_key") or None,
                expansion_type="metadata_only",
                max_chars_per_item=0,
                include_proof=True,
            )
            if row:
                resolved = evidence_refs_from_expansion(claim_id=claim_id, expansion={"expanded_items": [row]})
        if not resolved:
            refs.append(
                EvidenceRef(
                    kind=EvidenceKind.CONTEXT_PACK,
                    claim_id=claim_id,
                    source_qualified_item_id=item.item_id,
                    supports=note,
                    provenance_label=ProvenanceLabel.CONJECTURAL,
                    evidence_id=f"{evidence_id_prefix}-{index}-candidate",
                )
            )
            continue
        for ref in resolved:
            kind = "statement" if ref.kind == EvidenceKind.LKB_STATEMENT else "proof"
            ref.evidence_id = f"{evidence_id_prefix}-{index}-{kind}"
            ref.supports = note
            refs.append(ref)
    return refs


def _support_note(*, supports: str, score: float, confidence: str, item_type: str) -> str:
    clean_type = str(item_type or "unknown").strip() or "unknown"
    clean_confidence = str(confidence or "unknown").strip() or "unknown"
    return f"{supports}; metadata_score={score:.2f}; confidence={clean_confidence}; item_type={clean_type}"
