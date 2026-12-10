"""Validation and path safety for the AP-3 scaffold."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any




FORBIDDEN_PATH_PARTS = {
    "private" + "-vault",
    "source" + "-vault",
    "research-diary",
    "manuscript",
}

FORBIDDEN_TRUE_KEYS = {
    "checked_against_source",
    "final_verified_proof",
    "final_verified_proof_claimed",
    "source_checked",
}

FORBIDDEN_RAW_SOURCE_KEYS = {
    "raw_source_text",
    "ocr_text",
    "pdf_text",
    "book_text",
    "paper_text",
}


class ValidationError(ValueError):
    """Raised when AP-3 state or packet validation fails."""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def as_repo_relative(path: str | Path) -> str:
    candidate = Path(path)
    if candidate.is_absolute():
        raise ValidationError(f"absolute paths are not allowed: {path}")
    normalized = Path(candidate)
    if any(part == ".." for part in normalized.parts):
        raise ValidationError(f"path must stay inside repository: {path}")
    text = normalized.as_posix()
    if text.startswith("../") or "/../" in text or text == "..":
        raise ValidationError(f"path must stay inside repository: {path}")
    lower = text.lower()
    for forbidden in FORBIDDEN_PATH_PARTS:
        if forbidden in lower:
            raise ValidationError(f"forbidden path component in {path!s}: {forbidden}")
    return text


def validate_string_safety(value: str) -> None:
    lower = value.lower()
    windows_path = re.search(r'(^|[\s"\'(\[{])(?:[a-z]:[\\/])', lower)
    if "/users/" in lower or lower.startswith("/home/") or windows_path:
        raise ValidationError("absolute local/private path found in string field")
    for forbidden in {"private" + "-vault", "source" + "-vault"}:
        if forbidden in lower:
            raise ValidationError(f"forbidden private path marker found: {forbidden}")


def walk_values(value: Any) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []

    def visit(item: Any, key_path: str) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                child_key = f"{key_path}.{key}" if key_path else str(key)
                found.append((child_key, child))
                visit(child, child_key)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, f"{key_path}[{index}]")

    visit(value, "")
    return found


def validate_no_forbidden_claims(data: dict[str, Any]) -> None:
    for key_path, value in walk_values(data):
        key = key_path.split(".")[-1].split("[")[0]
        if key in FORBIDDEN_RAW_SOURCE_KEYS:
            raise ValidationError(f"raw source text field is not allowed: {key_path}")
        if key in FORBIDDEN_TRUE_KEYS and value is True:
            raise ValidationError(f"forbidden true claim in {key_path}")
        if isinstance(value, str):
            validate_string_safety(value)
