"""Metadata-only literature search helpers for UniLab.

This module is intentionally narrow: it can query public metadata APIs and
turn the result into a sanitized `literature_search` artifact.  It never stores
abstracts, snippets, PDF text, proof text, or source payloads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from .schema import ActorType, Artifact, ArtifactType, EvidenceKind, EvidenceRef, ProvenanceLabel


UrlOpen = Callable[[Request, int], Any]


class LiteratureBackendError(RuntimeError):
    """Raised when an external metadata backend cannot be queried."""


@dataclass(frozen=True)
class LiteratureSearchResult:
    backend: str
    query_variants: list[str]
    candidate_papers: list[dict[str, Any]] = field(default_factory=list)
    citation_neighbors: list[dict[str, Any]] = field(default_factory=list)
    backend_error: str = ""


def build_query_variants(title: str, keywords: list[str], *, max_variants: int = 8) -> list[str]:
    """Build theorem-variant-oriented metadata queries."""

    cleaned_title = " ".join(str(title or "target proposition").split())
    theorem_name = _strip_result_label(cleaned_title)
    keyword_terms = _search_terms("", keywords)
    theorem_terms = _search_terms(theorem_name, [])
    terms = _search_terms(cleaned_title, keywords)
    domain_suffix = " ".join(keyword_terms[:4])
    keyword_phrases = [_collapse(str(keyword)) for keyword in keywords if len(_search_terms(str(keyword), [])) >= 2]
    keyword_acronyms = [_acronym(keyword) for keyword in keyword_phrases]
    keyword_acronyms = [item for item in keyword_acronyms if item]
    variants = [
        theorem_name,
        _quoted_phrase_query(keyword_phrases[:3]),
        f"{theorem_name} {domain_suffix}",
        f"{theorem_name} theorem",
        f"{theorem_name} lemma",
        f"{theorem_name} counterexample",
        f"{theorem_name} weaker hypotheses",
        cleaned_title,
    ]
    if keyword_acronyms:
        variants.append(" ".join(keyword_acronyms[:4]))
    if "implies" in theorem_name.lower() and len(keyword_acronyms) >= 2:
        variants.append(f"{keyword_acronyms[0]} implies {keyword_acronyms[1]}")
    if theorem_terms and keyword_terms:
        variants.append(" ".join([*theorem_terms[:4], *keyword_terms[:4]]))
    if terms:
        variants.append(" ".join(terms[:8]))
    return _dedupe_nonempty(variants)[:max_variants]


def search_literature_metadata(
    *,
    backend: str,
    query_variants: list[str],
    max_results: int = 5,
    timeout: int = 15,
    max_queries: int = 3,
    opener: UrlOpen | None = None,
    secrets: dict[str, str] | None = None,
) -> LiteratureSearchResult:
    """Search public metadata backends and return sanitized candidates."""

    resolved = str(backend or "local_fallback").strip().lower()
    if resolved == "arxiv":
        return _search_arxiv(
            query_variants=query_variants,
            max_results=max_results,
            timeout=timeout,
            max_queries=max_queries,
            opener=opener,
        )
    if resolved == "openalex":
        return _search_openalex(
            query_variants=query_variants,
            max_results=max_results,
            timeout=timeout,
            max_queries=max_queries,
            opener=opener,
            secrets=secrets or {},
        )
    raise LiteratureBackendError(f"unsupported literature backend: {backend}")


def build_literature_search_artifact(
    *,
    search_id: str,
    route_id: str,
    target_claim_id: str,
    result: LiteratureSearchResult,
    worker_execution_mode: str,
) -> dict[str, Any]:
    """Create a metadata-only UniLab literature_search artifact."""

    candidates = [sanitize_literature_candidate(candidate) for candidate in result.candidate_papers]
    support_label = ProvenanceLabel.EXTERNALLY_SOURCED if candidates else ProvenanceLabel.UNVERIFIED
    novelty_risk = "medium" if candidates else "unknown_without_external_metadata_search"
    if result.backend_error:
        novelty_risk = "unknown_backend_error"
    return Artifact(
        artifact_id=search_id,
        artifact_type=ArtifactType.LITERATURE_SEARCH,
        created_by=ActorType.WORKER,
        payload={
            "search_id": search_id,
            "route_id": route_id,
            "target_claim_id": target_claim_id,
            "author": "literature_search_worker",
            "metadata_only": True,
            "source_payload_included": False,
            "external_api_used": not bool(result.backend_error),
            "backend": result.backend,
            "backend_error": result.backend_error,
            "query_plan": [
                "Search theorem-name, hypothesis-change, proof-strategy, and counterexample metadata variants.",
                "Use returned titles/authors/identifiers only; discard long-form text and source payloads.",
            ],
            "query_variants": list(result.query_variants),
            "candidate_papers": candidates,
            "citation_neighbors": [sanitize_literature_candidate(item) for item in result.citation_neighbors],
            "reading_leads": _reading_leads_from_candidates(candidates),
            "proof_strategy_leads": _proof_strategy_leads_from_candidates(candidates),
            "possible_variants": _possible_variants_from_candidates(candidates),
            "possible_counterexample_leads": _possible_counterexample_leads_from_candidates(candidates),
            "novelty_risk": novelty_risk,
            "source_support_label": str(support_label),
            "worker_execution_mode": worker_execution_mode,
        },
    ).to_dict()


def evidence_refs_from_literature_search(
    *,
    claim_id: str,
    literature_payload: dict[str, Any],
    evidence_id_prefix: str,
    limit: int = 5,
) -> list[EvidenceRef]:
    """Convert metadata-only reading leads into non-authoritative evidence refs."""

    leads = literature_payload.get("reading_leads", [])
    if not isinstance(leads, list):
        return []
    refs: list[EvidenceRef] = []
    for index, lead in enumerate(leads[:limit], start=1):
        if not isinstance(lead, dict):
            continue
        lead_id = str(lead.get("lead_id") or lead.get("candidate_id") or f"reading-lead-{index}").strip()
        if not lead_id:
            continue
        refs.append(
            EvidenceRef(
                kind=EvidenceKind.EXTERNAL_SOURCE,
                claim_id=claim_id,
                source_qualified_item_id=lead_id,
                supports=_literature_support_note(lead),
                provenance_label=ProvenanceLabel.EXTERNALLY_SOURCED,
                dereferenced=False,
                local_private=False,
                source_payload_included=False,
                evidence_id=f"{evidence_id_prefix}-{index}",
            )
        )
    return refs


def sanitize_literature_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Keep only metadata-safe fields from a backend candidate."""

    allowed = {
        "candidate_id",
        "title",
        "authors",
        "year",
        "source",
        "paper_id",
        "url",
        "doi",
        "why_relevant",
        "support_status",
        "query_source",
        "relevance_score",
        "matched_terms",
    }
    safe: dict[str, Any] = {}
    for key in allowed:
        value = candidate.get(key, "" if key != "authors" else [])
        if key in {"authors", "matched_terms"}:
            safe[key] = [str(author) for author in value if str(author).strip()] if isinstance(value, list) else []
        elif key == "relevance_score":
            safe[key] = _safe_score(value)
        else:
            safe[key] = str(value or "").strip()
    if not safe["candidate_id"]:
        safe["candidate_id"] = _candidate_id(safe["source"], safe["paper_id"], safe["title"])
    if not safe["support_status"]:
        safe["support_status"] = str(ProvenanceLabel.EXTERNALLY_SOURCED)
    return safe


