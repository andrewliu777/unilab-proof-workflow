#!/usr/bin/env python3
"""Append a validated artifact to a UniLab proof ledger."""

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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Append a UniLab artifact JSON object to a proof ledger.")
    parser.add_argument("--ledger", required=True, help="Existing UniLab ledger JSON path.")
    parser.add_argument("--artifact-json", required=True, help="Path to one artifact JSON object.")
    return parser


def read_artifact(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UniLabValidationError(f"artifact JSON must be an object: {path}")
    return data


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    artifact_path = Path(args.artifact_json)

    ledger = ProofLedger.read_json(ledger_path)
    row = ledger.append(read_artifact(artifact_path))
    ledger.write_json(ledger_path)

    print(f"Appended artifact: {row['artifact_id']}")
    print(f"Artifact type: {row['artifact_type']}")
    print(f"Ledger artifacts: {len(ledger.artifacts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
