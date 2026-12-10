#!/usr/bin/env python3
"""Create a UniLab Codex subagent spawn request from a pending task."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.ledger import ProofLedger
from unilab.validation import UniLabValidationError
from unilab.workers import build_worker_spawn_request, find_task_artifact


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a UniLab Codex subagent spawn request.")
    parser.add_argument("--ledger", required=True, help="UniLab ledger JSON path.")
    parser.add_argument("--out", required=True, help="Output spawn request JSON path.")
    parser.add_argument("--expected-output-path", required=True, help="Where the worker should write returned artifact JSON.")
    parser.add_argument("--task-id", default="", help="Optional pending task id. Defaults to first pending task.")
    parser.add_argument("--spawn-id", default="", help="Optional stable spawn id.")
    parser.add_argument("--task-artifact-ref", default="", help="Optional task artifact path/ref for request metadata.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    output_path = Path(args.out)
    try:
        ledger = ProofLedger.read_json(ledger_path)
        task = find_task_artifact(ledger.to_dict(), task_id=args.task_id or None)
        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref=str(ledger_path),
            expected_output_path=args.expected_output_path,
            task_artifact_ref=args.task_artifact_ref or None,
            spawn_id=args.spawn_id or None,
        )
    except UniLabValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(request, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
