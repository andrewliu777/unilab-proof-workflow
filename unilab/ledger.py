"""Append-only UniLab proof ledger."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from .schema import Artifact, ArtifactType, to_plain
from .validation import UniLabValidationError, validate_artifact


class ProofLedger:
    """Small append-only state center for UniLab V1."""

    def __init__(self, artifacts: Iterable[dict[str, Any]] | None = None) -> None:
        self._artifacts: list[dict[str, Any]] = []
        self._ids: set[str] = set()
        for artifact in artifacts or []:
            self.append(artifact)

    @property
    def artifacts(self) -> list[dict[str, Any]]:
        return list(self._artifacts)

    def append(self, artifact: Artifact | dict[str, Any]) -> dict[str, Any]:
        row = artifact.to_dict() if isinstance(artifact, Artifact) else to_plain(artifact)
        validate_artifact(row)
        artifact_id = str(row["artifact_id"])
        if artifact_id in self._ids:
            raise UniLabValidationError(f"duplicate artifact_id: {artifact_id}")
        self._ids.add(artifact_id)
        self._artifacts.append(row)
        return row

    def by_type(self, artifact_type: ArtifactType | str) -> list[dict[str, Any]]:
        wanted = str(artifact_type)
        return [artifact for artifact in self._artifacts if artifact.get("artifact_type") == wanted]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "architecture": "UniLab",
            "state_model": "append-only proof ledger",
            "artifacts": self.artifacts,
        }

    def write_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")

    @classmethod
    def read_json(cls, path: Path) -> "ProofLedger":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise UniLabValidationError(f"ledger must be a JSON object: {path}")
        artifacts = data.get("artifacts", [])
        if not isinstance(artifacts, list):
            raise UniLabValidationError("ledger artifacts must be a list")
        return cls(artifact for artifact in artifacts if isinstance(artifact, dict))
