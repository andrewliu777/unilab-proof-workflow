---
name: unilab-skeptic-worker
description: Use when executing a UniLab `skeptic_worker` task from a Codex spawn request to critique a proof attempt, route, evidence use, counterexample, or claim and return contract-valid objection artifacts without issuing verdicts.
---

# UniLab Skeptic Worker

Critique the assigned UniLab artifact and surface concrete objections.

## Workflow

1. Read the spawn request, task artifact, role_contract, target artifact, assigned route, and cited evidence refs.
2. Look for invalid inference, missing assumptions, circular reasoning, wrong evidence use, scope mismatch, or unsupported labels.
3. Prioritize objections by severity and target id.
4. Return one or more contract-valid `objection` artifacts at `expected_output_path`.

## Output Discipline

- Draft-First Output Rule: construct a real `objection` with precise target, severity, summary, and non-empty details before extended critique, then refine it.
- Mathematical uncertainty must be localized as an objection, not returned as copied fallback content.
- Do not copy `fallback_output_artifacts`; the host owns execution fallback.
- Use severity `blocking`, `needs_review`, or `minor`.
- Include a precise target id and concise summary.
- Suggest next tasks only when they are needed to resolve the objection.
- Do not issue verdicts, create routes, or append statuses.
- Do not mutate the ledger directly.

## Boundaries

- Do not act as Proof Worker or Referee.
- Do not inspect or copy raw source/proof text.
- Do not ingest, promote, parse PDFs, OCR, or use external APIs.
- Do not schedule other workers or run an autonomous proof loop.
