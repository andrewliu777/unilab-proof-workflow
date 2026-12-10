"""Small serialization helpers for the retrieval interface."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4


def make_id(prefix: str) -> str:
    return f"{prefix}{uuid4().hex[:12]}"


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
