#!/usr/bin/env python3
"""Append a UniLab task status event to a proof ledger."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.ledger import ProofLedger
from unilab.schema import TaskStatus
from unilab.validation import UniLabValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Append a UniLab task_status artifact.")
    parser.add_argument("--ledger", required=True, help="Existing UniLab ledger JSON path.")
    parser.add_argument("--task-id", required=True, help="Task id to update.")
    parser.add_argument("--status", required=True, choices=["pending", "running", "completed", "failed", "cancelled"])
    parser.add_argument("--reason", default="", help="Reason for the status event.")
    parser.add_argument("--status-id", default="", help="Optional stable task_status artifact id.")
    parser.add_argument("--output-ref", action="append", default=[], help="Output artifact id/ref. Repeatable.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    try:
        ledger = ProofLedger.read_json(ledger_path)
        status = TaskStatus(
            task_id=args.task_id,
            status=args.status,
            reason=args.reason,
            output_refs=args.output_ref,
        )
        if args.status_id:
            status.status_id = args.status_id
        row = ledger.append(status.artifact())
        ledger.write_json(ledger_path)
    except UniLabValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"Appended task status: {row['artifact_id']}")
    print(f"Task id: {args.task_id}")
    print(f"Status: {args.status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
