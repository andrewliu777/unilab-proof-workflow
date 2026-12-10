#!/usr/bin/env python3
"""Print a concise UniLab proof ledger status summary."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.ledger import ProofLedger
from unilab.status import summarize_ledger


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Show UniLab proof ledger status.")
    parser.add_argument("--ledger", required=True, help="UniLab ledger JSON path.")
    parser.add_argument("--latest", type=int, default=5, help="Number of latest artifact ids to show.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON summary.")
    return parser


def _truncate(text: str, limit: int = 100) -> str:
    compact = " ".join(str(text).split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


def print_text_summary(path: Path, summary: dict) -> None:
    print("UniLab Ledger Status")
    print(f"Ledger: {path}")
    print(f"Architecture: {summary['architecture']}")
    print(f"Schema version: {summary['schema_version']}")
    print(f"Artifacts: {summary['total_artifacts']}")

    if summary["propositions"]:
        print("Propositions:")
        for proposition in summary["propositions"]:
            statement = _truncate(proposition.get("statement", ""))
            print(
                f"- {proposition.get('proposition_id')}: "
                f"{proposition.get('status')} - {statement}"
            )

    if summary["artifact_counts"]:
        print("Artifact counts:")
        for artifact_type, count in summary["artifact_counts"].items():
            print(f"- {artifact_type}: {count}")

    for label, statuses in (
        ("Route statuses", summary["route_statuses"]),
        ("Task statuses", summary["task_statuses"]),
        ("Verdict statuses", summary["verdict_statuses"]),
    ):
        if statuses:
            rendered = ", ".join(f"{status}={count}" for status, count in statuses.items())
            print(f"{label}: {rendered}")

    if summary["latest_artifacts"]:
        print("Latest artifacts:")
        for artifact in summary["latest_artifacts"]:
            print(
                f"- {artifact.get('artifact_id')} "
                f"({artifact.get('artifact_type')}, {artifact.get('created_by')})"
            )


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    ledger = ProofLedger.read_json(ledger_path)
    summary = summarize_ledger(ledger.to_dict(), latest_limit=args.latest)

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print_text_summary(ledger_path, summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
