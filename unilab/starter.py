"""UniLab starter API.

This is a thin programmatic entrypoint over the campaign engine.  It starts or
loads campaigns and renders campaign-owned results.  It does not schedule
workers, choose next workers, or replace CampaignRunner/Controller/Strategy.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex
import tempfile
from typing import Any
from uuid import uuid4

from .campaign import run_research_campaign


@dataclass(frozen=True)
class CampaignRunView:
    out_dir: str
    outcome: str
    run_status: str
    target_title: str
    target_id: str
    report_path: str
    next_recommended_action: dict[str, str]
    evidence_count: int
    lkb_supported_ref_count: int
    proof_status: str
    proof_diagnostic_count: int
    verdict_status: str
    literature_search_count: int
    candidate_review_labels: list[str]
    worker_roles_used: list[str]
    safe_to_continue: bool


def start_campaign_from_text(
    *,
    text: str,
    out_dir: Path | None = None,
    title: str = "User proposition",
    proposition_id: str = "prop-starter",
    domain: str = "unknown",
    assumptions: list[str] | None = None,
    keywords: list[str] | None = None,
    enable_literature_search: bool = False,
    overwrite: bool = False,
    max_rounds: int = 5,
    max_tasks: int = 20,
) -> CampaignRunView:
    """Start an autonomous local campaign from proposition text."""

    out_dir = out_dir or default_campaign_out_dir(title or text)
    result = run_research_campaign(
        out_dir=out_dir,
        proposition_text=text,
        proposition_title=title,
        proposition_id=proposition_id,
        proposition_domain=domain,
        proposition_assumptions=assumptions or [],
        proposition_keywords=keywords or [],
        overwrite=overwrite,
        max_rounds=max_rounds,
        max_tasks=max_tasks,
        literature_search_enabled=enable_literature_search,
    )
    return load_campaign_view(Path(result["out_dir"]), campaign_result=result)


def start_campaign_from_lkb_root(
    *,
    lkb_root: Path,
    out_dir: Path | None = None,
    enable_literature_search: bool = True,
    overwrite: bool = False,
    max_rounds: int = 5,
    max_tasks: int = 20,
) -> CampaignRunView:
    """Start an autonomous local campaign from a staged/local-private LKB root."""

    out_dir = out_dir or default_campaign_out_dir(lkb_root.name or "lkb")
    result = run_research_campaign(
        lkb_root=lkb_root,
        out_dir=out_dir,
        overwrite=overwrite,
        max_rounds=max_rounds,
        max_tasks=max_tasks,
        literature_search_enabled=enable_literature_search,
    )
    return load_campaign_view(Path(result["out_dir"]), campaign_result=result)


def load_campaign_view(out_dir: Path, *, campaign_result: dict[str, Any] | None = None) -> CampaignRunView:
    """Load a campaign output directory into a read-only result view."""

    state = _read_json(out_dir / "campaign-state.json")
    evidence = _read_json(out_dir / "evidence.json")
    verdict = _read_json(out_dir / "verdict.json")
    literature = _read_json(out_dir / "literature-search.json")
    ledger = _read_json(out_dir / "ledger.json")
    result = campaign_result or _result_from_state(out_dir, state)
    latest_proof = _latest_artifact_payload(ledger, "proof_attempt")
    proposition = state.get("proposition", {}) if isinstance(state.get("proposition"), dict) else {}
    verdict_payload = _latest_payload(verdict, "verdicts")
    evidence_items = evidence.get("evidence", []) if isinstance(evidence.get("evidence"), list) else []

    return CampaignRunView(
        out_dir=str(out_dir),
        outcome=str(result.get("outcome") or state.get("outcome") or ""),
        run_status=str(result.get("run_status") or state.get("run_status") or ""),
        target_title=str(proposition.get("title") or ""),
        target_id=str(proposition.get("proposition_id") or ""),
        report_path=str(result.get("report_path") or out_dir / "campaign-report.md"),
        next_recommended_action={
            str(k): str(v)
            for k, v in (result.get("next_recommended_action") or {}).items()
        },
        evidence_count=len(evidence_items),
        lkb_supported_ref_count=sum(
            1
            for item in evidence_items
            if str(item.get("payload", {}).get("provenance_label") or "") == "LKB-supported"
        ),
        proof_status=str(latest_proof.get("status") or "none"),
        proof_diagnostic_count=len(latest_proof.get("failure_diagnostics", []))
        if isinstance(latest_proof.get("failure_diagnostics", []), list)
        else 0,
        verdict_status=str(verdict_payload.get("status") or "none"),
        literature_search_count=len(literature.get("literature_searches", []))
        if isinstance(literature.get("literature_searches", []), list)
        else 0,
        candidate_review_labels=_literature_review_labels(ledger),
        worker_roles_used=[
            str(item)
            for item in state.get("worker_roles_used", [])
            if str(item)
        ] if isinstance(state.get("worker_roles_used", []), list) else [],
        safe_to_continue=_safe_to_continue(result),
    )


def render_campaign_view(view: CampaignRunView) -> str:
    """Render a concise read-only view of campaign-owned results."""

    action = view.next_recommended_action
    lines = [
        "UniLab campaign complete.",
        f"Outcome: {view.outcome}",
        f"Target: {view.target_title or view.target_id}",
        f"Proof status: {view.proof_status}",
        f"Verdict: {view.verdict_status}",
        f"Evidence refs: {view.evidence_count} total, {view.lkb_supported_ref_count} LKB-supported",
        f"Proof diagnostics: {view.proof_diagnostic_count}",
        f"Literature searches: {view.literature_search_count}",
        f"Candidate review labels: {', '.join(view.candidate_review_labels) or 'none'}",
        f"Next worker: {action.get('worker_type', 'unknown')}",
        f"Next action: {action.get('action', '')}",
        f"Reason: {action.get('reason', '')}",
        f"Safe to continue: {str(view.safe_to_continue).lower()}",
        f"Report: {view.report_path}",
    ]
    return "\n".join(lines)


def render_next_action(view: CampaignRunView) -> str:
    """Render the campaign-owned next action without choosing a worker."""

    action = view.next_recommended_action
    command_hint = action.get("command_hint", "")
    if command_hint:
        command_hint = command_hint.replace("<run-dir>", shlex.quote(view.out_dir))
    lines = [
        f"Next worker: {action.get('worker_type', 'unknown')}",
        f"Action: {action.get('action', '')}",
        f"Reason: {action.get('reason', '')}",
    ]
    if command_hint:
        lines.append(f"Continuation command hint: {command_hint}")
    return "\n".join(lines)


def default_campaign_out_dir(seed: str = "campaign") -> Path:
    """Return a local/private default output directory for a new campaign."""

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = _slug(seed) or "campaign"
    return Path(tempfile.gettempdir()) / f"unilab-{slug}-{timestamp}-{uuid4().hex[:8]}"


def _slug(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9]+", "-", value.strip().lower()).strip("-")
    normalized = re.sub(r"-+", "-", normalized)
    return normalized[:48].strip("-")


def _safe_to_continue(result: dict[str, Any]) -> bool:
    status = str(result.get("run_status") or "")
    if status == "awaiting_worker_output":
        return bool(result.get("awaiting_task_id"))
    if status == "terminal":
        action = result.get("next_recommended_action", {})
        return bool(isinstance(action, dict) and action.get("worker_type") not in {"", "none"})
    return True


def _result_from_state(out_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    return {
        "outcome": state.get("outcome", ""),
        "run_status": state.get("run_status", ""),
        "report_path": str(out_dir / "campaign-report.md"),
        "next_recommended_action": {},
    }


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _latest_payload(container: dict[str, Any], key: str) -> dict[str, Any]:
    items = container.get(key, [])
    if not isinstance(items, list) or not items:
        return {}
    payload = items[-1].get("payload", {}) if isinstance(items[-1], dict) else {}
    return payload if isinstance(payload, dict) else {}


def _latest_artifact_payload(ledger: dict[str, Any], artifact_type: str) -> dict[str, Any]:
    artifacts = ledger.get("artifacts", [])
    if not isinstance(artifacts, list):
        return {}
    for artifact in reversed(artifacts):
        if not isinstance(artifact, dict):
            continue
        if str(artifact.get("artifact_type") or "") != artifact_type:
            continue
        payload = artifact.get("payload", {})
        return payload if isinstance(payload, dict) else {}
    return {}


def _literature_review_labels(ledger: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    artifacts = ledger.get("artifacts", [])
    if not isinstance(artifacts, list):
        return labels
    for artifact in artifacts:
        payload = artifact.get("payload", {}) if isinstance(artifact, dict) else {}
        if not isinstance(payload, dict):
            continue
        review = payload.get("literature_candidate_review")
        if not isinstance(review, dict):
            continue
        outcomes = review.get("candidate_outcomes", [])
        if not isinstance(outcomes, list):
            continue
        for outcome in outcomes:
            if isinstance(outcome, dict) and str(outcome.get("review_label") or ""):
                labels.append(str(outcome.get("review_label")))
    return sorted(set(labels))