def _literature_support_note(lead: dict[str, Any]) -> str:
    possible_use = str(lead.get("possible_use") or "research_context").strip() or "research_context"
    priority = str(lead.get("priority") or "medium").strip() or "medium"
    confidence = str(lead.get("confidence") or "unverified").strip() or "unverified"
    return (
        "metadata-only literature reading lead; non-authoritative research context; "
        f"possible_use={possible_use}; priority={priority}; confidence={confidence}"
    )


def load_literature_secrets(path: Path | None) -> dict[str, str]:
    """Load optional dotenv-style metadata API settings without logging values."""

    if path is None or not path.exists():
        return {}
    secrets: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            secrets[key] = value
    return secrets


def _search_arxiv(
    *,
    query_variants: list[str],
    max_results: int,
    timeout: int,
    max_queries: int,
    opener: UrlOpen | None,
) -> LiteratureSearchResult:
    candidates: list[dict[str, Any]] = []
    last_error = ""
    for query in _selected_backend_queries(query_variants, max_queries=max_queries):
        params = urlencode({"search_query": _arxiv_search_query(query), "start": "0", "max_results": str(max_results)})
        request = Request(
            f"https://export.arxiv.org/api/query?{params}",
            headers={"User-Agent": "UniLab metadata search"},
        )
        try:
            body = _read_response((opener or _default_urlopen)(request, timeout))
        except Exception as exc:  # pragma: no cover - exercised through caller behavior.
            last_error = _safe_error(exc)
            continue
        for candidate in _parse_arxiv_candidates(body, max_results=max_results):
            candidate["query_source"] = query
            candidates.append(candidate)
    if not candidates and last_error:
        raise LiteratureBackendError(f"arxiv metadata query failed: {last_error}")
    candidates = rank_literature_candidates(candidates, query_variants=query_variants, max_results=max_results)
    return LiteratureSearchResult(
        backend="arxiv",
        query_variants=list(query_variants),
        candidate_papers=candidates,
    )


