"""Check or query a local UniLab knowledge base. Uses only repository modules."""

import argparse
from collections import Counter
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ap3.dereference import build_expansion_artifact, find_card_metadata, find_source_text_path, parse_pointer
from ap3.retrieval import candidate_from_json_item, parse_context_pack_path
from ap3.validation import ValidationError
from unilab.lkb import build_context_packet_from_lkb_pack, evidence_refs_from_expansion


SECTIONS = (
    "primary_cards", "primary_items", "supporting_cards", "supporting_items",
    "background_definitions", "background_items", "context_items",
    "weak_or_excluded_candidates", "weak_candidates", "excluded_candidates",
)


def pack_file(kb_root, pack_path):
    return kb_root / (pack_path or "context-pack.json")


def check_json_records(path):
    """Report malformed JSON records the permissive retrieval parser can skip."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("The context pack must contain one JSON object.")
    errors = []
    for section in SECTIONS:
        rows = data.get(section, [])
        if not isinstance(rows, list):
            errors.append(f"{section} must be a list.")
            continue
        for index, row in enumerate(rows):
            location = f"{section}[{index}]"
            if not isinstance(row, dict):
                errors.append(f"{location} must be an object.")
                continue
            candidate = candidate_from_json_item(section.replace("_", " ").title(), row)
            if candidate is None:
                errors.append(f"{location} is missing an item identifier.")
                continue
            if any(row.get(key) for key in ("statement_pointer", "statement_range", "strict_range", "probable_range")) and not candidate.statement_pointer:
                errors.append(f"{location} has a statement range the adapter cannot parse.")
            proof = row.get("proof", row)
            if isinstance(proof, dict) and any(proof.get(key) for key in ("proof_pointer", "proof_range")) and not candidate.proof_pointer:
                errors.append(f"{location} has a proof range the adapter cannot parse.")
    return errors


def check_pointers(kb_root, item, line_counts):
    """Check declared ranges against the same source-file resolver used for expansion."""
    errors = []
    statement = parse_pointer(item.get("statement_pointer"))
    proof = parse_pointer(item.get("proof_pointer"))
    if statement and proof and statement.source_key and proof.source_key and statement.source_key != proof.source_key:
        return [f"{item['item_id']} has a statement and proof in different sources; use separate cards."]
    item_source = next((p.source_key for p in (statement, proof) if p and p.source_key), None)
    for field in ("statement_pointer", "proof_pointer"):
        raw = item.get(field)
        if not raw:
            continue
        pointer = parse_pointer(raw)
        label = f"{item['item_id']} {field}"
        if not pointer or pointer.line_start < 1 or pointer.line_end < pointer.line_start:
            errors.append(f"{label} has an invalid line range.")
            continue
        card, _ = find_card_metadata(kb_root, item["item_id"], item_source)
        key = item_source or (card or {}).get("source_key")
        source = find_source_text_path(kb_root, source_key=key, card_metadata=card)
        if not source or not source.resolve().is_relative_to(kb_root.resolve()):
            errors.append(f"{label} has no readable source within the selected KB.")
            continue
        if source not in line_counts:
            with source.open(encoding="utf-8") as handle:
                line_counts[source] = sum(1 for _ in handle)
        if pointer.line_end > line_counts[source]:
            errors.append(f"{label} ends on line {pointer.line_end}, beyond line {line_counts[source]}.")
    return errors


def check(kb_root, pack_path=None):
    path = pack_file(kb_root, pack_path)
    errors = check_json_records(path) if path.suffix.lower() in {".json", ".jsonl"} else []
    _, candidates, _ = parse_context_pack_path(path)
    counts = Counter(item.item_id for item in candidates)
    errors.extend(f"Duplicate item ID: {key}" for key, count in counts.items() if count > 1)
    if not candidates:
        errors.append("No recognizable cards. Put records in the primary_cards array.")
    line_counts = {}
    metadata_only = []
    for candidate in candidates:
        if not candidate.has_pointer:
            metadata_only.append(candidate.item_id)
        errors.extend(check_pointers(kb_root, candidate.to_packet_item(), line_counts))
    return {"ok": not errors, "cards": len(candidates), "metadata_only": metadata_only, "errors": errors}


def retrieve(kb_root: Path, query: str, limit: int = 3, *, claim_id: str = "local-claim",
             run_id: str = "local-query", pack_path: Path | None = None) -> tuple[dict, dict]:
    """Rank the pack, then read the selected local passages using real AP/UniLab adapters."""
    if not query.strip() or limit < 1:
        raise ValueError("Provide a nonempty query and a positive limit.")
    intent = {"intent_id": f"intent-{claim_id}", "query": query}
    packet = build_context_packet_from_lkb_pack(
        proof_run_like={"run_id": run_id, "subgoals": [{"subgoal_id": claim_id, "retrieval_intent": intent}]},
        subgoal_id=claim_id, context_pack_path=pack_file(kb_root, pack_path),
        max_core=limit, max_aux=0, max_context=0,
    )
    # A range that extends past EOF can yield a partial passage in the low-level
    # API. Exclude it from evidence and keep the reason in the returned artifact.
    selected, unavailable, line_counts = [], [], {}
    for item in packet["core_items"]:
        issues = check_pointers(kb_root, item, line_counts)
        if issues:
            unavailable.append({"item_id": item["item_id"], "reason": "invalid_source_range", "notes": issues})
        else:
            selected.append(item)
    expansion = build_expansion_artifact(
        packet=packet, selected_items=selected, expansion_type="statement_excerpt",
        lkb_root=kb_root, source_key_hint=None, include_proof=True,
        max_chars_per_item=4000, max_total_chars=limit * 4000,
    )
    expansion["unresolved_items"].extend(unavailable)
    # Only emit evidence references for the pointers actually read from disk.
    for item in expansion["expanded_items"]:
        for kind in ("statement", "proof"):
            if not item.get(f"{kind}_excerpt"):
                item[f"{kind}_pointer"] = None
    return packet, expansion


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("check", "query"):
        cmd = actions.add_parser(action)
        cmd.add_argument("--kb", type=Path, required=True, help="Local KB directory")
        cmd.add_argument("--pack", type=Path, help="Pack path, relative to the KB or absolute")
        if action == "query":
            cmd.add_argument("query", help="Describe the information needed for a proof step")
            cmd.add_argument("--limit", type=int, default=3)
            cmd.add_argument("--claim", default="local-claim")
            cmd.add_argument("--show-excerpts", action="store_true", help="Print source lines locally")
    args = parser.parse_args()
    try:
        root = args.kb.resolve()
        if args.action == "check":
            report = check(root, args.pack)
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1
        packet, expansion = retrieve(root, args.query, args.limit, claim_id=args.claim, run_id="local-query", pack_path=args.pack)
        refs = evidence_refs_from_expansion(claim_id=args.claim, expansion=expansion)
        visible = []
        for row in expansion["expanded_items"]:
            keys = ["item_id", "resolved", "statement_pointer", "proof_pointer", "excerpt_truncated"]
            if args.show_excerpts:
                keys.extend(["statement_excerpt", "proof_excerpt"])
            visible.append({key: row.get(key) for key in keys})
        print(json.dumps({
            "packet_id": packet["packet_id"], "query": packet["query"], "claim": args.claim,
            "ranked_items": [item["item_id"] for item in packet["core_items"]],
            "resolved_items": visible, "unresolved_items": expansion["unresolved_items"],
            "evidence": [ref.artifact().to_dict()["payload"] for ref in refs],
        }, ensure_ascii=False, indent=2))
        return 0 if visible and not expansion["unresolved_items"] else 1
    except (OSError, ValueError, ValidationError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
