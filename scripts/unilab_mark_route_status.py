#!/usr/bin/env python3
"""Append a UniLab route status event to a proof ledger."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.ledger import ProofLedger
from unilab.schema import RouteStatus
from unilab.validation import UniLabValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Append a UniLab route_status artifact.")
    parser.add_argument("--ledger", required=True, help="Existing UniLab ledger JSON path.")
    parser.add_argument("--route-id", required=True, help="Route id to update.")
    parser.add_argument("--status", required=True, choices=["proposed", "active", "succeeded", "failed", "blocked", "superseded"])
    parser.add_argument("--reason", default="", help="Reason for the status event.")
    parser.add_argument("--status-id", default="", help="Optional stable route_status artifact id.")
    parser.add_argument("--verdict-ref", action="append", default=[], help="Verdict artifact id/ref. Repeatable.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    try:
        ledger = ProofLedger.read_json(ledger_path)
        status = RouteStatus(
            route_id=args.route_id,
            status=args.status,
            reason=args.reason,
            verdict_refs=args.verdict_ref,
        )
        if args.status_id:
            status.status_id = args.status_id
        row = ledger.append(status.artifact())
        ledger.write_json(ledger_path)
    except UniLabValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"Appended route status: {row['artifact_id']}")
    print(f"Route id: {args.route_id}")
    print(f"Status: {args.status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
