#!/usr/bin/env python3
"""Initialize a UniLab append-only proof ledger."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.ledger import ProofLedger
from unilab.schema import ActorType, Artifact, ArtifactType, make_id


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Initialize a UniLab proof ledger.")
    parser.add_argument("--proposition", required=True, help="Target proposition or proof-exploration question.")
    parser.add_argument("--output", required=True, help="Ledger JSON path under the AP workspace.")
    parser.add_argument("--proposition-id", default="", help="Optional stable proposition id.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite an existing ledger file.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    output = Path(args.output)
    if output.exists() and not args.overwrite:
        raise SystemExit(f"ledger already exists; pass --overwrite: {output}")

    proposition_id = args.proposition_id or make_id("prop-")
    ledger = ProofLedger()
    ledger.append(
        Artifact(
            artifact_id=proposition_id,
            artifact_type=ArtifactType.PROPOSITION,
            created_by=ActorType.SYSTEM,
            payload={
                "proposition_id": proposition_id,
                "statement": args.proposition,
                "status": "open",
                "architecture": "UniLab",
            },
        )
    )
    ledger.write_json(output)
    print(f"Wrote UniLab ledger: {output}")
    print(f"Proposition id: {proposition_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