def _search_openalex(
    *,
    query_variants: list[str],
    max_results: int,
    timeout: int,
    max_queries: int,
    opener: UrlOpen | None,
    secrets: dict[str, str],
) -> LiteratureSearchResult:
    candidates: list[dict[str, Any]] = []
    last_error = ""
    for query in _selected_backend_queries(query_variants, max_queries=max_queries):
        params = {"search": query, "per-page": str(max_results)}
        mailto = secrets.get("OPENALEX_MAILTO") or secrets.get("OPENALEX_EMAIL")
        if mailto:
            params["mailto"] = mailto
        request = Request(
            f"https://api.openalex.org/works?{urlencode(params)}",
            headers={"User-Agent": "UniLab metadata search"},
        )
        try:
            body = _read_response((opener or _default_urlopen)(request, timeout))
        except Exception as exc:  # pragma: no cover - exercised through caller behavior.
            last_error = _safe_error(exc)
            continue
        for candidate in _parse_openalex_candidates(body, max_results=max_results):
            candidate["query_source"] = query
            candidates.append(candidate)
    if not candidates and last_error:
        raise LiteratureBackendError(f"openalex metadata query failed: {last_error}")
    candidates = rank_literature_candidates(candidates, query_variants=query_variants, max_results=max_results)
    return LiteratureSearchResult(
        backend="openalex",
        query_variants=list(query_variants),
        candidate_papers=candidates,
    )


def _parse_arxiv_candidates(body: bytes, *, max_results: int) -> list[dict[str, Any]]:
    root = ET.fromstring(body)
    ns = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    candidates: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", ns)[:max_results]:
        title = _collapse(entry.findtext("atom:title", default="", namespaces=ns))
        arxiv_url = _collapse(entry.findtext("atom:id", default="", namespaces=ns))
        paper_id = arxiv_url.rstrip("/").split("/")[-1] if arxiv_url else ""
        authors = [
            _collapse(author.findtext("atom:name", default="", namespaces=ns))
            for author in entry.findall("atom:author", ns)
        ]
        published = _collapse(entry.findtext("atom:published", default="", namespaces=ns))
        doi = _collapse(entry.findtext("arxiv:doi", default="", namespaces=ns))
        candidates.append(
            sanitize_literature_candidate(
                {
                    "candidate_id": _candidate_id("arxiv", paper_id, title),
                    "title": title,
                    "authors": authors,
                    "year": published[:4],
                    "source": "arxiv",
                    "paper_id": paper_id,
                    "url": arxiv_url,
                    "doi": doi,
                    "why_relevant": "Returned by arXiv metadata search for a target proposition query variant.",
                    "support_status": str(ProvenanceLabel.EXTERNALLY_SOURCED),
                }
            )
        )
    return candidates


def _parse_openalex_candidates(body: bytes, *, max_results: int) -> list[dict[str, Any]]:
    data = json.loads(body.decode("utf-8"))
    results = data.get("results", []) if isinstance(data, dict) else []
    candidates: list[dict[str, Any]] = []
    for index, item in enumerate(results[:max_results], start=1):
        if not isinstance(item, dict):
            continue
        primary_location = item.get("primary_location", {}) if isinstance(item.get("primary_location"), dict) else {}
        source = primary_location.get("source") if isinstance(primary_location, dict) else {}
        if not isinstance(source, dict):
            source = {}
        authorships = item.get("authorships", []) if isinstance(item.get("authorships"), list) else []
        authors = []
        for authorship in authorships:
            if not isinstance(authorship, dict):
                continue
            author = authorship.get("author", {})
            if isinstance(author, dict) and author.get("display_name"):
                authors.append(str(author["display_name"]))
        openalex_id = str(item.get("id") or "")
        paper_id = openalex_id.rstrip("/").split("/")[-1] if openalex_id else f"openalex-{index}"
        candidates.append(
            sanitize_literature_candidate(
                {
                    "candidate_id": _candidate_id("openalex", paper_id, str(item.get("display_name") or "")),
                    "title": item.get("display_name") or "",
                    "authors": authors,
                    "year": item.get("publication_year") or "",
                    "source": str(source.get("display_name") or "OpenAlex"),
                    "paper_id": paper_id,
                    "url": item.get("doi") or item.get("id") or "",
                    "doi": item.get("doi") or "",
                    "why_relevant": "Returned by OpenAlex metadata search for a target proposition query variant.",
                    "support_status": str(ProvenanceLabel.EXTERNALLY_SOURCED),
                }
            )
        )
    return candidates


