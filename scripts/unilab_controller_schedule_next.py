#!/usr/bin/env python3
"""Schedule the next pending UniLab task through the Controller path."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.controller import schedule_pending_task
from unilab.ledger import ProofLedger
from unilab.validation import UniLabValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Schedule a pending UniLab task and write a spawn request.")
    parser.add_argument("--ledger", required=True, help="Existing UniLab ledger JSON path.")
    parser.add_argument("--out-dir", required=True, help="Local/private controller output directory.")
    parser.add_argument("--task-id", default="", help="Optional pending task id. Defaults to first pending task.")
    parser.add_argument("--spawn-id", default="", help="Optional stable spawn id.")
    parser.add_argument("--task-status-id", default="", help="Optional stable running task_status id.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable scheduling result.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    out_dir = Path(args.out_dir)
    try:
        ledger = ProofLedger.read_json(ledger_path)
        result = schedule_pending_task(
            ledger=ledger,
            ledger_path=ledger_path,
            out_dir=out_dir,
            task_id=args.task_id or None,
            spawn_id=args.spawn_id or None,
            task_status_id=args.task_status_id or None,
        )
    except UniLabValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    _write_json(Path(result["task_artifact_path"]), result["task"])
    _write_json(Path(result["spawn_request_path"]), result["spawn_request"])
    _write_text(Path(result["instructions_path"]), result["worker_instructions"])
    ledger.write_json(ledger_path)

    output = {
        "ledger_path": str(ledger_path),
        "task_id": result["spawn_request"]["task_id"],
        "worker_type": result["spawn_request"]["worker_type"],
        "skill_ref": result["spawn_request"]["skill_ref"],
        "task_status_id": result["task_status"]["artifact_id"],
        "spawn_request_path": result["spawn_request_path"],
        "instructions_path": result["instructions_path"],
        "expected_output_path": result["expected_output_path"],
        "role_contract": result["spawn_request"]["role_contract"],
    }
    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        print(f"Scheduled UniLab task: {output['task_id']}")
        print(f"Worker type: {output['worker_type']}")
        print(f"Spawn request: {output['spawn_request_path']}")
        print(f"Instructions: {output['instructions_path']}")
        print(f"Expected output: {output['expected_output_path']}")
        print(f"Ledger: {output['ledger_path']}")
    return 0


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
