---
name: unilab-run-campaign
description: Use when the user asks Codex to start, continue, or autonomously run a UniLab research campaign with real spawned subagents until the campaign reaches a terminal state or a policy blocker.
---

# Run UniLab Campaign

Operate the existing campaign as the Codex host supervisor. Do not replace the
Controller, interpret worker results on its behalf, or add another runner.

## Workflow

1. Run `scripts/unilab_run_research_campaign.py` once with
   `--worker-execution-mode spawned_subagent` and the user-supplied proposition,
   LKB root, output directory, and budgets. Do not add a second runner script.
2. If the result is `run_status=awaiting_worker_output`, read only
   `host_supervisor_plan.spawn_request_path` and, when useful,
   `host_supervisor_plan.worker_instructions_path`.
3. Spawn exactly one worker for that request. Tell it to return contract-valid
   JSON as its entire final response and enforce the plan's output rule. When
   `host_supervisor_plan.draft_first=true`, require a real partial draft before
   extended analysis and do not ask the worker to default to fallback.
   Otherwise use a direct fallback when successful output is not available in
   the bounded pass.
4. Wait at most `host_supervisor_plan.first_output_timeout_seconds`. If the
   worker has not completed, interrupt once using
   `host_supervisor_plan.interrupt_message`.
5. Wait at most `host_supervisor_plan.final_output_timeout_seconds`, then close
   the worker in all cases. If it completed with pure artifact JSON, the host
   writes that response verbatim to `host_supervisor_plan.expected_output_path`.
   If no artifact response exists and `host_supervisor_plan.max_replacements`
   is positive, spawn one replacement using
   `host_supervisor_plan.replacement_message`; otherwise stop with a host
   execution failure.
6. Run `host_supervisor_plan.collect_command`. This sends the host-persisted
   response through Controller, RoleContract validation, and spawned-output
   schema repair before scheduling the next ready task.
7. Repeat the host loop only until `run_status=terminal`.

The CLI `--autonomous-host` path is a best-effort smoke/runtime path using the
installed Codex CLI. In managed Codex app sandboxes it may fall back because
the CLI cannot write its app state database. Treat `failure_kind=codex_state_readonly`
as infrastructure failure, not mathematical worker failure.

## Host Rules

- Use the existing campaign CLI only. Do not create another orchestration script.
- The campaign and Controller choose the next worker; the host does not.
- First Output Rule: each spawned worker must return a collectable,
  contract-valid JSON artifact; the host, not the worker, owns persistence to
  `expected_output_path`.
- Do not read or summarize proof/source text in the host loop.
- Never append the ledger directly.
- Never run workers concurrently until task-graph parallel scheduling is
  explicitly supported.
- Always close completed, failed, or timed-out subagents before spawning the
  next worker.
- Keep outputs under the local/private campaign directory.
- Trust `host_supervisor_plan.schema_repair_on_spawned_collect`; do not repair
  worker JSON manually in the host loop.
- Report the final campaign outcome, worker roles, fallback count, report path,
  and next recommended action.
