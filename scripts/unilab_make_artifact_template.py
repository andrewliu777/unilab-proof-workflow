#!/usr/bin/env python3
"""Create a UniLab artifact output template."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.schema import ArtifactType
from unilab.templates import build_artifact_template

SUPPORTED_TYPES = [
    ArtifactType.ROUTE,
    ArtifactType.TASK_GRAPH,
    ArtifactType.PROOF_ATTEMPT,
    ArtifactType.COUNTEREXAMPLE,
    ArtifactType.OBJECTION,
    ArtifactType.ASSUMPTION_MODIFICATION,
    ArtifactType.VERDICT,
    ArtifactType.LKB_FEEDBACK_REQUEST,
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a UniLab artifact output template.")
    parser.add_argument("--artifact-type", required=True, choices=[str(item) for item in SUPPORTED_TYPES])
    parser.add_argument("--out", required=True, help="Output JSON path.")
    parser.add_argument("--artifact-id", default="", help="Optional stable artifact id.")
    parser.add_argument("--route-id", default="", help="Route id for route-scoped artifacts.")
    parser.add_argument("--proposition-id", default="", help="Proposition id for route templates.")
    parser.add_argument("--target-claim-id", default="", help="Target claim id for proof/counterexample/modification.")
    parser.add_argument("--target-type", default="route", help="Target type for objections/verdicts.")
    parser.add_argument("--target-id", default="", help="Target id for objections/verdicts.")
    parser.add_argument("--author", default="worker", help="Worker/referee author label.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    output = Path(args.out)
    artifact = build_artifact_template(
        artifact_type=args.artifact_type,
        route_id=args.route_id,
        proposition_id=args.proposition_id,
        target_claim_id=args.target_claim_id,
        target_type=args.target_type,
        target_id=args.target_id,
        author=args.author,
        artifact_id=args.artifact_id or None,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
