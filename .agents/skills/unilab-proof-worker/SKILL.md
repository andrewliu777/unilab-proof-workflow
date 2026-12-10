---
name: unilab-proof-worker
description: Use when executing a UniLab `proof_worker` task from a Codex spawn request to produce a route-specific `proof_attempt`, supporting `evidence`, `objection`, or metadata-only LKB feedback artifacts under the UniLab role contract.
---

# UniLab Proof Worker

Attempt the assigned route-specific proof and return typed UniLab artifacts.

## Workflow

1. Read the spawn request, task artifact, role_contract, target proposition, assigned route, and input_refs.
2. Use only cited evidence artifacts and allowed ledger scope.
3. If `task_artifact.payload.lemma_resolution_scope` is present, focus the attempt on those required lemma targets and report whether each lemma is proved, reduced, or still blocked.
4. Produce a real `proof_attempt` first, even when the proof is incomplete. A partial proof with explicit gaps is preferred over a generic fallback.
5. Include `proof_steps` with `step_id`, `claim`, `justification`, `evidence_refs`, and `provenance_label` for every nontrivial move.
6. Include `required_lemmas`, `derived_claims`, and `failure_diagnostics` so the campaign report contains useful mathematical next steps.
7. Cite `evidence_refs` for any LKB-supported dependency used in a proof step.
8. Return a contract-allowed artifact JSON. The host persists the response at `expected_output_path` before Controller collect.

## Minimum Real Proof Attempt

Unless a safety boundary is hit, the output should be a `proof_attempt` rather
than a fallback artifact. It may have `status=partial` or `status=blocked`, but
it must contain mathematical content:

- A proof plan distilled into ordered proof steps.
- The strongest claims that seem derivable from the route assumptions.
- The precise lemmas, definitions, absoluteness facts, model constructions, or
  counterexample checks needed next.
- A short diagnostic explaining why the attempt is not yet certified.

Fallback is allowed only when the worker cannot safely read the assigned inputs,
the role contract prevents a proof attempt, or writing a real artifact would
violate source/proof/privacy policy.

## Output Discipline

- Draft-First Output Rule: after reading the spawn request and minimum relevant ledger slice, first construct a contract-valid partial or blocked `proof_attempt`. It must already contain at least one proof step, required lemmas, and failure diagnostics. Continue proof search only after this draft exists, and refine the same artifact before returning it. Return pure JSON with no markdown or commentary; the host owns persistence to `expected_output_path`. Use a provided direct fallback only for safety, contract, or input-access blockers.
- Use `provenance_label=original reasoning` for new derivation steps unless they directly cite accepted LKB evidence.
- Return `objection` for mathematical blockers or route defects.
- Return `lkb_feedback_request` for metadata-only LKB problems.
- Do not issue route verdicts; Referee owns verdicts.
- Do not mutate the ledger directly. The Controller appends validated artifacts.

## Boundaries

- Do not invent source support or claim external verification.
- Do not include source/proof text from LKB or private files.
- Do not ingest, promote, parse PDFs, OCR, or use external APIs.
- Do not schedule other workers or create routes.