def rank_literature_candidates(
    candidates: list[dict[str, Any]],
    *,
    query_variants: list[str],
    max_results: int,
) -> list[dict[str, Any]]:
    """Deduplicate and rank metadata candidates by title/query overlap."""

    target_terms = set(_search_terms(" ".join(query_variants), []))
    best_by_key: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        safe = sanitize_literature_candidate(candidate)
        key = (safe.get("source", ""), safe.get("paper_id", ""), safe.get("title", "").lower())
        existing = best_by_key.get("|".join(key))
        scored = _score_candidate(safe, target_terms, query_variants=query_variants)
        if existing is None or scored["relevance_score"] > existing["relevance_score"]:
            best_by_key["|".join(key)] = scored
    ranked = sorted(
        best_by_key.values(),
        key=lambda item: (item.get("relevance_score", 0), len(item.get("matched_terms", [])), item.get("year", "")),
        reverse=True,
    )
    return [sanitize_literature_candidate(candidate) for candidate in ranked[:max_results]]


def _possible_variants_from_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not candidates:
        return []
    return [
        {
            "variant_type": "metadata_title_neighbor",
            "description": "Inspect candidate titles for theorem-name changes, stronger hypotheses, or related conclusions.",
            "confidence": "medium",
        }
    ]


def _possible_counterexample_leads_from_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    for candidate in candidates:
        title = str(candidate.get("title") or "").lower()
        if "counterexample" in title or "failure" in title:
            return [
                {
                    "lead_type": "metadata_counterexample_title",
                    "description": "A candidate title contains counterexample/failure language; route should trigger counterexample review.",
                    "confidence": "medium",
                }
            ]
    return []


def _reading_leads_from_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    leads: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates[:5], start=1):
        title = str(candidate.get("title") or "").strip()
        if not title:
            continue
        candidate_id = str(candidate.get("candidate_id") or f"candidate-{index}")
        leads.append(
            {
                "lead_id": f"lead-{candidate_id}",
                "candidate_id": candidate_id,
                "title_or_query": title,
                "author_hint": ", ".join(str(author) for author in candidate.get("authors", [])[:3])
                if isinstance(candidate.get("authors"), list)
                else "",
                "identifier_hint": str(candidate.get("paper_id") or candidate.get("doi") or candidate.get("url") or ""),
                "why_read": str(candidate.get("why_relevant") or "Inspect this metadata candidate as a possible route neighbor."),
                "possible_use": _candidate_possible_use(candidate),
                "priority": "high" if int(candidate.get("relevance_score") or 0) >= 7 else "medium",
                "confidence": "medium",
                "reading_instructions": (
                    "Inspect the statement, hypotheses, and proof strategy if available; do not copy source text into UniLab artifacts."
                ),
                "verification_status": str(candidate.get("support_status") or ProvenanceLabel.EXTERNALLY_SOURCED),
            }
        )
    return leads


def _proof_strategy_leads_from_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not candidates:
        return []
    return [
        {
            "lead_type": "candidate_neighbor_strategy",
            "description": "Ask proof and skeptic workers to inspect high-priority reading leads for reusable definitions, lemmas, proof routes, or obstructions.",
            "confidence": "medium",
        }
    ]


def _candidate_possible_use(candidate: dict[str, Any]) -> str:
    title = str(candidate.get("title") or "").lower()
    if "counterexample" in title or "failure" in title or "independence" in title:
        return "counterexample"
    if "definition" in title or "axiom" in title or "determinacy" in title:
        return "definition"
    if "proof" in title or "theorem" in title or "lemma" in title:
        return "proof_idea"
    return "background"


def _first_query(query_variants: list[str]) -> str:
    for query in query_variants:
        cleaned = " ".join(str(query).split())
        if cleaned:
            return cleaned
    return "target proposition"


def _selected_backend_queries(query_variants: list[str], *, max_queries: int) -> list[str]:
    queries = _dedupe_nonempty(query_variants)
    if not queries:
        queries = ["target proposition"]
    return queries[: max(1, max_queries)]


