#!/usr/bin/env python3
"""Create a UniLab task artifact template."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.templates import WorkerType, build_task_template


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a UniLab task artifact template.")
    parser.add_argument("--route-id", required=True, help="Route id for the task.")
    parser.add_argument("--worker-type", required=True, choices=[str(worker) for worker in WorkerType])
    parser.add_argument("--objective", required=True, help="Task objective.")
    parser.add_argument("--out", required=True, help="Output JSON path.")
    parser.add_argument("--owner", default="", help="Optional single task owner. Defaults to worker type.")
    parser.add_argument("--task-id", default="", help="Optional stable task id.")
    parser.add_argument("--task-graph-id", default="", help="Optional task graph id.")
    parser.add_argument("--depends-on", action="append", default=[], help="Dependency task id. Repeatable.")
    parser.add_argument("--input-ref", action="append", default=[], help="Input artifact ref. Repeatable.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    output = Path(args.out)
    artifact = build_task_template(
        route_id=args.route_id,
        worker_type=args.worker_type,
        objective=args.objective,
        owner=args.owner or None,
        task_graph_id=args.task_graph_id or None,
        depends_on=args.depends_on,
        input_refs=args.input_ref,
        task_id=args.task_id or None,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
