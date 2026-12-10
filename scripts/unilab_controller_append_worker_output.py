#!/usr/bin/env python3
"""Append a worker output through the UniLab Controller contract path."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.controller import append_scheduled_worker_outputs, append_worker_outputs
from unilab.ledger import ProofLedger
from unilab.validation import UniLabValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate and append a UniLab worker output artifact.")
    parser.add_argument("--ledger", required=True, help="Existing UniLab ledger JSON path.")
    parser.add_argument("--task-id", default="", help="Task id that produced the worker output.")
    parser.add_argument(
        "--artifact-json",
        default="",
        help="Worker output artifact JSON path. Defaults to spawn_request.expected_output_path.",
    )
    parser.add_argument(
        "--spawn-request",
        default="",
        help="Scheduled spawn request JSON path; validates task, role contract, and expected output path.",
    )
    parser.add_argument("--status", default="completed", choices=["completed", "failed"], help="Final task status.")
    parser.add_argument("--task-status-id", default="", help="Optional stable task_status id.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable append result.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    spawn_request_path = Path(args.spawn_request) if args.spawn_request else None
    try:
        ledger = ProofLedger.read_json(ledger_path)
        spawn_request = _load_spawn_request(spawn_request_path) if spawn_request_path is not None else None
        task_id = _resolve_task_id(args.task_id, spawn_request)
        artifact_path = _resolve_artifact_path(args.artifact_json, spawn_request)
        output_artifacts = _load_json_artifacts(artifact_path)
        if spawn_request is None:
            result = append_worker_outputs(
                ledger=ledger,
                task_id=task_id,
                output_artifacts=output_artifacts,
                task_status_id=args.task_status_id or None,
                status=args.status,
            )
        else:
            result = append_scheduled_worker_outputs(
                ledger=ledger,
                spawn_request=spawn_request,
                output_artifacts=output_artifacts,
                task_status_id=args.task_status_id or None,
                status=args.status,
            )
    except (UniLabValidationError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    ledger.write_json(ledger_path)
    output = {
        "ledger_path": str(ledger_path),
        "task_id": task_id,
        "output_artifact_ids": [artifact["artifact_id"] for artifact in result["output_artifacts"]],
        "output_artifact_types": [artifact["artifact_type"] for artifact in result["output_artifacts"]],
        "task_status_id": result["task_status"]["artifact_id"],
        "task_status": result["task_status"]["payload"]["status"],
        "artifact_json_path": str(artifact_path),
    }
    if spawn_request_path is not None:
        output["spawn_request_path"] = str(spawn_request_path)
    if len(result["output_artifacts"]) == 1:
        output["output_artifact_id"] = result["output_artifacts"][0]["artifact_id"]
        output["output_artifact_type"] = result["output_artifacts"][0]["artifact_type"]
    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        print(f"Appended worker output(s): {', '.join(output['output_artifact_ids'])}")
        print(f"Artifact type(s): {', '.join(output['output_artifact_types'])}")
        print(f"Task status: {output['task_status']}")
        print(f"Ledger: {output['ledger_path']}")
    return 0


def _load_spawn_request(path: Path | None) -> dict | None:
    if path is None:
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UniLabValidationError(f"spawn request JSON must be an object: {path}")
    return data


def _resolve_task_id(task_id_arg: str, spawn_request: dict | None) -> str:
    task_id = task_id_arg.strip()
    if spawn_request is None:
        if not task_id:
            raise UniLabValidationError("--task-id is required unless --spawn-request is provided")
        return task_id
    spawn_task_id = str(spawn_request.get("task_id") or "").strip()
    if not spawn_task_id:
        raise UniLabValidationError("spawn request missing task_id")
    if task_id and task_id != spawn_task_id:
        raise UniLabValidationError("--task-id does not match spawn_request.task_id")
    return spawn_task_id


def _resolve_artifact_path(artifact_json_arg: str, spawn_request: dict | None) -> Path:
    if spawn_request is None:
        if not artifact_json_arg:
            raise UniLabValidationError("--artifact-json is required unless --spawn-request is provided")
        return Path(artifact_json_arg)
    expected = str(spawn_request.get("expected_output_path") or "").strip()
    if not expected:
        raise UniLabValidationError("spawn request missing expected_output_path")
    if artifact_json_arg and Path(artifact_json_arg) != Path(expected):
        raise UniLabValidationError("--artifact-json must match spawn_request.expected_output_path")
    return Path(expected)


def _load_json_artifacts(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        return data
    raise UniLabValidationError(f"artifact JSON must be an object or non-empty object array: {path}")


if __name__ == "__main__":
    raise SystemExit(main())
