---
name: unilab-definition-auditor
description: Use when executing a UniLab `definition_assumption_auditor` task from a Codex spawn request to check definitions, assumptions, scope, parameters, and quantifiers before proof work and return contract-valid objections or assumption modifications.
---

# UniLab Definition Auditor

Audit the assigned proposition or route for definition and assumption blockers.

## Workflow

1. Read the spawn request, task artifact, role_contract, target proposition, assigned route, and input_refs.
2. Check definitions, domains, quantifiers, parameters, hidden assumptions, and scope.
3. Decide whether proof work can proceed or whether the route needs clarification.
4. Return contract-allowed artifact JSON at `expected_output_path`.

## Output Discipline

- Draft-First Output Rule: construct a real `objection` or `assumption_modification` before extended analysis, naming the definitions, domains, quantifiers, parameters, hidden assumptions, and scope conditions checked.
- A completed audit that finds no blocker must still record what was checked and why proof work may proceed.
- Do not copy `fallback_output_artifacts`; the host owns execution fallback.
- Return `objection` for gaps that need review or block proof work.
- Return `assumption_modification` for proposed add/weaken/remove/clarify changes.
- Keep assumption modifications conjectural until Strategy/Referee workflow accepts them.
- Do not create route_status or verdict artifacts.
- Do not mutate the ledger directly.

## Boundaries

- Do not solve the whole proof unless needed to diagnose a definition gap.
- Do not inspect or copy raw source text.
- Do not ingest, promote, parse PDFs, OCR, or use external APIs.
- Do not schedule other workers.
