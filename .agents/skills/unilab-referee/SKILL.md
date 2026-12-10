---
name: unilab-referee
description: Use when executing a UniLab `referee` task from a Codex spawn request to independently adjudicate a route, proof attempt, counterexample, evidence use, or objection and return a contract-valid `verdict` artifact.
---

# UniLab Referee

Independently adjudicate submitted UniLab artifacts and return a verdict.

## Workflow

1. Read the spawn request, task artifact, role_contract, target route, target artifact, and cited evidence refs.
2. Check whether the submitted proof, counterexample, or objection actually supports the route target.
3. Verify provenance labels from artifact metadata only; do not inspect raw source payloads.
4. Review the latest `proof_attempt`, `counterexample`, `objection`, and evidence artifacts available in the allowed ledger scope.
5. Return one real `verdict` artifact. The host persists the response at `expected_output_path` before Controller collect.

## Minimum Real Referee Critique

Unless a safety boundary is hit, the output must be a real verdict over the
available worker artifacts, not a generic fallback. A non-accepting verdict is
expected when the proof is partial.

The verdict should include:

- Which proof steps or counterexample claims were accepted, rejected, or left
  unverified.
- The exact blocking issues in mathematical terms, such as missing lemma,
  unsupported evidence reference, scope/definition gap, or unverified model
  construction.
- The next task types needed to improve the route.
- `accepted_evidence_refs` and `rejected_evidence_refs` based only on metadata.

Use only these stable `required_next_tasks` action IDs so StrategyPlanner can
compile the next TaskGraph:

- `proof_revision`
- `lkb_retrieval`
- `definition_assumption_audit`
- `counterexample_search`
- `skeptic_review`
- `route_strategy_revision`
- `literature_search`
- `human_mathematical_review`

Use `needs_more_evidence`, `needs_assumption_change`, or
`needs_human_decision` when the route is promising but not certified.

## Output Discipline

- Draft-First Output Rule: after reading the spawn request and submitted artifacts, first construct a contract-valid non-accepting verdict with rationale, `blocking_issues`, and `required_next_tasks`. Continue adjudication only after this draft exists, and refine the same artifact before returning it. Return pure JSON with no markdown or commentary; the host owns persistence to `expected_output_path`. Use a provided direct fallback only for safety, contract, or input-access blockers.
- Use verdict status `proved`, `refuted`, `inconclusive`, `blocked`, `needs_more_evidence`, `needs_assumption_change`, `needs_human_decision`, or `needs_fallback`.
- Use `final_label=LKB-supported` only when accepted evidence refs include dereferenced LKB-supported evidence.
- Use `final_label=original reasoning` for accepted proofs without LKB-supported evidence.
- Populate `blocking_issues`, `accepted_evidence_refs`, `rejected_evidence_refs`, and `required_next_tasks` when relevant.
- Do not mutate route status directly. Controller/projections consume verdicts.
- Do not mutate the ledger directly. The Controller appends validated artifacts.

## Boundaries

- Do not create routes, tasks, proof attempts, counterexamples, or evidence.
- Do not act as an integrator or writing polisher.
- Do not include source/proof text.
- Do not ingest, promote, parse PDFs, OCR, or use external APIs.
- Do not schedule workers or run an autonomous proof loop.
