---
name: unilab-counterexample-worker
description: Use when executing a UniLab `counterexample_worker` task from a Codex spawn request to search for counterexamples to an assigned claim or route assumptions and return contract-valid counterexample, evidence, or objection artifacts.
---

# UniLab Counterexample Worker

Search for counterexamples within the assigned UniLab task scope.

## Workflow

1. Read the spawn request, task artifact, role_contract, target proposition, assigned route, and allowed input_refs.
2. Identify the exact claim, assumptions, domain, and quantifiers to test.
3. Try constructive examples, boundary cases, small finite models, or executable checks when allowed by the task.
4. Return a contract-allowed artifact JSON at `expected_output_path`.

## Output Discipline

- Draft-First Output Rule: construct a real `counterexample` search artifact before extended analysis, then refine it.
- A negative search must include `search_strategy`, boundary or obstruction classes tested, and `failed_attempts`; it is not an execution fallback.
- Do not copy `fallback_output_artifacts`; the host owns execution fallback.
- Return `counterexample` with status `candidate`, `verified`, `blocked`, or `failed`.
- Return `evidence` only for contract-valid supporting metadata or executable-result evidence.
- Return `objection` for assumption/domain defects that prevent a clean counterexample.
- Do not issue verdicts; Referee adjudicates counterexamples.
- Do not mutate the ledger directly.

## Boundaries

- Do not claim formal verification without a checker run.
- Do not include source/proof text or private file content.
- Do not ingest, promote, parse PDFs, OCR, or use external APIs.
- Do not schedule other workers.
