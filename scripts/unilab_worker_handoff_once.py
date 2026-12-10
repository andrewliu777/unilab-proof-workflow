#!/usr/bin/env python3
"""Prepare or collect one bounded UniLab worker handoff."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unilab.controller import append_scheduled_worker_outputs, build_worker_handoff
from unilab.ledger import ProofLedger
from unilab.validation import UniLabValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate one scheduled UniLab worker handoff and optionally collect its output."
    )
    parser.add_argument("--ledger", required=True, help="Existing UniLab ledger JSON path.")
    parser.add_argument("--spawn-request", required=True, help="Scheduled spawn request JSON path.")
    parser.add_argument(
        "--instructions",
        default="",
        help="Bounded worker instructions path. Defaults to the schedule_next package path.",
    )
    parser.add_argument("--collect", action="store_true", help="Collect expected output through Controller validation.")
    parser.add_argument("--status", default="completed", choices=["completed", "failed"], help="Final task status.")
    parser.add_argument("--task-status-id", default="", help="Optional stable task_status id when collecting.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable handoff result.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    ledger_path = Path(args.ledger)
    spawn_request_path = Path(args.spawn_request)
    try:
        ledger = ProofLedger.read_json(ledger_path)
        spawn_request = _load_json_object(spawn_request_path, "spawn request")
        task_id = str(spawn_request.get("task_id") or "")
        instructions_path = Path(args.instructions) if args.instructions else _infer_instructions_path(
            spawn_request_path=spawn_request_path,
            task_id=task_id,
        )
        handoff = build_worker_handoff(
            ledger=ledger,
            spawn_request=spawn_request,
            spawn_request_path=str(spawn_request_path),
            instructions_path=str(instructions_path),
        )
        _require_existing_file(instructions_path, "worker instructions")
        _require_existing_file(ROOT / handoff["skill_ref"], "worker skill")
        output_path = Path(handoff["expected_output_path"])
        result = {
            **handoff,
            "ledger_path": str(ledger_path),
            "instructions_exists": instructions_path.exists(),
            "skill_exists": (ROOT / handoff["skill_ref"]).exists(),
            "expected_output_exists": output_path.exists(),
            "collection_command": _collection_command(
                ledger_path=ledger_path,
                spawn_request_path=spawn_request_path,
            ),
        }
        if args.collect:
            _require_existing_file(output_path, "worker output")
            output_artifacts = _load_json_artifacts(output_path)
            append_result = append_scheduled_worker_outputs(
                ledger=ledger,
                spawn_request=spawn_request,
                output_artifacts=output_artifacts,
                task_status_id=args.task_status_id or None,
                status=args.status,
            )
            ledger.write_json(ledger_path)
            result.update(
                {
                    "collected": True,
                    "output_artifact_ids": [
                        artifact["artifact_id"] for artifact in append_result["output_artifacts"]
                    ],
                    "output_artifact_types": [
                        artifact["artifact_type"] for artifact in append_result["output_artifacts"]
                    ],
                    "task_status_id": append_result["task_status"]["artifact_id"],
                    "task_status": append_result["task_status"]["payload"]["status"],
                }
            )
        else:
            result["collected"] = False
    except (UniLabValidationError, json.JSONDecodeError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"UniLab worker handoff ready: {result['task_id']}")
        print(f"Worker type: {result['worker_type']}")
        print(f"Skill: {result['skill_ref']}")
        print(f"Instructions: {result['instructions_path']}")
        print(f"Expected output: {result['expected_output_path']}")
        if result["collected"]:
            print(f"Collected output artifact(s): {', '.join(result['output_artifact_ids'])}")
        else:
            print(f"Collect after worker output: {result['collection_command']}")
    return 0


def _load_json_object(path: Path, label: str) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UniLabValidationError(f"{label} JSON must be an object: {path}")
    return data


def _load_json_artifacts(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        return data
    raise UniLabValidationError(f"worker output JSON must be an object or non-empty object array: {path}")


def _infer_instructions_path(*, spawn_request_path: Path, task_id: str) -> Path:
    if not task_id:
        raise UniLabValidationError("spawn request missing task_id")
    return spawn_request_path.parent.parent / "worker-tasks" / task_id / "instructions.md"


def _require_existing_file(path: Path, label: str) -> None:
    if not path.is_file():
        raise UniLabValidationError(f"{label} file does not exist: {path}")


def _collection_command(*, ledger_path: Path, spawn_request_path: Path) -> str:
    return (
        "python3 scripts/unilab_worker_handoff_once.py "
        f"--ledger {shlex.quote(str(ledger_path))} --spawn-request {shlex.quote(str(spawn_request_path))} --collect"
    )


if __name__ == "__main__":
    raise SystemExit(main())
