"""Generic AP-3 retrieval and compact-context packet helpers.

This module adapts metadata-only context-pack style artifacts into AP-3
compact context packets. It intentionally ignores free prose under item
sections and copies only compact metadata fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Iterable

from .schema import make_id
from .validation import ValidationError, validate_no_forbidden_claims


ACTIVE_SECTIONS = {
    "primary cards",
    "primary items",
    "supporting cards",
    "supporting items",
    "background definitions",
    "background items",
    "context items",
}

WEAK_SECTIONS = {
    "weak or excluded candidates",
    "weak candidates",
    "excluded candidates",
    "ignored cards",
    "ignored items",
}

METADATA_KEYS = {
    "item_id",
    "card_id",
    "id",
    "title",
    "display_title",
    "item_type",
    "card_type",
    "dependency_role",
    "heading_text",
    "section_heading",
    "source_key",
    "source_pointer",
    "statement_pointer",
    "statement_range",
    "proof_pointer",
    "proof",
    "why_relevant",
    "why_included",
    "why_included_excluded",
    "match_reason",
    "matched_core_terms",
    "matched_alias_terms",
    "matched_strong_core_terms",
    "promoted_reasons",
    "demoted_reasons",
    "title_warnings",
    "retrieval_quality_flags",
    "confidence",
    "score",
    "rerank_score",
    "initial_search_score",
    "verification",
    "retrieval_text",
    "source_title",
    "source_authors",
    "citekey",
    "keywords",
    "statement_summary",
    "proof_available",
    "theorem_label",
}

PLACEHOLDER_POINTER_PATTERNS = (
    "metadata-only " + "pointer",
    "pointer to relevant",
    "relevant source block",
    "source definition block",
    "statement range not parsed",
)


@dataclass
class CandidateItem:
    section: str
    item_id: str
    title: str
    item_type: str = ""
    dependency_role: str = ""
    why_relevant: str = ""
    statement_pointer: str | None = None
    proof_pointer: str | None = None
    confidence: str = "low"
    metadata: dict[str, str] = field(default_factory=dict)
    score: float = 0.0

    @property
    def is_weak(self) -> bool:
        return self.section.strip().lower() in WEAK_SECTIONS

    @property
    def has_pointer(self) -> bool:
        return bool(self.statement_pointer or self.proof_pointer)

    def text_blob(self) -> str:
        return " ".join(
            [
                self.title,
                self.item_type,
                self.dependency_role,
                self.why_relevant,
                self.metadata.get("heading_text", ""),
                self.metadata.get("section_heading", ""),
                self.metadata.get("matched_core_terms", ""),
                self.metadata.get("matched_alias_terms", ""),
                self.metadata.get("matched_strong_core_terms", ""),
                self.metadata.get("promoted_reasons", ""),
                self.metadata.get("retrieval_text", ""),
                self.metadata.get("source_title", ""),
                self.metadata.get("citekey", ""),
                self.metadata.get("keywords", ""),
                self.metadata.get("statement_summary", ""),
            ]
        ).lower()

    def to_packet_item(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "title": self.title,
            "item_type": self.item_type or "unknown",
            "dependency_role": self.dependency_role or "unknown",
            "why_relevant": self.why_relevant,
            "statement_pointer": self.statement_pointer,
            "proof_pointer": self.proof_pointer,
            "confidence": self.confidence,
        }


def split_sections(text: str) -> dict[str, str]:
    matches = list(re.finditer(r"^## (.+?)\s*$", text, flags=re.MULTILINE))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        title = match.group(1).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[title] = text[start:end].strip()
    return sections


def parse_bullet_value(line: str) -> tuple[str, str] | None:
    match = re.match(r"^- ([^:]+):\s*(.*)$", line)
    if not match:
        return None
    key = normalize_key(match.group(1))
    value = clean_value(match.group(2).strip())
    return key, value


def normalize_key(key: str) -> str:
    return key.strip().lower().replace(" / ", "_").replace("-", "_").replace(" ", "_")


def clean_value(value: str) -> str:
    if value.startswith("`") and value.endswith("`") and len(value) >= 2:
        return value[1:-1]
    return value


def parse_metadata_items(section_name: str, body: str) -> list[CandidateItem]:
    items: list[CandidateItem] = []
    matches = list(re.finditer(r"^### (.+?)\s*$", body, flags=re.MULTILINE))
    for index, match in enumerate(matches):
        heading = match.group(1).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        metadata: dict[str, str] = {}
        for raw_line in body[start:end].splitlines():
            parsed = parse_bullet_value(raw_line.strip())
            if parsed and parsed[0] in METADATA_KEYS:
                metadata[parsed[0]] = parsed[1]
        item = candidate_from_metadata(section_name, heading, metadata)
        if item is not None:
            items.append(item)
    return items


def candidate_from_metadata(section_name: str, heading: str, metadata: dict[str, str]) -> CandidateItem | None:
    item_id = first_present(metadata, ["item_id", "card_id", "id"])
    if not item_id:
        return None
    title = first_present(metadata, ["title", "display_title", "heading_text"]) or heading
    item_type = first_present(metadata, ["item_type", "card_type"]) or "unknown"
    dependency_role = metadata.get("dependency_role") or infer_dependency_role(metadata, title)
    why = first_present(
        metadata,
        [
            "why_relevant",
            "why_included",
            "why_included_excluded",
            "match_reason",
            "promoted_reasons",
            "matched_strong_core_terms",
            "matched_core_terms",
        ],
    )
    statement_pointer = safe_pointer(first_present(metadata, ["statement_pointer", "statement_range", "source_pointer"]))
    proof_pointer = safe_pointer(first_present(metadata, ["proof_pointer", "proof"]))
    confidence = normalize_confidence(metadata.get("confidence", "low"))
    return CandidateItem(
        section=section_name,
        item_id=item_id,
        title=title,
        item_type=item_type,
        dependency_role=dependency_role,
        why_relevant=why or "",
        statement_pointer=statement_pointer,
        proof_pointer=proof_pointer,
        confidence=confidence,
        metadata=metadata,
    )


def first_present(metadata: dict[str, str], keys: list[str]) -> str:
    for key in keys:
        value = metadata.get(key)
        if value:
            return value
    return ""


def safe_pointer(value: str) -> str | None:
    if not value:
        return None
    lowered = value.lower()
    if any(pattern in lowered for pattern in PLACEHOLDER_POINTER_PATTERNS):
        return None
    return value


def normalize_confidence(value: str) -> str:
    lowered = value.lower()
    if "high" in lowered:
        return "high"
    if "medium" in lowered:
        return "medium"
    return "low"


def infer_dependency_role(metadata: dict[str, str], title: str) -> str:
    blob = " ".join([title, metadata.get("item_type", ""), metadata.get("card_type", "")]).lower()
    role_terms = {
        "definition": "definitions",
        "axiom": "background_axioms",
        "lemma": "supporting_lemma",
        "theorem": "supporting_theorem",
        "proposition": "supporting_proposition",
    }
    for term, role in role_terms.items():
        if term in blob:
            return role
    return "unknown"


def parse_context_pack_text(text: str) -> tuple[dict[str, str], list[CandidateItem], dict[str, int]]:
    sections = split_sections(text)
    candidates: list[CandidateItem] = []
    omitted = {
        "weak_candidates_count": 0,
        "low_score_candidates_count": 0,
        "duplicate_candidates_count": 0,
        "over_budget_candidates_count": 0,
    }
    for section_name, body in sections.items():
        section_key = section_name.strip().lower()
        if section_key in ACTIVE_SECTIONS or section_key in WEAK_SECTIONS:
            parsed = parse_metadata_items(section_name, body)
            if section_key in WEAK_SECTIONS:
                omitted["weak_candidates_count"] += len(parsed)
            candidates.extend(parsed)
    return sections, candidates, omitted


def parse_context_pack_path(path: Path) -> tuple[dict[str, str], list[CandidateItem], dict[str, int]]:
    if path.suffix.lower() in {".json", ".jsonl"}:
        return parse_context_pack_json(path)
    text = path.read_text(encoding="utf-8")
    return parse_context_pack_text(text)


def filter_candidates_by_source_key(candidates: list[CandidateItem], source_key: str) -> list[CandidateItem]:
    if not source_key:
        return candidates
    return [
        candidate
        for candidate in candidates
        if candidate.metadata.get("source_key") == source_key
        or str(candidate.statement_pointer or "").startswith(f"{source_key}:")
        or str(candidate.proof_pointer or "").startswith(f"{source_key}:")
    ]


def context_pack_score(path: Path, intent: dict[str, Any], source_key: str = "") -> float:
    try:
        _, candidates, _ = parse_context_pack_path(path)
    except Exception:
        return 0.0
    if source_key:
        source_matches = filter_candidates_by_source_key(candidates, source_key)
        path_match = source_key.lower() in path.as_posix().lower()
        if not source_matches and not path_match:
            return 0.0
        candidates = source_matches or candidates
    scored = score_candidates(candidates, intent)
    return sum(max(0.0, candidate.score) for candidate in scored[:8])


def select_context_packs_for_intent(
    paths: list[Path],
    intent: dict[str, Any],
    *,
    source_key: str = "",
    limit: int = 3,
) -> list[Path]:
    ranked = [(context_pack_score(path, intent, source_key), path) for path in paths]
    return [path for score, path in sorted(ranked, key=lambda item: item[0], reverse=True) if score > 0][:limit]


def parse_context_pack_json(path: Path) -> tuple[dict[str, str], list[CandidateItem], dict[str, int]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValidationError(f"context pack JSON must be an object: {path}")
    sections = {key: f"{len(value)} metadata items" for key, value in data.items() if isinstance(value, list)}
    candidates: list[CandidateItem] = []
    omitted = {
        "weak_candidates_count": 0,
        "low_score_candidates_count": 0,
        "duplicate_candidates_count": 0,
        "over_budget_candidates_count": 0,
    }
    section_map = {
        "primary_cards": "Primary Cards",
        "primary_items": "Primary Items",
        "supporting_cards": "Supporting Cards",
        "supporting_items": "Supporting Items",
        "background_definitions": "Background Definitions",
        "background_items": "Background Items",
        "context_items": "Context Items",
        "weak_or_excluded_candidates": "Weak or Excluded Candidates",
        "weak_candidates": "Weak or Excluded Candidates",
        "excluded_candidates": "Weak or Excluded Candidates",
    }
    for key, section_name in section_map.items():
        values = data.get(key, [])
        if not isinstance(values, list):
            continue
        parsed = [candidate_from_json_item(section_name, value) for value in values if isinstance(value, dict)]
        compacted = [item for item in parsed if item is not None]
        if section_name.lower() in WEAK_SECTIONS:
            omitted["weak_candidates_count"] += len(compacted)
        candidates.extend(compacted)
    return sections, candidates, omitted


def candidate_from_json_item(section_name: str, data: dict[str, Any]) -> CandidateItem | None:
    item_id = str(first_json_value(data, ["item_id", "card_id", "id"]) or "")
    if not item_id:
        return None
    title = str(
        first_json_value(data, ["title", "generated_title", "short_label", "heading_text", "section_heading"])
        or item_id
    )
    item_type = str(first_json_value(data, ["item_type", "card_type", "type"]) or "unknown")
    dependency_role = str(first_json_value(data, ["dependency_role"]) or infer_json_dependency_role(data, title))
    why = str(first_json_value(data, ["why_relevant", "why_included", "why_background_included"]) or "")
    retrieval = data.get("retrieval", {})
    if isinstance(retrieval, dict) and not why:
        reasons = retrieval.get("promoted_reasons", [])
        if isinstance(reasons, list):
            why = "; ".join(str(reason) for reason in reasons[:3])
    statement_pointer = pointer_from_json(data, ["statement_pointer", "statement_range", "strict_range", "probable_range"])
    proof_data = data.get("proof")
    if isinstance(proof_data, dict):
        proof_data = {"source_key": data.get("source_key"), **proof_data}
    else:
        proof_data = data
    proof_pointer = pointer_from_json(proof_data, ["proof_pointer", "proof_range"])
    confidence = confidence_from_json(data)
    metadata = flatten_json_metadata(data)
    return CandidateItem(
        section=section_name,
        item_id=item_id,
        title=title,
        item_type=item_type,
        dependency_role=dependency_role,
        why_relevant=why,
        statement_pointer=statement_pointer,
        proof_pointer=proof_pointer,
        confidence=confidence,
        metadata=metadata,
    )


def first_json_value(data: dict[str, Any], keys: list[str]) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def pointer_from_json(data: dict[str, Any], keys: list[str]) -> str | None:
    for key in keys:
        value = data.get(key)
        pointer = compact_pointer(value, data.get("source_key"))
        if pointer:
            return pointer
    return None


def compact_pointer(value: Any, source_key: Any = None) -> str | None:
    if not value:
        return None
    if isinstance(value, str):
        return safe_pointer(value)
    if isinstance(value, dict):
        for nested_key in ("statement_range", "proof_range", "strict_range", "probable_range"):
            nested = value.get(nested_key)
            if isinstance(nested, dict):
                pointer = compact_pointer(nested, source_key)
                if pointer:
                    return pointer
        start = value.get("line_start")
        end = value.get("line_end")
        selected_type = value.get("selected_range_type")
        source = str(source_key or "").strip()
        if start is not None and end is not None:
            prefix = f"{source}:" if source else ""
            suffix = f" ({selected_type})" if selected_type else ""
            return f"{prefix}lines {start}-{end}{suffix}"
    return None


def infer_json_dependency_role(data: dict[str, Any], title: str) -> str:
    return infer_dependency_role(
        {
            "item_type": str(data.get("item_type", "")),
            "card_type": str(data.get("card_type", "")),
        },
        title,
    )


def confidence_from_json(data: dict[str, Any]) -> str:
    verification = data.get("verification", {})
    retrieval = data.get("retrieval", {})
    warnings = data.get("warnings", [])
    if isinstance(verification, dict) and verification.get("status") == "verified":
        return "high"
    if isinstance(retrieval, dict) and retrieval.get("final_tier") in {"primary_cards", "primary_items"}:
        return "medium"
    if isinstance(warnings, list) and warnings:
        return "low"
    return "medium"


def flatten_json_metadata(data: dict[str, Any]) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for key in (
        "heading_text",
        "section_heading",
        "source_key",
        "source_title",
        "source_authors",
        "citekey",
        "short_label",
        "generated_title",
        "retrieval_text",
        "statement_summary",
        "keywords",
        "proof_available",
        "theorem_label",
        "tier",
    ):
        if key in data and data[key] not in (None, "", [], {}):
            metadata[key] = stringify_metadata_value(data[key])
    retrieval = data.get("retrieval", {})
    if isinstance(retrieval, dict):
        for key in (
            "matched_core_terms",
            "matched_alias_terms",
            "matched_strong_core_terms",
            "promoted_reasons",
            "demoted_reasons",
            "retrieval_text",
            "query_hints",
        ):
            value = retrieval.get(key)
            if value:
                metadata[key] = stringify_metadata_value(value)
        if retrieval.get("proof_available") is not None:
            metadata["proof_available"] = str(bool(retrieval.get("proof_available"))).lower()
    return metadata


def stringify_metadata_value(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(item) for item in value)
    if isinstance(value, dict):
        return " ".join(f"{key}={child}" for key, child in value.items())
    return str(value)


def find_retrieval_intent(proof_run: dict[str, Any], subgoal_id: str) -> dict[str, Any]:
    subgoal = next(
        (item for item in proof_run.get("subgoals", []) if isinstance(item, dict) and item.get("subgoal_id") == subgoal_id),
        {},
    )
    intent = subgoal.get("retrieval_intent", {}) if isinstance(subgoal, dict) else {}
    if isinstance(intent, dict) and intent.get("query"):
        return intent

    for turn in proof_run.get("agent_turns", []):
        output = turn.get("output", {}) if isinstance(turn, dict) else {}
        payload = output.get("payload", {}) if isinstance(output, dict) else {}
        for candidate in payload.get("retrieval_intents", []) if isinstance(payload, dict) else []:
            if isinstance(candidate, dict) and candidate.get("subgoal_id") == subgoal_id:
                return candidate

    if isinstance(intent, dict) and intent:
        return intent
    return {
        "intent_id": f"intent-{subgoal_id}",
        "subgoal_id": subgoal_id,
        "query": subgoal.get("statement", "") if isinstance(subgoal, dict) else "",
        "desired_dependency_roles": [],
        "required_item_types": [],
        "excluded_noise": [],
        "context_budget": {},
        "open_questions": [],
    }


def context_budget_for(proof_run: dict[str, Any], subgoal_id: str, defaults: dict[str, int | bool]) -> dict[str, Any]:
    subgoal = next(
        (item for item in proof_run.get("subgoals", []) if isinstance(item, dict) and item.get("subgoal_id") == subgoal_id),
        {},
    )
    budget = dict(defaults)
    if isinstance(subgoal, dict):
        budget.update(subgoal.get("context_budget", {}) or {})
    return {
        "max_core_items": int(budget.get("max_core_items", 6)),
        "max_aux_items": int(budget.get("max_aux_items", 4)),
        "max_context_items": int(budget.get("max_context_items", 2)),
        "include_weak_candidates": bool(budget.get("include_weak_candidates", False)),
    }


def query_terms(intent: dict[str, Any]) -> set[str]:
    text_parts = [
        str(intent.get("query", "")),
        " ".join(str(item) for item in intent.get("desired_dependency_roles", [])),
        " ".join(str(item) for item in intent.get("required_item_types", [])),
    ]
    return {
        term
        for term in re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", " ".join(text_parts).lower())
        if term not in {"the", "and", "for", "with", "from", "into", "that", "this"}
    }


def query_phrases(intent: dict[str, Any]) -> list[str]:
    query = str(intent.get("query", "")).lower()
    normalized = normalize_search_text(query)
    phrases = []
    if normalized:
        phrases.append(normalized)
    tokens = [term for term in re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", query) if term not in query_stopwords()]
    for size in (3, 2):
        for index in range(0, max(0, len(tokens) - size + 1)):
            phrase = " ".join(tokens[index : index + size])
            if phrase and phrase not in phrases:
                phrases.append(phrase)
    return phrases


def query_stopwords() -> set[str]:
    return {"the", "and", "for", "with", "from", "into", "that", "this", "paper", "card", "proof"}


def normalize_search_text(value: str) -> str:
    return " ".join(re.findall(r"[a-zA-Z][a-zA-Z0-9_]{1,}", value.lower()))


def token_set(value: str) -> set[str]:
    return {
        term
        for term in re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", value.lower())
        if term not in query_stopwords()
    }


def weighted_token_overlap(terms: set[str], text: str, weight: float) -> float:
    if not terms or not text:
        return 0.0
    tokens = token_set(text)
    return weight * len(terms.intersection(tokens))


def phrase_score(phrases: Iterable[str], text: str, weight: float) -> float:
    if not text:
        return 0.0
    normalized = normalize_search_text(text)
    return sum(weight for phrase in phrases if phrase and phrase in normalized)


def field(candidate: CandidateItem, key: str) -> str:
    return candidate.metadata.get(key, "")


def source_key_for(candidate: CandidateItem) -> str:
    source_key = field(candidate, "source_key")
    if source_key:
        return source_key
    pointer = candidate.statement_pointer or candidate.proof_pointer or ""
    if ":" in pointer:
        return pointer.split(":", 1)[0]
    if ":" in candidate.item_id:
        return candidate.item_id.split(":", 1)[0]
    return ""


def card_sequence_for(candidate: CandidateItem) -> int:
    match = re.search(r"card-(\d+)", candidate.item_id)
    return int(match.group(1)) if match else 0


def implied_item_types(intent: dict[str, Any], terms: set[str]) -> set[str]:
    required = {str(item).lower() for item in intent.get("required_item_types", [])}
    mapping = {
        "definition": {"definition", "notation"},
        "define": {"definition", "notation"},
        "theorem": {"theorem", "proposition", "lemma", "corollary"},
        "lemma": {"lemma"},
        "proposition": {"proposition"},
        "corollary": {"corollary"},
        "proof": {"theorem", "proposition", "lemma", "corollary"},
        "construction": {"construction"},
    }
    for term in terms:
        required.update(mapping.get(term, set()))
    return required


def score_candidates(candidates: list[CandidateItem], intent: dict[str, Any]) -> list[CandidateItem]:
    terms = query_terms(intent)
    phrases = query_phrases(intent)
    required_types = implied_item_types(intent, terms)
    desired_roles = {str(item).lower() for item in intent.get("desired_dependency_roles", [])}
    for candidate in candidates:
        score = 0.0
        title = candidate.title
        retrieval_text = field(candidate, "retrieval_text")
        source_title = field(candidate, "source_title")
        citekey = field(candidate, "citekey")
        keywords = field(candidate, "keywords")
        statement_summary = field(candidate, "statement_summary")
        why = candidate.why_relevant

        score += phrase_score(phrases, title, 8.0)
        score += phrase_score(phrases, retrieval_text, 5.0)
        score += phrase_score(phrases, source_title, 2.0)
        score += weighted_token_overlap(terms, title, 4.0)
        score += weighted_token_overlap(terms, retrieval_text, 2.5)
        score += weighted_token_overlap(terms, statement_summary, 2.0)
        score += weighted_token_overlap(terms, keywords, 1.75)
        score += weighted_token_overlap(terms, source_title, 1.0)
        score += weighted_token_overlap(terms, citekey, 1.0)
        score += weighted_token_overlap(terms, why, 0.5)
        if candidate.item_type.lower() in required_types:
            score += 2.0
        if candidate.dependency_role.lower() in desired_roles:
            score += 2.0
        if candidate.section.strip().lower() in {"primary cards", "primary items"}:
            score += 1.5
        elif candidate.section.strip().lower() in {"supporting cards", "supporting items"}:
            score += 1.0
        elif candidate.section.strip().lower() in {"background definitions", "background items"}:
            score += 0.75
        if candidate.has_pointer:
            score += 1.0
        else:
            score -= 1.0
        if candidate.proof_pointer or field(candidate, "proof_available") == "true":
            score += 0.5
        lowered_title = candidate.title.lower()
        if "generated title" in lowered_title or "untitled" in lowered_title:
            score -= 1.0
        if re.fullmatch(r"(theorem|lemma|proposition|corollary|definition)(\s+[0-9.]+)?\s+[—-]\s+\1", lowered_title):
            score -= 1.0
        if candidate.is_weak:
            score -= 3.0
        candidate.score = score
        if score >= 5 and candidate.confidence == "low":
            candidate.confidence = "medium"
        if score >= 8:
            candidate.confidence = "high"
    return sorted(
        candidates,
        key=lambda item: (item.score, item.has_pointer, -card_sequence_for(item), item.item_id),
        reverse=True,
    )


def diversify_ranked_candidates(ranked: list[CandidateItem], target_count: int) -> list[CandidateItem]:
    if target_count <= 1 or len(ranked) <= target_count:
        return ranked
    selected: list[CandidateItem] = []
    remaining = list(ranked)
    source_counts: dict[str, int] = {}
    while remaining and len(selected) < min(target_count, len(ranked)):
        best_score = remaining[0].score
        threshold = best_score - max(1.5, abs(best_score) * 0.15)
        eligible = [item for item in remaining if item.score >= threshold]
        candidate = min(
            eligible,
            key=lambda item: (
                source_counts.get(source_key_for(item), 0),
                -item.score,
                -int(item.has_pointer),
                card_sequence_for(item),
                item.item_id,
            ),
        )
        selected.append(candidate)
        source = source_key_for(candidate)
        source_counts[source] = source_counts.get(source, 0) + 1
        remaining.remove(candidate)
    selected_ids = {item.item_id for item in selected}
    return selected + [item for item in ranked if item.item_id not in selected_ids]


def select_packet_items(
    candidates: list[CandidateItem],
    intent: dict[str, Any],
    budget: dict[str, Any],
    include_weak: bool = False,
) -> tuple[list[CandidateItem], list[CandidateItem], list[CandidateItem], dict[str, int]]:
    omitted = {
        "weak_candidates_count": 0,
        "low_score_candidates_count": 0,
        "duplicate_candidates_count": 0,
        "over_budget_candidates_count": 0,
    }
    seen: set[str] = set()
    filtered: list[CandidateItem] = []
    max_core = int(budget.get("max_core_items", 6))
    max_aux = int(budget.get("max_aux_items", 4))
    max_context = int(budget.get("max_context_items", 2))
    ranked = diversify_ranked_candidates(score_candidates(candidates, intent), max_core)
    for candidate in ranked:
        if candidate.item_id in seen:
            omitted["duplicate_candidates_count"] += 1
            continue
        seen.add(candidate.item_id)
        if candidate.is_weak and not include_weak:
            omitted["weak_candidates_count"] += 1
            continue
        if candidate.score <= 0:
            omitted["low_score_candidates_count"] += 1
            continue
        filtered.append(candidate)

    core = filtered[:max_core]
    aux = filtered[max_core : max_core + max_aux]
    context = filtered[max_core + max_aux : max_core + max_aux + max_context]
    omitted["over_budget_candidates_count"] += max(0, len(filtered) - len(core) - len(aux) - len(context))
    return core, aux, context, omitted


def compact_context_packet(
    proof_run: dict[str, Any],
    subgoal_id: str,
    candidates: list[CandidateItem],
    *,
    context_pack_ref: str | None = None,
    max_core: int = 6,
    max_aux: int = 4,
    max_context: int = 2,
    include_weak: bool = False,
) -> dict[str, Any]:
    intent = find_retrieval_intent(proof_run, subgoal_id)
    budget = context_budget_for(
        proof_run,
        subgoal_id,
        {
            "max_core_items": max_core,
            "max_aux_items": max_aux,
            "max_context_items": max_context,
            "include_weak_candidates": include_weak,
        },
    )
    if include_weak:
        budget["include_weak_candidates"] = True
    core, aux, context, omitted = select_packet_items(candidates, intent, budget, bool(budget["include_weak_candidates"]))
    open_questions = list(intent.get("open_questions", [])) if isinstance(intent.get("open_questions"), list) else []
    retrieval_notes: list[str] = []
    if context_pack_ref:
        retrieval_notes.append(f"parsed metadata-only context pack: {context_pack_ref}")
    if not candidates:
        open_questions.append("No metadata candidates were available for this retrieval intent.")
    if not any(item.has_pointer for item in core):
        open_questions.append("No selected core item has a real statement or proof pointer.")

    packet = {
        "packet_id": make_id("packet-"),
        "run_id": proof_run["run_id"],
        "subgoal_id": subgoal_id,
        "retrieval_intent_id": intent.get("intent_id"),
        "query": intent.get("query", ""),
        "retrieval_intent": intent.get("proof_goal_type") or intent.get("retrieval_intent") or "unknown",
        "context_budget": budget,
        "core_items": [item.to_packet_item() for item in core],
        "aux_items": [item.to_packet_item() for item in aux],
        "context_items": [item.to_packet_item() for item in context],
        "omitted_retrieval_material": omitted,
        "retrieval_notes": retrieval_notes,
        "open_retrieval_questions": unique_strings(open_questions),
    }
    validate_no_forbidden_claims(packet)
    return packet


def unique_strings(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            result.append(value)
            seen.add(value)
    return result


def packet_has_sufficient_real_context(packet: dict[str, Any]) -> bool:
    core_items = packet.get("core_items", [])
    if not isinstance(core_items, list) or not core_items:
        return False
    real_core = [
        item
        for item in core_items
        if isinstance(item, dict)
        and (item.get("statement_pointer") or item.get("proof_pointer"))
        and item.get("confidence") in {"medium", "high"}
    ]
    return bool(real_core)


def role_output_for_packet(proof_run: dict[str, Any], packet: dict[str, Any], role_output_ref: str | None = None) -> dict[str, Any]:
    sufficient = packet_has_sufficient_real_context(packet)
    next_role = "prover" if sufficient else "retriever"
    subgoal_id = packet.get("subgoal_id")
    open_obligations = []
    if not sufficient:
        open_obligations.append(
            {
                "obligation_id": make_id("obligation-"),
                "run_id": proof_run["run_id"],
                "scope": "subgoal",
                "subgoal_id": subgoal_id,
                "role": "retriever",
                "description": "Retrieve metadata items with real statement or proof pointers before handing this subgoal to Prover.",
                "blocking": True,
                "suggested_next_action": "provide a metadata-only context pack or refine local retrieval",
                "candidate_support": [item.get("item_id", "") for item in packet.get("core_items", []) if isinstance(item, dict)],
                "status": "open",
            }
        )

    decision = {
        "decision_id": make_id("decision-"),
        "run_id": proof_run["run_id"],
        "subgoal_id": subgoal_id,
        "made_by": "retriever",
        "decision_type": "prover_handoff" if sufficient else "request_followup_retrieval",
        "reason": "Compact packet contains at least one medium-or-better core item with a real pointer."
        if sufficient
        else "Compact packet lacks enough real pointed metadata for a Prover handoff.",
        "action": "handoff to prover" if sufficient else "continue retrieval",
        "affected_subgoals": [subgoal_id] if subgoal_id else [],
        "created_outputs": [packet.get("packet_id", ""), role_output_ref or ""],
        "status": "open",
    }
    output = {
        "output_id": make_id("output-"),
        "run_id": proof_run["run_id"],
        "role": "retriever",
        "subgoal_id": subgoal_id,
        "output_type": "compact_context_packet",
        "payload": {
            "compact_context_packet": packet,
            "omitted_retrieval_material": packet.get("omitted_retrieval_material", {}),
            "retrieval_notes": packet.get("retrieval_notes", []),
            "open_retrieval_questions": packet.get("open_retrieval_questions", []),
        },
        "used_context_items": [
            item["item_id"]
            for group in ("core_items", "aux_items", "context_items")
            for item in packet.get(group, [])
            if isinstance(item, dict) and item.get("item_id")
        ],
        "open_obligations": open_obligations,
        "decisions": [decision],
        "next_handoff": {
            "role": next_role,
            "subgoal_id": subgoal_id,
            "retrieval_intent_id": packet.get("retrieval_intent_id"),
        },
        "confidence": "medium" if sufficient else "low",
        "notes": "Retriever output is metadata-only and does not prove the subgoal.",
    }
    validate_no_forbidden_claims(output)
    return output


def discover_context_packs(lkb_root: str | None) -> list[Path]:
    if not lkb_root:
        return []
    root = resolve_metadata_root(lkb_root)
    if not root.exists() or not root.is_dir():
        raise ValidationError(f"LKB root not found: {lkb_root}")
    candidates: list[Path] = []
    for path in root.rglob("*.md"):
        lowered = path.name.lower()
        if "context" in lowered and "pack" in lowered:
            candidates.append(path)
    for path in root.rglob("*.json"):
        lowered = path.name.lower()
        if "context" in lowered and "pack" in lowered:
            candidates.append(path)
    for path in root.rglob("*.jsonl"):
        lowered = path.name.lower()
        if "context" in lowered and "pack" in lowered:
            candidates.append(path)
    return sorted(candidates)


def resolve_metadata_root(path_text: str) -> Path:
    lowered = path_text.lower()
    for forbidden in ("private" + "-vault", "source" + "-vault", "research-diary", "manuscript"):
        if forbidden in lowered:
            raise ValidationError(f"forbidden metadata root component: {forbidden}")
    path = Path(path_text).expanduser().resolve()
    if not path.is_dir():
        raise ValidationError(f"metadata root must be an existing directory: {path_text}")
    return path
