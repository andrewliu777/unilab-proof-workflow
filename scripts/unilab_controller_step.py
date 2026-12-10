#!/usr/bin/env python3
"""Run one bounded UniLab Controller step."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.controller import append_scheduled_worker_outputs, build_worker_handoff, schedule_pending_task
from unilab.ledger import ProofLedger
from unilab.projections import ProjectionBuilder
from unilab.validation import UniLabValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run one UniLab Controller step: collect a ready running task or schedule one pending task."
    )
    parser.add_argument("--ledger", required=True, help="Existing UniLab ledger JSON path.")
    parser.add_argument("--out-dir", required=True, help="Local/private controller output directory.")
    parser.add_argument("--task-id", default="", help="Optional pending task id when scheduling.")
    parser.add_argument("--spawn-id", default="", help="Optional stable spawn id when scheduling.")
    parser.add_argument("--task-status-id", default="", help="Optional stable task_status id.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable step result.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    out_dir = Path(args.out_dir)
    try:
        ledger = ProofLedger.read_json(ledger_path)
        result = run_controller_step(
            ledger=ledger,
            ledger_path=ledger_path,
            out_dir=out_dir,
            task_id=args.task_id or None,
            spawn_id=args.spawn_id or None,
            task_status_id=args.task_status_id or None,
        )
        ledger.write_json(ledger_path)
    except (UniLabValidationError, FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"UniLab Controller step: {result['action']}")
        if result["action"] == "scheduled":
            print(f"Task: {result['task_id']}")
            print(f"Worker: {result['worker_type']}")
            print(f"Instructions: {result['instructions_path']}")
            print(f"Expected output: {result['expected_output_path']}")
        elif result["action"] == "collected":
            print(f"Task: {result['task_id']}")
            print(f"Collected output artifact(s): {', '.join(result['output_artifact_ids'])}")
        else:
            print(result["message"])
    return 0


def run_controller_step(
    *,
    ledger: ProofLedger,
    ledger_path: Path,
    out_dir: Path,
    task_id: str | None = None,
    spawn_id: str | None = None,
    task_status_id: str | None = None,
) -> dict[str, Any]:
    collectable = _first_collectable_running_task(ledger.to_dict(), out_dir)
    if collectable is not None:
        return _collect_running_task(
            ledger=ledger,
            spawn_request_path=Path(collectable["spawn_request_path"]),
            task_status_id=task_status_id,
        )

    scheduled = schedule_pending_task(
        ledger=ledger,
        ledger_path=ledger_path,
        out_dir=out_dir,
        task_id=task_id,
        spawn_id=spawn_id,
        task_status_id=task_status_id,
    )
    _write_json(Path(scheduled["task_artifact_path"]), scheduled["task"])
    _write_json(Path(scheduled["spawn_request_path"]), scheduled["spawn_request"])
    _write_text(Path(scheduled["instructions_path"]), scheduled["worker_instructions"])
    handoff = build_worker_handoff(
        ledger=ledger,
        spawn_request=scheduled["spawn_request"],
        spawn_request_path=scheduled["spawn_request_path"],
        instructions_path=scheduled["instructions_path"],
    )
    handoff_path = Path(scheduled["instructions_path"]).with_name("handoff.json")
    _write_json(handoff_path, handoff)
    return {
        "action": "scheduled",
        "task_id": scheduled["spawn_request"]["task_id"],
        "worker_type": scheduled["spawn_request"]["worker_type"],
        "skill_ref": scheduled["spawn_request"]["skill_ref"],
        "task_status_id": scheduled["task_status"]["artifact_id"],
        "spawn_request_path": scheduled["spawn_request_path"],
        "instructions_path": scheduled["instructions_path"],
        "handoff_path": str(handoff_path),
        "expected_output_path": scheduled["expected_output_path"],
    }


def _first_collectable_running_task(ledger_data: dict[str, Any], out_dir: Path) -> dict[str, str] | None:
    for task in ProjectionBuilder().build(ledger_data).tasks:
        if task.get("status") != "running":
            continue
        for output_ref in task.get("output_refs", []):
            spawn_request_path = out_dir / str(output_ref)
            if not spawn_request_path.is_file():
                continue
            spawn_request = _load_json_object(spawn_request_path, "spawn request")
            expected_output_path = Path(str(spawn_request.get("expected_output_path") or ""))
            if expected_output_path.is_file():
                return {
                    "task_id": str(task.get("task_id") or ""),
                    "spawn_request_path": str(spawn_request_path),
                    "expected_output_path": str(expected_output_path),
                }
    return None


def _collect_running_task(
    *,
    ledger: ProofLedger,
    spawn_request_path: Path,
    task_status_id: str | None,
) -> dict[str, Any]:
    spawn_request = _load_json_object(spawn_request_path, "spawn request")
    expected_output_path = Path(str(spawn_request.get("expected_output_path") or ""))
    output_artifacts = _load_json_artifacts(expected_output_path)
    append_result = append_scheduled_worker_outputs(
        ledger=ledger,
        spawn_request=spawn_request,
        output_artifacts=output_artifacts,
        task_status_id=task_status_id,
    )
    return {
        "action": "collected",
        "task_id": str(spawn_request["task_id"]),
        "worker_type": str(spawn_request["worker_type"]),
        "spawn_request_path": str(spawn_request_path),
        "expected_output_path": str(expected_output_path),
        "output_artifact_ids": [artifact["artifact_id"] for artifact in append_result["output_artifacts"]],
        "output_artifact_types": [artifact["artifact_type"] for artifact in append_result["output_artifacts"]],
        "task_status_id": append_result["task_status"]["artifact_id"],
        "task_status": append_result["task_status"]["payload"]["status"],
    }


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UniLabValidationError(f"{label} JSON must be an object: {path}")
    return data


def _load_json_artifacts(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        return data
    raise UniLabValidationError(f"worker output JSON must be an object or non-empty object array: {path}")


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
