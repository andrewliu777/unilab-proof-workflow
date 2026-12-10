"""Local AP-3 context dereferencing and selected expansion helpers.

This module resolves compact context packet items against local LKB metadata
and line-indexed source text when available. It avoids external APIs and keeps
all generated expansion artifacts small and local.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import re
from pathlib import Path
from typing import Any, Iterable

from .schema import make_id, write_json
from .validation import ValidationError, as_repo_relative, validate_no_forbidden_claims


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_PATH_PARTS = {
    "private" + "-vault",
    "source" + "-vault",
    "research-diary",
    "manuscript",
    "raw-pdfs",
    "scans",
}


@dataclass(frozen=True)
class ParsedPointer:
    raw: str
    source_key: str | None
    line_start: int
    line_end: int
    range_type: str | None = None


def parse_pointer(pointer: Any) -> ParsedPointer | None:
    if pointer is None:
        return None
    if isinstance(pointer, dict):
        source_key = str(pointer.get("source_key") or "").strip() or None
        line_start = pointer.get("line_start")
        line_end = pointer.get("line_end", line_start)
        if isinstance(line_start, int):
            if line_end is None:
                line_end = line_start
            if isinstance(line_end, int):
                return ParsedPointer(
                    raw=json.dumps(pointer, sort_keys=True),
                    source_key=source_key,
                    line_start=line_start,
                    line_end=line_end,
                    range_type=str(pointer.get("selected_range_type") or pointer.get("range_type") or "") or None,
                )
        return None
    text = str(pointer).strip()
    if not text:
        return None
    range_type = None
    match = re.match(r"^(.*?)(?:\s*\(([^)]+)\))?\s*$", text)
    if match:
        text = match.group(1).strip()
        range_type = match.group(2).strip() if match.group(2) else None
    match = re.match(
        r"^(?:(?P<source_key>[^:()\s]+):\s*)?(?:(?:lines?|line)\s+)?(?P<start>\d+)(?:\s*-\s*(?P<end>\d+))?$",
        text,
    )
    if not match:
        return None
    line_start = int(match.group("start"))
    line_end = int(match.group("end") or match.group("start"))
    source_key = match.group("source_key")
    return ParsedPointer(
        raw=str(pointer).strip(),
        source_key=source_key.strip() if source_key else None,
        line_start=line_start,
        line_end=line_end,
        range_type=range_type,
    )


def load_packet(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValidationError(f"context packet must be an object: {path}")
    return data


def select_packet_items(
    packet: dict[str, Any],
    item_ids: list[str] | None = None,
    *,
    all_core: bool = False,
    include_aux: bool = False,
    include_context: bool = False,
) -> list[dict[str, Any]]:
    items_by_id: dict[str, dict[str, Any]] = {}
    for tier in ("core_items", "aux_items", "context_items"):
        tier_items = packet.get(tier, [])
        if not isinstance(tier_items, list):
            continue
        for item in tier_items:
            if isinstance(item, dict) and item.get("item_id") and item["item_id"] not in items_by_id:
                items_by_id[str(item["item_id"])] = item

    selected_ids: list[str] = []
    if item_ids:
        selected_ids.extend(item_ids)
    if all_core:
        selected_ids.extend(
            str(item.get("item_id"))
            for item in packet.get("core_items", [])
            if isinstance(item, dict) and item.get("item_id")
        )
    if include_aux:
        selected_ids.extend(
            str(item.get("item_id"))
            for item in packet.get("aux_items", [])
            if isinstance(item, dict) and item.get("item_id")
        )
    if include_context:
        selected_ids.extend(
            str(item.get("item_id"))
            for item in packet.get("context_items", [])
            if isinstance(item, dict) and item.get("item_id")
        )

    ordered_unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item_id in selected_ids:
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        item = items_by_id.get(item_id)
        if item is not None:
            ordered_unique.append(item)
    return ordered_unique


def validate_expansion_output_path(path_text: str) -> Path:
    rel = as_repo_relative(path_text)
    rel_path = Path(rel)
    if not rel_path.parts or rel_path.parts[0] != "runs":
        raise ValidationError("expansion output path must live under runs/")
    return ROOT / rel_path


def validate_input_root(path_text: str, *, label: str) -> Path:
    lowered = path_text.lower()
    for forbidden in FORBIDDEN_PATH_PARTS:
        if forbidden in lowered:
            raise ValidationError(f"forbidden {label} path component: {forbidden}")

    root = Path(path_text).expanduser().resolve()
    if not root.is_dir():
        raise ValidationError(f"{label} must be an existing directory: {path_text}")
    return root


def _is_within(path: Path, prefix: Path) -> bool:
    try:
        path.relative_to(prefix)
        return True
    except ValueError:
        return False


@lru_cache(maxsize=32)
def _cached_cards_jsonl_files(lkb_root: str) -> tuple[str, ...]:
    root = Path(lkb_root)
    cards_root = root / "references/cards"
    if not cards_root.exists():
        return ()
    return tuple(str(path) for path in sorted(cards_root.rglob("cards.jsonl")) if _is_within(path.resolve(), root.resolve()))


@lru_cache(maxsize=128)
def _load_jsonl_card_records(path_text: str) -> tuple[dict[str, Any], ...]:
    path = Path(path_text)
    records: list[dict[str, Any]] = []
    if not path.exists():
        return ()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            records.append(data)
    return tuple(records)


def find_card_metadata(lkb_root: Path, item_id: str, source_key: str | None = None) -> tuple[dict[str, Any] | None, Path | None]:
    source_key = (source_key or "").strip() or None
    lookup_ids = _card_lookup_ids(item_id, source_key)
    files = list(_candidate_card_files(lkb_root, source_key))
    for path in files:
        for record in _load_jsonl_card_records(str(path)):
            record_ids = {
                str(record.get("card_id") or ""),
                str(record.get("item_id") or ""),
                str(record.get("id") or ""),
            }
            record_ids.discard("")
            if not record_ids.intersection(lookup_ids):
                continue
            record_source_key = str(record.get("source_key") or "").strip() or None
            if source_key and record_source_key and record_source_key != source_key:
                continue
            return record, path
    return None, None


def _card_lookup_ids(item_id: str, source_key: str | None = None) -> set[str]:
    item_id = str(item_id or "").strip()
    lookup_ids = {item_id} if item_id else set()
    if source_key and item_id.startswith(f"{source_key}:"):
        local_id = item_id.split(":", 1)[1].strip()
        if local_id:
            lookup_ids.add(local_id)
    return lookup_ids


def _candidate_card_files(lkb_root: Path, source_key: str | None = None) -> list[Path]:
    files = [Path(path) for path in _cached_cards_jsonl_files(str(lkb_root))]
    if not source_key:
        return files
    narrowed = [path for path in files if source_key in path.as_posix()]
    return narrowed or files


def find_card_source_dir(card_metadata: dict[str, Any], lkb_root: Path) -> Path | None:
    extraction = card_metadata.get("extraction", {})
    if isinstance(extraction, dict):
        source_index = extraction.get("source_index")
        if isinstance(source_index, str) and source_index:
            source_index_path = (lkb_root / source_index).resolve() if not Path(source_index).is_absolute() else Path(source_index).resolve()
            if source_index_path.is_file() and _is_within(source_index_path, lkb_root.resolve()):
                candidate = source_index_path.parent.parent
                if candidate.is_dir() and _is_within(candidate, lkb_root.resolve()):
                    return candidate
    return None


def find_source_text_path(
    lkb_root: Path,
    *,
    source_key: str | None = None,
    card_metadata: dict[str, Any] | None = None,
) -> Path | None:
    root = lkb_root.resolve()
    if card_metadata:
        source_dir = find_card_source_dir(card_metadata, root)
        if source_dir is not None:
            for candidate in _source_text_candidates(source_dir):
                if candidate.is_file() and _is_within(candidate.resolve(), root):
                    return candidate

    if not source_key:
        return None
    # A source is identified by its entire directory name. A shared field name
    # or partial source key must never resolve to a different source's lines.
    tex_root = root / "references/tex-source"
    matches = [
        candidate for candidate in tex_root.glob("*/*/cleaned/body.*")
        if candidate.parent.parent.name == source_key
        and candidate.suffix in {".tex", ".md", ".txt"}
        and candidate.is_file() and _is_within(candidate.resolve(), root)
    ]
    return matches[0] if len(matches) == 1 else None


def _source_text_candidates(source_dir: Path) -> list[Path]:
    candidates = [
        source_dir / "cleaned/body.tex",
        source_dir / "cleaned/body.md",
        source_dir / "cleaned/body.txt",
    ]
    return candidates


def resolve_pointer_excerpt(
    source_path: Path,
    pointer: ParsedPointer,
    *,
    max_chars: int,
) -> tuple[str | None, bool, list[str]]:
    if not source_path.exists():
        return None, False, ["source_not_found"]
    if pointer.line_start < 1 or pointer.line_end < pointer.line_start:
        return None, False, ["pointer_unresolved"]

    lines = source_path.read_text(encoding="utf-8").splitlines()
    if pointer.line_end > len(lines):
        return None, False, ["pointer_unresolved"]

    end_line = pointer.line_end
    excerpt_lines = [f"{line_no}: {line}" for line_no, line in enumerate(lines[pointer.line_start - 1 : end_line], start=pointer.line_start)]
    excerpt = "\n".join(excerpt_lines)
    truncated = False
    if len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars]
        truncated = True
    notes: list[str] = []
    return excerpt, truncated, notes


def build_expanded_item(
    *,
    packet_item: dict[str, Any],
    lkb_root: Path,
    source_key_hint: str | None,
    expansion_type: str,
    max_chars_per_item: int,
    include_proof: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int, list[str]]:
    item_id = str(packet_item.get("item_id") or "")
    if not item_id:
        return None, {"item_id": "", "reason": "item_not_in_packet", "notes": ["missing item_id in packet"]}, 0, []

    statement_pointer = parse_pointer(packet_item.get("statement_pointer"))
    proof_pointer = parse_pointer(packet_item.get("proof_pointer"))
    card_metadata, card_metadata_path = find_card_metadata(lkb_root, item_id, source_key_hint or statement_pointer and statement_pointer.source_key)
    resolved_source_key = (
        (statement_pointer.source_key if statement_pointer and statement_pointer.source_key else None)
        or (proof_pointer.source_key if proof_pointer and proof_pointer.source_key else None)
        or source_key_hint
        or str(card_metadata.get("source_key") if card_metadata else "") or None
    )
    if resolved_source_key:
        resolved_source_key = str(resolved_source_key).strip() or None

    if statement_pointer and proof_pointer and statement_pointer.source_key != proof_pointer.source_key:
        return None, {"item_id": item_id, "reason": "source_key_mismatch"}, 0, []
    source_path = find_source_text_path(lkb_root, source_key=resolved_source_key, card_metadata=card_metadata)
    if expansion_type in {"metadata_only", "statement_digest_future"}:
        line_count = 0
        if source_path is not None:
            with source_path.open(encoding="utf-8") as source:
                line_count = sum(1 for _ in source)
        statement_resolved = bool(statement_pointer and 1 <= statement_pointer.line_start <= statement_pointer.line_end <= line_count)
        proof_resolved = bool(include_proof and proof_pointer and 1 <= proof_pointer.line_start <= proof_pointer.line_end <= line_count)
        if not (statement_resolved or proof_resolved):
            return None, {"item_id": item_id, "reason": "source_or_range_unresolved"}, 0, []
        expanded = {
            "item_id": item_id,
            "title": packet_item.get("title", ""),
            "item_type": packet_item.get("item_type", "unknown"),
            "dependency_role": packet_item.get("dependency_role", "unknown"),
            "statement_pointer": packet_item.get("statement_pointer"),
            "proof_pointer": packet_item.get("proof_pointer"),
            "statement_resolved": statement_resolved,
            "proof_resolved": proof_resolved,
            "resolved": True,
            "resolution_source": _resolution_source_text(source_path, resolved_source_key, card_metadata_path),
            "statement_excerpt": None,
            "proof_excerpt": None,
            "excerpt_truncated": False,
            "notes": _combine_notes(["checked local source ranges"], [source_path, card_metadata_path], []),
        }
        return expanded, None, 0, _open_questions_for_item(packet_item)

    if source_path is None:
        unresolved_reason = "source_not_found" if resolved_source_key else "pointer_unresolved"
        return None, {
            "item_id": item_id,
            "reason": unresolved_reason,
            "notes": [
                "could not locate a readable cleaned source file for this item",
                f"source_key={resolved_source_key or 'unknown'}",
            ],
        }, 0, _open_questions_for_item(packet_item)

    used_chars = 0
    notes: list[str] = []
    expanded_statement = None
    expanded_proof = None
    truncated = False
    remaining = max_chars_per_item
    if statement_pointer:
        statement_excerpt, statement_truncated, statement_notes = resolve_pointer_excerpt(
            source_path,
            statement_pointer,
            max_chars=remaining,
        )
        notes.extend(statement_notes)
        if statement_excerpt is not None:
            expanded_statement = statement_excerpt
            used_chars += len(statement_excerpt)
            remaining = max(0, max_chars_per_item - used_chars)
            truncated = truncated or statement_truncated
    else:
        notes.append("statement_pointer_unresolved")

    if include_proof and proof_pointer and remaining > 0:
        proof_excerpt, proof_truncated, proof_notes = resolve_pointer_excerpt(
            source_path,
            proof_pointer,
            max_chars=remaining,
        )
        notes.extend(proof_notes)
        if proof_excerpt is not None:
            expanded_proof = proof_excerpt
            used_chars += len(proof_excerpt)
            truncated = truncated or proof_truncated
    elif include_proof and not proof_pointer:
        notes.append("proof_pointer_unresolved")

    expanded = {
        "item_id": item_id,
        "title": packet_item.get("title", ""),
        "item_type": packet_item.get("item_type", "unknown"),
        "dependency_role": packet_item.get("dependency_role", "unknown"),
        "statement_pointer": packet_item.get("statement_pointer"),
        "proof_pointer": packet_item.get("proof_pointer"),
        "resolved": bool(expanded_statement or expanded_proof),
        "resolution_source": _resolution_source_text(source_path, resolved_source_key, card_metadata_path),
        "statement_resolved": bool(expanded_statement),
        "proof_resolved": bool(expanded_proof),
        "statement_excerpt": expanded_statement,
        "proof_excerpt": expanded_proof,
        "excerpt_truncated": truncated,
        "notes": _combine_notes(notes, [source_path, card_metadata_path], []),
    }
    if not expanded["resolved"]:
        return None, {
            "item_id": item_id,
            "reason": "pointer_unresolved",
            "notes": notes or ["no readable excerpt could be resolved"],
        }, used_chars, _open_questions_for_item(packet_item)
    return expanded, None, used_chars, _open_questions_for_item(packet_item)


def _combine_notes(base_notes: list[str], paths: list[Path | None], extras: list[str]) -> list[str]:
    notes = list(base_notes)
    for path in paths:
        if path is not None:
            notes.append(f"resolved_from={display_path(path)}")
    notes.extend(extras)
    return unique_strings(notes)


def _resolution_source_text(
    source_path: Path | None,
    source_key: str | None,
    card_metadata_path: Path | None,
) -> str:
    if source_path is not None:
        return display_path(source_path)
    if card_metadata_path is not None:
        return display_path(card_metadata_path)
    return source_key or "unknown"


def display_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(ROOT).as_posix()
    except ValueError:
        pass
    return resolved.name


def _open_questions_for_item(packet_item: dict[str, Any]) -> list[str]:
    questions: list[str] = []
    pointer = packet_item.get("statement_pointer") or packet_item.get("proof_pointer")
    if not pointer:
        questions.append(f"{packet_item.get('item_id', 'unknown')} lacks a usable source pointer.")
    return unique_strings(questions)


def unique_strings(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            result.append(value)
            seen.add(value)
    return result


def build_expansion_artifact(
    *,
    packet: dict[str, Any],
    selected_items: list[dict[str, Any]],
    expansion_type: str,
    lkb_root: Path,
    source_key_hint: str | None,
    max_chars_per_item: int,
    max_total_chars: int,
    include_proof: bool,
) -> dict[str, Any]:
    expanded_items: list[dict[str, Any]] = []
    unresolved_items: list[dict[str, Any]] = []
    open_questions: list[str] = []
    used_chars = 0
    truncated = False

    for packet_item in selected_items:
        if used_chars >= max_total_chars and expansion_type != "metadata_only":
            unresolved_items.append(
                {
                    "item_id": packet_item.get("item_id", ""),
                    "reason": "budget_exceeded",
                    "notes": ["maximum total character budget reached before expansion"],
                }
            )
            continue

        item_budget = min(max_chars_per_item, max_total_chars - used_chars) if expansion_type != "metadata_only" else 0
        expanded, unresolved, item_used_chars, item_questions = build_expanded_item(
            packet_item=packet_item,
            lkb_root=lkb_root,
            source_key_hint=source_key_hint,
            expansion_type=expansion_type,
            max_chars_per_item=item_budget or max_chars_per_item,
            include_proof=include_proof,
        )
        used_chars += item_used_chars
        if expanded is not None:
            if expanded.get("excerpt_truncated"):
                truncated = True
            expanded_items.append(expanded)
        elif unresolved is not None:
            unresolved_items.append(unresolved)
        open_questions.extend(item_questions)

    artifact = {
        "expansion_id": make_id("expansion-"),
        "packet_id": packet.get("packet_id", ""),
        "run_id": packet.get("run_id", ""),
        "subgoal_id": packet.get("subgoal_id"),
        "expansion_type": expansion_type,
        "source_policy": {
            "local_only": True,
            "external_api_calls": False,
            "private_vault_access": False,
            "raw_source_text_in_tracked_files": False,
        },
        "budget": {
            "max_chars_per_item": max_chars_per_item,
            "max_total_chars": max_total_chars,
            "used_chars": used_chars,
            "truncated": truncated,
        },
        "expanded_items": expanded_items,
        "unresolved_items": unresolved_items,
        "open_questions": unique_strings(open_questions),
    }
    validate_no_forbidden_claims(artifact)
    return artifact


def save_expansion_artifact(path: Path, artifact: dict[str, Any]) -> None:
    write_json(path, artifact)
