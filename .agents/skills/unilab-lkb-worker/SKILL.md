---
name: unilab-lkb-worker
description: Use when executing a UniLab `lkb_retrieval_dereference_worker` task from a Codex spawn request to build metadata-only context-pack evidence, dereferenced LKB statement/proof evidence, or LKB feedback request artifacts under the UniLab ledger and role-contract rules.
---

# UniLab LKB Worker

Execute only the assigned UniLab LKB retrieval/dereference worker task.

## Workflow

1. Read the spawn request, task artifact, role_contract, and only the ledger artifacts allowed by `ledger_read_scope` and `input_refs`.
2. Use staged/local-private LKB context roots only when explicitly supplied by the task or existing local configuration.
3. Read `task_artifact.payload.local_context` for the explicitly supplied local root or context-pack path.
4. If `task_artifact.payload.retrieval_targets` is present, use those metadata-only targets as the retrieval objective. For `target_type=required_lemma`, search/dereference cards that could support the lemma statement without copying source/proof text.
5. Build metadata-only context packet and dereference artifacts when local data permits.
6. If local data is absent or insufficient, produce a new metadata-only `lkb_feedback_request` naming the exact missing path, key, pointer, lemma target, or metadata requirement.
7. Return only contract-allowed UniLab artifact JSON at `expected_output_path`.

## Output Discipline

- Draft-First Output Rule: construct a real evidence or `lkb_feedback_request` artifact before extended retrieval, then refine it. Missing evidence is a research result, not an execution fallback.
- Do not copy `fallback_output_artifacts`; the host owns fallback after timeout, invalid output, safety failure, or inaccessible assigned inputs.
- Return `evidence` artifacts for context-pack refs and dereferenced `lkb_statement` or `lkb_proof` refs.
- Return `lkb_feedback_request` when metadata, source keys, item ids, or context-pack structure are insufficient.
- Set feedback `metadata_only=true` and follow `task_artifact.payload.feedback_policy`.
- When `blocking_allowed=false`, feedback must be asynchronous/nonblocking with empty `blocks_task_ids` and `blocks_route_ids`; missing optional LKB context must not stop the proof route.
- Use `severity=blocking` only when `blocking_allowed=true` and the artifact names the exact task or route that cannot safely continue.
- Do not mutate the ledger directly. The Controller appends validated artifacts.

## Boundaries

- Do not ingest, promote, parse PDFs, OCR, or use external APIs.
- Do not modify LKB files or source-derived artifacts.
- Do not include raw source text, statement excerpts, proof excerpts, OCR text, private notes, or source payloads.
- Do not mark a context-pack ref as `LKB-supported`; only dereferenced `lkb_statement` and `lkb_proof` evidence may use that label.
- Do not schedule other workers.
