#!/usr/bin/env python3
"""Run a UniLab v2.0 research campaign loop."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.campaign import CampaignConfig, CampaignRunner, run_research_campaign
from unilab.execution import CodexCliSubagentExecutor, WorkerExecutionMode
from unilab.starter import default_campaign_out_dir, load_campaign_view, render_campaign_view
from unilab.validation import UniLabValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a private/local UniLab v2.0 research campaign.")
    parser.add_argument("--proposition", help="Inline proposition statement for a new campaign.")
    parser.add_argument("--proposition-file", help="JSON proposition file with title, statement, domain, and metadata.")
    parser.add_argument("--title", help="Optional title for --proposition.")
    parser.add_argument("--domain", default="unknown", help="Optional domain label for --proposition.")
    parser.add_argument("--assumption", action="append", default=[], help="Repeatable assumption for --proposition.")
    parser.add_argument("--keyword", action="append", default=[], help="Repeatable keyword for --proposition.")
    parser.add_argument("--lkb-root", help="Staged/local-private LKB context root.")
    parser.add_argument("--out", help="Local/private campaign output directory for a new campaign. Defaults to the system temporary directory.")
    parser.add_argument("--resume", help="Existing local/private campaign output directory.")
    parser.add_argument("--start", action="store_true", help="Start a new campaign and run until stop/awaiting output.")
    parser.add_argument("--step", action="store_true", help="Run one campaign scheduling/execution step.")
    parser.add_argument("--collect", action="store_true", help="Collect the current awaited worker output and continue.")
    parser.add_argument(
        "--worker-execution-mode",
        choices=[str(mode) for mode in WorkerExecutionMode],
        default=str(WorkerExecutionMode.HANDOFF),
        help="Use handoff for external workers, spawned_subagent for host execution, or local_fallback for synthetic smoke runs.",
    )
    parser.add_argument(
        "--autonomous-host",
        action="store_true",
        help="Run spawned_subagent workers automatically through the installed Codex CLI until terminal.",
    )
    parser.add_argument(
        "--codex-worker-timeout",
        type=float,
        default=180.0,
        help="Maximum seconds for each autonomous Codex worker attempt.",
    )
    parser.add_argument(
        "--codex-worker-replacements",
        type=int,
        default=1,
        help="Replacement attempts after an autonomous Codex worker timeout or invalid response.",
    )
    parser.add_argument("--max-rounds", type=int, default=5, help="Maximum campaign rounds.")
    parser.add_argument("--max-tasks", type=int, default=20, help="Maximum controller-scheduled worker tasks.")
    parser.add_argument(
        "--enable-literature-search",
        action="store_true",
        help="Add the metadata-safe literature_search_worker to new campaign task graphs.",
    )
    parser.add_argument(
        "--literature-backend",
        choices=["local_fallback", "arxiv", "openalex"],
        default="local_fallback",
        help="Metadata backend used by local fallback literature_search_worker.",
    )
    parser.add_argument(
        "--literature-max-results",
        type=int,
        default=5,
        help="Maximum external metadata candidates for literature search.",
    )
    parser.add_argument(
        "--literature-secrets-path",
        help="Optional dotenv-style secret/config file for literature metadata backends.",
    )
    parser.add_argument("--overwrite", action="store_true", help="Replace an existing non-empty output directory.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable campaign result.")
    parser.add_argument("--view", action="store_true", help="Print the Starter-rendered campaign result view.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.max_rounds < 1:
        parser.error("--max-rounds must be at least 1")
    if args.max_tasks < 1:
        parser.error("--max-tasks must be at least 1")
    if args.literature_max_results < 1:
        parser.error("--literature-max-results must be at least 1")
    if args.codex_worker_timeout <= 0:
        parser.error("--codex-worker-timeout must be positive")
    if args.codex_worker_replacements < 0:
        parser.error("--codex-worker-replacements must be non-negative")
    if args.resume and args.out:
        parser.error("--resume and --out are mutually exclusive")
    if args.proposition and args.proposition_file:
        parser.error("--proposition and --proposition-file are mutually exclusive")
    if args.resume and (args.proposition or args.proposition_file):
        parser.error("--proposition and --proposition-file only apply to new campaigns")
    out_dir = None
    if not args.resume:
        seed = args.title or args.proposition or args.proposition_file or args.lkb_root or "campaign"
        out_dir = Path(args.out) if args.out else default_campaign_out_dir(seed)
    mode = WorkerExecutionMode(args.worker_execution_mode)
    if args.autonomous_host and mode != WorkerExecutionMode.SPAWNED_SUBAGENT:
        parser.error("--autonomous-host requires --worker-execution-mode spawned_subagent")
    spawned_executor = None
    if args.autonomous_host:
        spawned_executor = CodexCliSubagentExecutor(
            repo_root=ROOT,
            timeout_seconds=args.codex_worker_timeout,
            max_replacements=args.codex_worker_replacements,
        )
    try:
        if args.resume:
            runner = CampaignRunner(
                CampaignConfig(
                    out_dir=Path(args.resume),
                    lkb_root=Path(args.lkb_root) if args.lkb_root else None,
                    max_rounds=args.max_rounds,
                    max_tasks=args.max_tasks,
                    worker_execution_mode=mode,
                    literature_search_enabled=args.enable_literature_search,
                    literature_backend=args.literature_backend,
                    literature_max_results=args.literature_max_results,
                    literature_secrets_path=Path(args.literature_secrets_path) if args.literature_secrets_path else None,
                    spawned_subagent_executor=spawned_executor,
                )
            )
            if args.collect:
                result = runner.collect()
            elif args.step:
                result = runner.step()
            else:
                result = (
                    runner.run_until_stop()
                    if args.autonomous_host or mode == WorkerExecutionMode.LOCAL_FALLBACK
                    else runner.step()
                )
        else:
            result = run_research_campaign(
                proposition_file=Path(args.proposition_file) if args.proposition_file else None,
                proposition_text=args.proposition or "",
                proposition_title=args.title or "",
                proposition_domain=args.domain,
                proposition_assumptions=args.assumption,
                proposition_keywords=args.keyword,
                lkb_root=Path(args.lkb_root) if args.lkb_root else None,
                out_dir=out_dir if out_dir is not None else Path(args.out),
                max_rounds=args.max_rounds,
                max_tasks=args.max_tasks,
                overwrite=args.overwrite,
                worker_execution_mode=mode,
                literature_search_enabled=args.enable_literature_search,
                literature_backend=args.literature_backend,
                literature_max_results=args.literature_max_results,
                literature_secrets_path=Path(args.literature_secrets_path) if args.literature_secrets_path else None,
                spawned_subagent_executor=spawned_executor,
            )
    except (FileExistsError, UniLabValidationError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif args.view:
        print(render_campaign_view(load_campaign_view(Path(result["out_dir"]), campaign_result=result)))
    else:
        view = load_campaign_view(Path(result["out_dir"]), campaign_result=result)
        action = view.next_recommended_action
        print(f"UniLab research campaign: {result['outcome']}")
        print(f"Target: {view.target_title or result['proposition']['title']}")
        print(f"Rounds: {result['round_count']}")
        print(f"Tasks: {result['task_count']}")
        print(f"Worker execution mode: {result['worker_execution_mode']}")
        print(f"Literature search enabled: {result['literature_search_enabled']}")
        print(f"Literature backend: {result['literature_backend']}")
        print(f"Run status: {result['run_status']}")
        if result.get("awaiting_task_id"):
            print(f"Awaiting task: {result['awaiting_task_id']}")
        print(f"Next worker: {action.get('worker_type', 'unknown')}")
        print(f"Next action: {action.get('action', '')}")
        print(f"Safe to continue: {str(view.safe_to_continue).lower()}")
        print(f"Out dir: {result['out_dir']}")
        print(f"Report: {result['report_path']}")
        print(f"Ledger: {result['ledger_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