def _arxiv_search_query(query: str) -> str:
    quoted = _quoted_phrases(query)
    if quoted:
        return " AND ".join(f'all:"{phrase}"' for phrase in quoted)
    if ":" in query or " AND " in query:
        return query
    return f"all:{query}"


def _strip_result_label(title: str) -> str:
    cleaned = _collapse(title)
    for separator in ("—", "–", ":"):
        if separator in cleaned:
            left, right = cleaned.split(separator, 1)
            if _looks_like_result_label(left):
                return _collapse(right)
    words = cleaned.split()
    if len(words) > 2 and words[0].lower().rstrip(".") in {"theorem", "lemma", "corollary", "proposition"}:
        if any(ch.isdigit() for ch in words[1]):
            return _collapse(" ".join(words[2:]))
    return cleaned


def _looks_like_result_label(value: str) -> bool:
    lowered = value.lower()
    return any(kind in lowered for kind in ("theorem", "lemma", "corollary", "proposition")) and any(
        ch.isdigit() for ch in lowered
    )


def _score_candidate(candidate: dict[str, Any], target_terms: set[str], *, query_variants: list[str]) -> dict[str, Any]:
    title_terms = set(_search_terms(str(candidate.get("title") or ""), []))
    source_terms = set(_search_terms(str(candidate.get("source") or ""), []))
    matched_title = sorted(title_terms & target_terms)
    matched_source = sorted(source_terms & target_terms)
    score = len(matched_title) * 3 + len(matched_source)
    score += _phrase_bonus(str(candidate.get("title") or ""), query_variants)
    if candidate.get("doi") or candidate.get("url"):
        score += 1
    scored = dict(candidate)
    scored["matched_terms"] = sorted(set(matched_title + matched_source))
    scored["relevance_score"] = score
    return scored


def _phrase_bonus(title: str, query_variants: list[str]) -> int:
    lowered_title = title.lower()
    for query in query_variants:
        terms = _search_terms(str(query), [])
        for index in range(len(terms) - 1):
            phrase = f"{terms[index]} {terms[index + 1]}"
            if phrase in lowered_title:
                return 4
    return 0


def _search_terms(title: str, keywords: list[str]) -> list[str]:
    seen: set[str] = set()
    terms: list[str] = []
    for raw in [title, *keywords]:
        for token in str(raw).replace("_", " ").replace("-", " ").split():
            cleaned = "".join(ch.lower() for ch in token if ch.isalnum())
            is_acronym = token.isupper() and len(cleaned) >= 2
            if (len(cleaned) < 3 and not is_acronym) or cleaned in seen:
                continue
            seen.add(cleaned)
            terms.append(cleaned)
    return terms


def _quoted_phrase_query(phrases: list[str]) -> str:
    return " ".join(f'"{phrase}"' for phrase in phrases if phrase)


def _quoted_phrases(value: str) -> list[str]:
    phrases: list[str] = []
    current: list[str] = []
    in_quote = False
    for char in str(value):
        if char == '"':
            if in_quote and current:
                phrase = _collapse("".join(current))
                if phrase:
                    phrases.append(phrase)
            current = []
            in_quote = not in_quote
            continue
        if in_quote:
            current.append(char)
    return phrases


def _acronym(value: str) -> str:
    stopwords = {"a", "an", "the", "of", "on", "for", "to", "and", "or", "in", "with"}
    letters = [
        term[0].upper()
        for term in _search_terms(value, [])
        if term not in stopwords
    ]
    return "".join(letters) if len(letters) >= 2 else ""


def _dedupe_nonempty(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        cleaned = " ".join(str(value).split())
        key = cleaned.lower()
        if not cleaned or key in seen:
            continue
        seen.add(key)
        output.append(cleaned)
    return output


def _candidate_id(source: str, paper_id: str, title: str) -> str:
    basis = paper_id or title
    slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in basis)[:80].strip("-")
    return f"{source or 'literature'}-{slug or 'candidate'}"


def _safe_score(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _collapse(value: str) -> str:
    return " ".join(str(value or "").split())


def _read_response(response: Any) -> bytes:
    with response:
        body = response.read()
    return body if isinstance(body, bytes) else bytes(body)


def _default_urlopen(request: Request, timeout: int) -> Any:
    return urlopen(request, timeout=timeout)


def _safe_error(exc: Exception) -> str:
    message = str(exc).replace("\n", " ").strip()
    return message[:240] or exc.__class__.__name__
