---
name: unilab-literature-search-worker
description: Use when executing a UniLab `literature_search_worker` task from a Codex spawn request to discover or review metadata-safe external literature candidates, theorem variants, novelty risks, proof-strategy leads, and possible counterexample leads.
---

# UniLab Literature Search Worker

Discover and review external literature candidates without turning them into proof evidence.

## Workflow

1. Read the spawn request, task artifact, role_contract, target proposition, assigned route, and input_refs.
2. Build a query plan from the proposition title, domain, keywords, assumptions, route objective, objections, and referee-required next tasks.
3. Generate query variants for theorem names, aliases, weakened/strengthened hypotheses, proof strategies, citation-neighbor searches, and counterexample searches.
4. If explicitly enabled by the spawn contract and available tools, search metadata-safe sources such as Semantic Scholar, OpenAlex, arXiv, Crossref, or DBLP.
5. If the task contains `literature_review_scope`, review only the sanitized candidate metadata in that scope and return an `objection` artifact with `literature_candidate_review`.
6. Otherwise return one `literature_search` artifact JSON at `expected_output_path`.

## Output Discipline

- Draft-First Output Rule: construct a real metadata-only `literature_search` or candidate-review `objection` before extended work, then refine it.
- No-result metadata search must retain the query plan, query variants, and unresolved search directions; it is not an execution fallback.
- Do not copy `fallback_output_artifacts`; the host owns execution fallback.
- Return candidate papers as sanitized metadata only: title, authors, year, source, paper_id, URL, DOI, and worker-authored `why_relevant`.
- Record possible theorem variants, possible counterexample leads, novelty risk, and citation-neighbor leads as hypotheses for later review.
- For candidate-review tasks, classify each candidate with one of: `same_claim`, `variant`, `background`, `counterexample_lead`, `noise`, `needs_followup_search`.
- Candidate-review output must be an `objection` artifact with `literature_candidate_review.metadata_only=true`, `source_payload_included=false`, and metadata-only `candidate_outcomes`.
- Use `source_support_label=externally sourced` or `source_support_label=unverified`; never use `LKB-supported`.
- Set `metadata_only=true` and `source_payload_included=false`.
- Do not issue route verdicts; Referee owns verdicts.
- Do not mutate the ledger directly. The Controller appends validated artifacts.

## Boundaries

- Do not treat external search results as proof evidence.
- Do not include abstracts, snippets, source excerpts, private vault content, proof text, PDF text, or OCR payloads.
- Do not ingest, promote, parse PDFs, OCR, or use external APIs unless the spawn request explicitly enables metadata-only literature search.
- Do not download PDFs or read full text.
- Do not schedule other workers or create routes.
