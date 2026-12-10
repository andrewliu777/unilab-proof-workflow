"""Worker execution modes for UniLab research campaigns.

The campaign layer owns lifecycle and scheduling.  This module owns what
happens after the Controller has created a bounded worker handoff.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
import json
import os
from pathlib import Path
import re
import subprocess
from time import monotonic
from typing import Any

from .literature import (
    LiteratureBackendError,
    LiteratureSearchResult,
    build_literature_search_artifact,
    build_query_variants,
    evidence_refs_from_literature_search,
    load_literature_secrets,
    search_literature_metadata,
)
from .lkb import evidence_refs_from_context_pack_metadata
from .schema import (
    ActorType,
    Artifact,
    ArtifactType,
    EvidenceKind,
    EvidenceRef,
    ProvenanceLabel,
    Verdict,
)
from .templates import WorkerType, build_artifact_template
from .validation import UniLabValidationError
from .workers import build_spawn_agent_prompt


class WorkerExecutionMode(StrEnum):
    LOCAL_FALLBACK = "local_fallback"
    HANDOFF = "handoff"
    SPAWNED_SUBAGENT = "spawned_subagent"


class WorkerExecutionStatus(StrEnum):
    COMPLETED = "completed"
    AWAITING_WORKER_OUTPUT = "awaiting_worker_output"


class HostSubagentStatus(StrEnum):
    COMPLETED = "completed"
    TIMED_OUT = "timed_out"
    FAILED = "failed"


@dataclass(frozen=True)
class WorkerExecutionResult:
    status: WorkerExecutionStatus
    worker_execution_mode: WorkerExecutionMode
    output_artifacts: list[dict[str, Any]] = field(default_factory=list)
    awaiting_task_id: str = ""
    message: str = ""


class WorkerExecution:
    """Interface for executing one scheduled worker task."""

    mode: WorkerExecutionMode

    def execute_scheduled(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
    ) -> WorkerExecutionResult:
        raise NotImplementedError

    def execution_records(self) -> list[dict[str, Any]]:
        return []


class HandoffExecution(WorkerExecution):
    """Stop after writing a bounded handoff package; do not create artifacts."""

    mode = WorkerExecutionMode.HANDOFF

    def execute_scheduled(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
    ) -> WorkerExecutionResult:
        task_id = str(scheduled.get("spawn_request", {}).get("task_id") or "")
        return WorkerExecutionResult(
            status=WorkerExecutionStatus.AWAITING_WORKER_OUTPUT,
            worker_execution_mode=self.mode,
            awaiting_task_id=task_id,
            message="Worker handoff package was written; awaiting worker-output JSON.",
        )


SpawnedSubagentCallback = Callable[..., WorkerExecutionResult | dict[str, Any] | list[dict[str, Any]] | None]


@dataclass(frozen=True)
class CallableSpawnedSubagentExecutor:
    """Host-provided Codex subagent bridge.

    The repository cannot call Codex MCP tools by itself.  A host runtime can
    inject a callable that spawns a real subagent and either returns artifacts
    directly or writes the scheduled expected output JSON.
    """

    callback: SpawnedSubagentCallback

    def execute_scheduled(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
    ) -> WorkerExecutionResult:
        result = self.callback(state=state, task=task, scheduled=scheduled)
        return _coerce_spawned_result(result, scheduled=scheduled)


@dataclass(frozen=True)
class HostSubagentWaitResult:
    status: HostSubagentStatus
    output_artifacts: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""


@dataclass
class HostSubagentSupervisorExecutor:
    """Supervise host-spawned workers and return bounded artifacts synchronously."""

    spawn_callback: Callable[..., Any]
    wait_callback: Callable[..., Any]
    first_output_callback: Callable[..., Any] | None = None
    close_callback: Callable[..., Any] | None = None
    timeout_seconds: float = 300.0
    first_output_timeout_seconds: float = 60.0
    max_replacements: int = 1
    records: list[dict[str, Any]] = field(default_factory=list)

    def execute_scheduled(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
    ) -> WorkerExecutionResult:
        spawn_request = scheduled.get("spawn_request", {})
        if not isinstance(spawn_request, dict):
            raise UniLabValidationError("host supervisor requires scheduled spawn_request")
        task_id = _scheduled_task_id(scheduled)
        worker_type = str(spawn_request.get("worker_type") or "")
        output_path = Path(str(scheduled.get("expected_output_path") or ""))
        spawn_output_path = Path(str(spawn_request.get("expected_output_path") or ""))
        if output_path != spawn_output_path:
            raise UniLabValidationError("host supervisor expected_output_path does not match spawn request")
        if output_path.exists():
            raise UniLabValidationError(f"host supervisor refuses stale worker output: {output_path}")
        prompt = build_spawn_agent_prompt(spawn_request)
        started = monotonic()
        agent_handle: Any = None
        agent_id = ""
        supervisor_status = HostSubagentStatus.FAILED
        message = ""
        output_artifacts: list[dict[str, Any]] = []
        used_fallback = False
        first_output_guard_triggered = False

        try:
            agent_handle = self.spawn_callback(
                prompt=prompt,
                spawn_request=spawn_request,
                state=state,
                task=task,
                scheduled=scheduled,
            )
            agent_id = _host_agent_id(agent_handle)
            if self.first_output_callback is not None and self.first_output_timeout_seconds > 0:
                first_wait_result = self.wait_callback(
                    agent_handle=agent_handle,
                    timeout_seconds=min(self.first_output_timeout_seconds, self.timeout_seconds),
                    expected_output_path=output_path,
                    spawn_request=spawn_request,
                    state=state,
                    task=task,
                    scheduled=scheduled,
                )
                first_status, first_artifacts, first_message = _normalize_host_wait_result(first_wait_result)
                if output_path.is_file():
                    output_artifacts = load_worker_output(output_path)
                    supervisor_status = HostSubagentStatus.COMPLETED
                    message = first_message or "Host subagent wrote bounded worker-output JSON."
                elif first_status == HostSubagentStatus.COMPLETED and first_artifacts:
                    output_artifacts = first_artifacts
                    supervisor_status = HostSubagentStatus.COMPLETED
                    message = first_message or "Host subagent returned bounded worker artifacts."
                else:
                    first_output_guard_triggered = True
                    self.first_output_callback(
                        agent_handle=agent_handle,
                        expected_output_path=output_path,
                        spawn_request=spawn_request,
                        state=state,
                        task=task,
                        scheduled=scheduled,
                    )
                    message = first_message or "First output guard requested a bounded worker artifact."
            if supervisor_status == HostSubagentStatus.COMPLETED:
                wait_result = HostSubagentWaitResult(
                    status=supervisor_status,
                    output_artifacts=output_artifacts,
                    message=message,
                )
            else:
                remaining_timeout = self.timeout_seconds
                if first_output_guard_triggered:
                    remaining_timeout = max(0.0, self.timeout_seconds - self.first_output_timeout_seconds)
                wait_result = self.wait_callback(
                    agent_handle=agent_handle,
                    timeout_seconds=remaining_timeout,
                    expected_output_path=output_path,
                    spawn_request=spawn_request,
                    state=state,
                    task=task,
                    scheduled=scheduled,
                )
            supervisor_status, output_artifacts, message = _normalize_host_wait_result(wait_result)
        except Exception as exc:
            supervisor_status = HostSubagentStatus.FAILED
            message = f"Host subagent callback failed: {exc}"
        finally:
            self._close_agent(agent_handle, reason=str(supervisor_status))

        if output_path.is_file():
            output_artifacts = load_worker_output(output_path)
            supervisor_status = HostSubagentStatus.COMPLETED
            message = message or "Host subagent wrote bounded worker-output JSON."

        repair_report: list[dict[str, Any]] = []
        if output_artifacts:
            output_artifacts, repair_report = repair_spawned_worker_artifacts(output_artifacts)
            used_fallback = used_fallback or _artifacts_include_fallback(output_artifacts)

        if supervisor_status == HostSubagentStatus.COMPLETED and not output_artifacts:
            if self.max_replacements > 0:
                return self._execute_replacement(
                    state=state,
                    task=task,
                    scheduled=scheduled,
                    reason="host subagent completed without worker output",
                )
            raise UniLabValidationError("host subagent completed without worker output")
        if supervisor_status != HostSubagentStatus.COMPLETED:
            output_artifacts = [_select_supervisor_fallback(spawn_request)]
            used_fallback = True
            message = message or "Host subagent did not produce output; supervisor selected a contract fallback artifact."
        else:
            try:
                _validate_executor_artifacts(state=state, task=task, artifacts=output_artifacts)
            except UniLabValidationError as exc:
                if self.max_replacements > 0:
                    output_path.unlink(missing_ok=True)
                    return self._execute_replacement(
                        state=state,
                        task=task,
                        scheduled=scheduled,
                        reason=str(exc),
                    )
                raise

        elapsed_ms = max(0, round((monotonic() - started) * 1000))
        record = {
            "task_id": task_id,
            "worker_type": worker_type,
            "agent_id": agent_id,
            "status": str(supervisor_status),
            "used_fallback": used_fallback,
            "first_output_guard_triggered": first_output_guard_triggered,
            "schema_repair_count": len(repair_report),
            "schema_repairs": repair_report,
            "timeout_seconds": self.timeout_seconds,
            "first_output_timeout_seconds": self.first_output_timeout_seconds,
            "max_replacements": self.max_replacements,
            "elapsed_ms": elapsed_ms,
            "expected_output_path": str(output_path),
            "output_artifact_ids": [str(item.get("artifact_id") or "") for item in output_artifacts],
            "message": message,
        }
        self.records.append(record)
        return WorkerExecutionResult(
            status=WorkerExecutionStatus.COMPLETED,
            worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
            output_artifacts=output_artifacts,
            message=message,
        )

    def execution_records(self) -> list[dict[str, Any]]:
        return deepcopy(self.records)

    def _execute_replacement(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
        reason: str,
    ) -> WorkerExecutionResult:
        replacement = HostSubagentSupervisorExecutor(
            spawn_callback=self._replacement_spawn_callback(reason=reason),
            wait_callback=self.wait_callback,
            first_output_callback=self.first_output_callback,
            close_callback=self.close_callback,
            timeout_seconds=self.timeout_seconds,
            first_output_timeout_seconds=self.first_output_timeout_seconds,
            max_replacements=self.max_replacements - 1,
            records=self.records,
        )
        result = replacement.execute_scheduled(state=state, task=task, scheduled=scheduled)
        if self.records:
            self.records[-1]["replacement_reason"] = reason
            self.records[-1]["replacement_used"] = True
        return result

    def _replacement_spawn_callback(self, *, reason: str) -> Callable[..., Any]:
        def spawn_replacement(**kwargs: Any) -> Any:
            prompt = str(kwargs.get("prompt") or "")
            kwargs["prompt"] = (
                "Replacement bounded UniLab worker. The prior app-host subagent did not return a "
                "Controller-valid artifact. Correct the exact failure below, complete the same single "
                "task, and return pure artifact JSON only.\n"
                f"Prior validation failure: {reason}\n\n"
                + prompt
            )
            kwargs["replacement_reason"] = reason
            return self.spawn_callback(**kwargs)

        return spawn_replacement

    def _close_agent(self, agent_handle: Any, *, reason: str) -> None:
        if self.close_callback is None or agent_handle is None:
            return
        try:
            self.close_callback(agent_handle=agent_handle, reason=reason)
        except Exception as exc:
            raise UniLabValidationError(f"host supervisor could not close subagent: {exc}") from exc


@dataclass
class CodexCliSubagentExecutor:
    """Run bounded UniLab workers through the installed Codex CLI."""

    repo_root: Path
    codex_command: str = "codex"
    timeout_seconds: float = 180.0
    max_replacements: int = 1
    runner: Callable[..., Any] = subprocess.run
    records: list[dict[str, Any]] = field(default_factory=list)

    def execute_scheduled(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
    ) -> WorkerExecutionResult:
        spawn_request = scheduled.get("spawn_request", {})
        if not isinstance(spawn_request, dict):
            raise UniLabValidationError("Codex CLI executor requires scheduled spawn_request")
        task_id = _scheduled_task_id(scheduled)
        worker_type = str(spawn_request.get("worker_type") or "")
        output_path = Path(str(scheduled.get("expected_output_path") or ""))
        if output_path != Path(str(spawn_request.get("expected_output_path") or "")):
            raise UniLabValidationError("Codex CLI expected_output_path does not match spawn request")
        if output_path.exists():
            raise UniLabValidationError(f"Codex CLI executor refuses stale worker output: {output_path}")

        started = monotonic()
        prompt = build_spawn_agent_prompt(spawn_request)
        attempts: list[dict[str, Any]] = []
        output_artifacts: list[dict[str, Any]] = []
        repair_report: list[dict[str, Any]] = []
        final_status = HostSubagentStatus.FAILED
        message = ""

        for attempt in range(1, max(1, self.max_replacements + 1) + 1):
            response_path = output_path.with_name(f".{output_path.stem}-codex-response-{attempt}.json")
            response_path.parent.mkdir(parents=True, exist_ok=True)
            response_path.unlink(missing_ok=True)
            attempt_prompt = prompt
            if attempt > 1:
                prior_error = str(attempts[-1].get("message") or "prior response was invalid")
                attempt_prompt = (
                    "Replacement bounded UniLab worker. The prior attempt did not return a Controller-valid "
                    "artifact. Correct the exact validation failure below, complete the same task, and return "
                    "pure artifact JSON only.\n"
                    f"Prior validation failure: {prior_error}\n\n"
                    + prompt
                )
            attempt_started = monotonic()
            command = self._command(response_path)
            attempt_status = HostSubagentStatus.FAILED
            attempt_message = ""
            returncode: int | None = None
            stdout_snippet = ""
            stderr_snippet = ""
            try:
                completed = self.runner(
                    command,
                    input=attempt_prompt,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=str(self.repo_root),
                    env=_codex_worker_environment(),
                    timeout=self.timeout_seconds,
                    check=False,
                )
                returncode = int(getattr(completed, "returncode", 1))
                stdout_snippet = _output_snippet(getattr(completed, "stdout", ""))
                stderr_snippet = _output_snippet(getattr(completed, "stderr", ""))
                if response_path.is_file():
                    candidate = _parse_codex_artifact_response(response_path.read_text(encoding="utf-8"))
                    candidate, candidate_repairs = repair_spawned_worker_artifacts(candidate)
                    _validate_executor_artifacts(
                        state=state,
                        task=task,
                        artifacts=candidate,
                    )
                    output_artifacts = candidate
                    repair_report = candidate_repairs
                    attempt_status = HostSubagentStatus.COMPLETED
                    final_status = HostSubagentStatus.COMPLETED
                    attempt_message = "Codex CLI returned Controller-valid worker artifact JSON."
                    message = attempt_message
                else:
                    attempt_message = f"Codex CLI produced no final response file (exit={returncode})."
            except subprocess.TimeoutExpired as exc:
                attempt_status = HostSubagentStatus.TIMED_OUT
                final_status = HostSubagentStatus.TIMED_OUT
                attempt_message = "Codex CLI worker exceeded its bounded timeout."
                stdout_snippet = _output_snippet(exc.stdout)
                stderr_snippet = _output_snippet(exc.stderr)
            except (OSError, json.JSONDecodeError, UniLabValidationError) as exc:
                attempt_status = HostSubagentStatus.FAILED
                final_status = HostSubagentStatus.FAILED
                attempt_message = f"Codex CLI worker output rejected: {exc}"
                stdout_snippet = ""
                stderr_snippet = ""
            finally:
                response_path.unlink(missing_ok=True)
            attempts.append(
                {
                    "attempt": attempt,
                    "status": str(attempt_status),
                    "returncode": returncode,
                    "elapsed_ms": max(0, round((monotonic() - attempt_started) * 1000)),
                    "message": attempt_message,
                    "failure_kind": _codex_cli_failure_kind(stderr_snippet, stdout_snippet),
                    "stdout": stdout_snippet,
                    "stderr": stderr_snippet,
                }
            )
            if output_artifacts:
                break

        used_fallback = False
        if not output_artifacts:
            output_artifacts = [_select_supervisor_fallback(spawn_request)]
            used_fallback = True
            message = (
                f"Codex CLI worker did not return a valid artifact after {len(attempts)} attempt(s); "
                "executor selected a contract fallback artifact."
            )

        record = {
            "task_id": task_id,
            "worker_type": worker_type,
            "agent_id": f"codex-cli:{task_id}",
            "status": str(final_status),
            "used_fallback": used_fallback or _artifacts_include_fallback(output_artifacts),
            "attempt_count": len(attempts),
            "attempts": attempts,
            "failure_kinds": sorted({str(item.get("failure_kind") or "") for item in attempts if item.get("failure_kind")}),
            "schema_repair_count": len(repair_report),
            "schema_repairs": repair_report,
            "timeout_seconds": self.timeout_seconds,
            "elapsed_ms": max(0, round((monotonic() - started) * 1000)),
            "expected_output_path": str(output_path),
            "output_artifact_ids": [str(item.get("artifact_id") or "") for item in output_artifacts],
            "collection_source": "codex_cli_autonomous_host",
            "message": message,
        }
        self.records.append(record)
        return WorkerExecutionResult(
            status=WorkerExecutionStatus.COMPLETED,
            worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
            output_artifacts=output_artifacts,
            message=message,
        )

    def execution_records(self) -> list[dict[str, Any]]:
        return deepcopy(self.records)

    def _command(self, response_path: Path) -> list[str]:
        return [
            self.codex_command,
            "--ask-for-approval",
            "never",
            "--sandbox",
            "read-only",
            "-C",
            str(self.repo_root),
            "exec",
            "--ephemeral",
            "--color",
            "never",
            "--output-last-message",
            str(response_path),
            "-",
        ]


@dataclass(frozen=True)
class SpawnedSubagentExecution(WorkerExecution):
    """Execute a scheduled task through a host-injected Codex subagent executor."""

    mode = WorkerExecutionMode.SPAWNED_SUBAGENT
    executor: Any | None = None

    def execute_scheduled(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
    ) -> WorkerExecutionResult:
        if self.executor is None:
            return _awaiting_spawned_subagent_result(
                scheduled=scheduled,
                message=(
                    "Spawned-subagent mode requires a host-provided executor; "
                    "bounded spawn request was written and is awaiting worker-output JSON."
                ),
            )
        if hasattr(self.executor, "execute_scheduled"):
            result = self.executor.execute_scheduled(state=state, task=task, scheduled=scheduled)
        elif callable(self.executor):
            result = self.executor(state=state, task=task, scheduled=scheduled)
        else:
            raise UniLabValidationError("spawned_subagent executor must be callable or expose execute_scheduled")
        return _coerce_spawned_result(result, scheduled=scheduled)

    def execution_records(self) -> list[dict[str, Any]]:
        if self.executor is None:
            return []
        if hasattr(self.executor, "execution_records"):
            records = self.executor.execution_records()
            return list(records) if isinstance(records, list) else []
        records = getattr(self.executor, "records", [])
        return deepcopy(records) if isinstance(records, list) else []


@dataclass(frozen=True)
class LocalFallbackExecution(WorkerExecution):
    """Deterministic local artifact builders for smoke tests only."""

    mode = WorkerExecutionMode.LOCAL_FALLBACK
    literature_backend: str = "local_fallback"
    literature_max_results: int = 5
    literature_secrets_path: Path | None = None

    def execute_scheduled(
        self,
        *,
        state: Any,
        task: dict[str, Any],
        scheduled: dict[str, Any],
    ) -> WorkerExecutionResult:
        return WorkerExecutionResult(
            status=WorkerExecutionStatus.COMPLETED,
            worker_execution_mode=self.mode,
            output_artifacts=self.build_outputs(state=state, task=task),
            message="Local fallback generated bounded worker artifacts for smoke testing.",
        )

    def build_outputs(self, *, state: Any, task: dict[str, Any]) -> list[dict[str, Any]]:
        payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        worker_type = str(payload.get("assigned_worker_type") or "")
        task_id = str(payload.get("task_id") or task.get("artifact_id") or "")
        if worker_type == str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER):
            return self._fallback_lkb_outputs(state, task=task, task_id=task_id)
        if worker_type == str(WorkerType.LITERATURE_SEARCH_WORKER):
            if isinstance(payload.get("literature_review_scope"), dict):
                return [self._fallback_literature_candidate_review(state, task=task, task_id=task_id)]
            return self._fallback_literature_search_outputs(state, task_id=task_id)
        if worker_type == str(WorkerType.DEFINITION_ASSUMPTION_AUDITOR):
            return [self._fallback_definition_audit(state, task_id=task_id)]
        if worker_type == str(WorkerType.COUNTEREXAMPLE_WORKER):
            return [self._fallback_counterexample(state, task_id=task_id)]
        if worker_type == str(WorkerType.PROOF_WORKER):
            return [self._fallback_proof_attempt(state, task=task, task_id=task_id)]
        if worker_type == str(WorkerType.SKEPTIC_WORKER):
            return [self._fallback_skeptic_objection(state, task_id=task_id)]
        if worker_type == str(WorkerType.REFEREE):
            return [self._fallback_referee_verdict(state, task_id=task_id)]
        raise UniLabValidationError(f"unsupported campaign worker type: {worker_type}")

    def _fallback_lkb_outputs(self, state: Any, *, task: dict[str, Any], task_id: str) -> list[dict[str, Any]]:
        proposition = state.proposition
        task_payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        retrieval_targets = task_payload.get("retrieval_targets", [])
        if not isinstance(retrieval_targets, list):
            retrieval_targets = []
        outputs: list[dict[str, Any]] = [
            EvidenceRef(
                kind=EvidenceKind.CONTEXT_PACK,
                claim_id=proposition.proposition_id,
                context_pack_id=_safe_context_pack_id(state.lkb_context_pack_path),
                supports="background context for target selection and retrieval",
                provenance_label=ProvenanceLabel.CONJECTURAL,
                dereferenced=False,
                local_private=True,
                source_payload_included=False,
                evidence_id=f"evidence-{task_id}-context",
            ).artifact().to_dict()
        ]
        target_outputs = _fallback_proposition_lkb_evidence_outputs(state, task_id=task_id)
        outputs.extend(target_outputs)
        required_lemma_outputs = _fallback_required_lemma_lkb_evidence_outputs(
            state,
            task_id=task_id,
            retrieval_targets=retrieval_targets,
        )
        outputs.extend(required_lemma_outputs)
        resolved_target_proof = any(
            row["payload"].get("source_qualified_item_id") == proposition.lkb_item_id
            and row["payload"]["kind"] == str(EvidenceKind.LKB_PROOF)
            for row in target_outputs
        )
        if proposition.lkb_item_id and not resolved_target_proof:
            outputs.append(
                Artifact(
                    artifact_id=f"lkb-feedback-{task_id}",
                    artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
                    created_by=ActorType.WORKER,
                    payload={
                        "feedback_id": f"lkb-feedback-{task_id}",
                        "request_type": "metadata_review",
                        "source_key": proposition.lkb_source_key,
                        "source_qualified_item_id": proposition.lkb_item_id,
                        "reason": "The selected target has no proof range resolved against a local source.",
                        "metadata_only": True,
                        "severity": "high",
                        "blocking": False,
                        "blocks_task_ids": [],
                        "blocks_route_ids": [],
                        "worker_execution_mode": str(self.mode),
                    },
                ).to_dict()
            )
        if retrieval_targets and not any(row["payload"].get("dereferenced") for row in required_lemma_outputs):
            outputs.append(
                Artifact(
                    artifact_id=f"lkb-feedback-{task_id}-required-lemmas",
                    artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
                    created_by=ActorType.WORKER,
                    payload={
                        "feedback_id": f"lkb-feedback-{task_id}-required-lemmas",
                        "request_type": "required_lemma_metadata_review",
                        "source_key": "",
                        "source_qualified_item_id": "",
                        "reason": "Required lemma retrieval targets were supplied, but no proposition-level LKB pointer was available for local fallback dereference.",
                        "requested_metadata": {
                            "retrieval_targets": retrieval_targets,
                            "context_pack_id": _safe_context_pack_id(getattr(state, "lkb_context_pack_path", None)),
                        },
                        "metadata_only": True,
                        "severity": "high",
                        "blocking": False,
                        "blocks_task_ids": [],
                        "blocks_route_ids": [],
                        "worker_execution_mode": str(self.mode),
                    },
                ).to_dict()
            )
        return outputs

    def _fallback_literature_search_outputs(self, state: Any, *, task_id: str) -> list[dict[str, Any]]:
        artifact = self._fallback_literature_search(state, task_id=task_id)
        refs = evidence_refs_from_literature_search(
            claim_id=state.proposition.proposition_id,
            literature_payload=artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {},
            evidence_id_prefix=f"evidence-{task_id}-literature",
        )
        return [artifact, *[ref.artifact().to_dict() for ref in refs]]

    def _fallback_literature_search(self, state: Any, *, task_id: str) -> dict[str, Any]:
        proposition = state.proposition
        title = proposition.title or proposition.statement or "target proposition"
        base_terms = _search_terms(title, proposition.keywords)
        query_variants = build_query_variants(title, proposition.keywords)
        literature_backend = str(self.literature_backend or "local_fallback").lower()
        if literature_backend in {"arxiv", "openalex"}:
            search_id = f"literature-search-{task_id}"
            try:
                result = search_literature_metadata(
                    backend=literature_backend,
                    query_variants=query_variants,
                    max_results=self.literature_max_results,
                    secrets=load_literature_secrets(self.literature_secrets_path),
                )
            except LiteratureBackendError as exc:
                result = LiteratureSearchResult(
                    backend=literature_backend,
                    query_variants=query_variants,
                    backend_error=str(exc),
                )
            return build_literature_search_artifact(
                search_id=search_id,
                route_id=state.route_id,
                target_claim_id=proposition.proposition_id,
                result=result,
                worker_execution_mode=str(self.mode),
            )
        return Artifact(
            artifact_id=f"literature-search-{task_id}",
            artifact_type=ArtifactType.LITERATURE_SEARCH,
            created_by=ActorType.WORKER,
            payload={
                "search_id": f"literature-search-{task_id}",
                "route_id": state.route_id,
                "target_claim_id": proposition.proposition_id,
                "author": "literature_search_worker",
                "metadata_only": True,
                "source_payload_included": False,
                "external_api_used": False,
                "backend": "local_fallback_query_planner",
                "query_plan": [
                    "Expand the proposition title into theorem-name, hypothesis, conclusion, and obstruction queries.",
                    "Search citation neighbors and related-paper surfaces before treating novelty as plausible.",
                    "Keep only sanitized metadata and worker-authored relevance summaries in UniLab artifacts.",
                ],
                "query_variants": query_variants or [
                    f"{title} variants",
                    f"{title} counterexample",
                    f"{title} weaker hypotheses",
                    f"{title} proof strategy",
                    " ".join(base_terms[:6]) or title,
                ],
                "candidate_papers": [
                    {
                        "candidate_id": "candidate-metadata-search-required",
                        "title": "External metadata search required before novelty or variant claims.",
                        "authors": [],
                        "year": "",
                        "source": "metadata_search_planner",
                        "paper_id": "",
                        "url": "",
                        "doi": "",
                        "why_relevant": "Local fallback identifies the search need but does not call external APIs.",
                        "support_status": str(ProvenanceLabel.UNVERIFIED),
                    }
                ],
                "citation_neighbors": [],
                "reading_leads": [
                    {
                        "lead_id": "lead-theorem-aliases",
                        "title_or_query": f"{title} theorem aliases and neighboring formulations",
                        "why_read": "A later worker should inspect whether the proposition is known under different terminology or nearby hypotheses.",
                        "possible_use": "background",
                        "priority": "high",
                        "confidence": "low",
                        "reading_instructions": "Look for theorem statements, hypothesis changes, and standard lemma names; do not copy source text.",
                        "verification_status": str(ProvenanceLabel.UNVERIFIED),
                    },
                    {
                        "lead_id": "lead-obstruction-forms",
                        "title_or_query": f"{title} counterexample obstruction weaker hypotheses",
                        "why_read": "A later skeptic or counterexample worker should inspect whether nearby failures expose missing assumptions.",
                        "possible_use": "counterexample",
                        "priority": "medium",
                        "confidence": "low",
                        "reading_instructions": "Look for failure modes, independence statements, and hidden choice or definability assumptions.",
                        "verification_status": str(ProvenanceLabel.UNVERIFIED),
                    },
                ],
                "proof_strategy_leads": [
                    {
                        "lead_type": "neighboring_proof_strategy",
                        "description": "Inspect reading leads for standard reductions, canonical objects, or intermediate lemmas before attempting a direct proof.",
                        "confidence": "low",
                    }
                ],
                "possible_variants": [
                    {
                        "variant_type": "hypothesis_change",
                        "description": "Check whether the conclusion appears under stronger, weaker, or shifted assumptions.",
                        "confidence": "low",
                    },
                    {
                        "variant_type": "name_change",
                        "description": "Search theorem-name aliases and nearby terminology before treating the target as novel.",
                        "confidence": "low",
                    },
                ],
                "possible_counterexample_leads": [
                    {
                        "lead_type": "missing_hypothesis",
                        "description": "Search for failures after removing or weakening implicit route assumptions.",
                        "confidence": "low",
                    }
                ],
                "novelty_risk": "unknown_without_external_metadata_search",
                "source_support_label": str(ProvenanceLabel.UNVERIFIED),
                "worker_execution_mode": str(self.mode),
            },
        ).to_dict()

    def _fallback_literature_candidate_review(self, state: Any, *, task: dict[str, Any], task_id: str) -> dict[str, Any]:
        payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        scope = payload.get("literature_review_scope", {}) if isinstance(payload.get("literature_review_scope"), dict) else {}
        candidates = scope.get("candidate_review_refs", [])
        if not isinstance(candidates, list):
            candidates = []
        outcomes = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            review_label = _classify_literature_candidate(candidate, proposition=state.proposition)
            outcomes.append(
                {
                    "candidate_id": str(candidate.get("candidate_id") or ""),
                    "review_label": review_label,
                    "rationale": _literature_candidate_rationale(candidate, review_label=review_label),
                }
            )
        if not outcomes:
            outcomes.append(
                {
                    "candidate_id": "",
                    "review_label": "needs_followup_search",
                    "rationale": "No candidate metadata was available for local fallback review.",
                }
            )
        objection = build_artifact_template(
            artifact_type=ArtifactType.OBJECTION,
            route_id=state.route_id,
            target_type="literature_search",
            target_id=str((payload.get("input_refs") or [""])[-1]) if isinstance(payload.get("input_refs"), list) else state.route_id,
            author="literature_search_worker",
            artifact_id=f"objection-{task_id}",
        )
        objection["payload"].update(
            {
                "severity": "needs_review",
                "summary": "Literature candidate metadata requires refined review before it can guide proof tasks.",
                "details": [
                    "Local fallback reviewed sanitized candidate metadata only.",
                    "No source text, proof text, abstract, PDF, OCR, or raw source payload was used.",
                ],
                "suggested_next_tasks": ["literature_followup_search"],
                "literature_candidate_review": {
                    "review_id": f"literature-review-{task_id}",
                    "metadata_only": True,
                    "source_payload_included": False,
                    "candidate_outcomes": outcomes,
                },
                "worker_execution_mode": str(self.mode),
                "provenance_label": str(ProvenanceLabel.UNVERIFIED),
            }
        )
        return objection

    def _fallback_definition_audit(self, state: Any, *, task_id: str) -> dict[str, Any]:
        proposition = state.proposition
        evidence_ids = _lkb_evidence_ids(state)
        lkb_statement_ids = _lkb_evidence_ids(state, kinds={EvidenceKind.LKB_STATEMENT})
        lkb_proof_ids = _lkb_evidence_ids(state, kinds={EvidenceKind.LKB_PROOF})
        literature_review_labels = _literature_review_labels(state)
        assumption_gaps = _assumption_gaps(proposition)
        definition_risks = _definition_risks(proposition)
        evidence_alignment = _evidence_alignment(
            evidence_ids=evidence_ids,
            lkb_statement_ids=lkb_statement_ids,
            lkb_proof_ids=lkb_proof_ids,
        )
        severity = "high" if "variant" in literature_review_labels or "same_claim" in literature_review_labels else "needs_review"
        objection = build_artifact_template(
            artifact_type=ArtifactType.OBJECTION,
            route_id=state.route_id,
            target_type="route",
            target_id=state.route_id,
            author="definition_assumption_auditor",
            artifact_id=f"objection-{task_id}",
        )
        objection["payload"].update(
            {
                "severity": severity,
                "summary": _audit_summary(
                    assumption_gaps=assumption_gaps,
                    definition_risks=definition_risks,
                    literature_review_labels=literature_review_labels,
                ),
                "details": _audit_details(
                    proposition=proposition,
                    assumption_gaps=assumption_gaps,
                    definition_risks=definition_risks,
                    evidence_alignment=evidence_alignment,
                    literature_review_labels=literature_review_labels,
                ),
                "suggested_next_tasks": _audit_next_tasks(
                    assumption_gaps=assumption_gaps,
                    literature_review_labels=literature_review_labels,
                ),
                "assumption_gaps": assumption_gaps,
                "definition_risks": definition_risks,
                "evidence_alignment": evidence_alignment,
                "worker_execution_mode": str(self.mode),
                "provenance_label": str(ProvenanceLabel.CONJECTURAL),
            }
        )
        return objection

    def _fallback_counterexample(self, state: Any, *, task_id: str) -> dict[str, Any]:
        proposition = state.proposition
        literature_review_labels = _literature_review_labels(state)
        obstruction_leads = _obstruction_leads(proposition, literature_review_labels=literature_review_labels)
        status = "candidate" if "counterexample_lead" in literature_review_labels else "failed"
        counterexample = build_artifact_template(
            artifact_type=ArtifactType.COUNTEREXAMPLE,
            route_id=state.route_id,
            target_claim_id=state.proposition.proposition_id,
            author="counterexample_worker",
            artifact_id=f"counterexample-{task_id}",
        )
        counterexample["payload"].update(
            {
                "status": status,
                "construction_handle": (
                    "Metadata-only obstruction lead requires counterexample worker review."
                    if status == "candidate"
                    else "No counterexample constructed within local fallback budget."
                ),
                "violates_claim": "",
                "assumptions_used": proposition.assumptions,
                "verification_refs": [],
                "suggested_repairs": _counterexample_repairs(obstruction_leads),
                "search_strategy": _counterexample_search_strategy(proposition, obstruction_leads=obstruction_leads),
                "failed_attempts": [] if status == "candidate" else ["No concrete obstruction found from metadata-only context."],
                "obstruction_leads": obstruction_leads,
                "worker_execution_mode": str(self.mode),
                "provenance_label": str(ProvenanceLabel.CONJECTURAL),
            }
        )
        return counterexample

    def _fallback_proof_attempt(self, state: Any, *, task: dict[str, Any], task_id: str) -> dict[str, Any]:
        task_payload = task.get("payload", {}) if isinstance(task.get("payload"), dict) else {}
        lemma_scope = task_payload.get("lemma_resolution_scope")
        if isinstance(lemma_scope, dict):
            return self._fallback_required_lemma_proof_attempt(state, task_id=task_id, lemma_scope=lemma_scope)
        target_claim_id = state.proposition.proposition_id
        evidence_ids = _lkb_evidence_ids_for_claim(state, target_claim_id)
        lkb_statement_ids = _lkb_evidence_ids_for_claim(state, target_claim_id, kinds={EvidenceKind.LKB_STATEMENT})
        lkb_proof_ids = _lkb_evidence_ids_for_claim(state, target_claim_id, kinds={EvidenceKind.LKB_PROOF})
        all_lkb_evidence_ids = _lkb_evidence_ids(state)
        unaligned_evidence_ids = [ref for ref in all_lkb_evidence_ids if ref not in set(evidence_ids)]
        blocking_objections = _blocking_objections(state)
        counterexample_statuses = _counterexample_statuses(state)
        literature_review_labels = _literature_review_labels(state)
        literature_lead_refs = _literature_lead_refs(state)
        literature_context_evidence_refs = _external_evidence_ids_for_claim(state, target_claim_id)
        literature_next_actions = _literature_lead_next_actions(state)
        proof = build_artifact_template(
            artifact_type=ArtifactType.PROOF_ATTEMPT,
            route_id=state.route_id,
            target_claim_id=state.proposition.proposition_id,
            author="proof_worker",
            artifact_id=f"proof-{task_id}",
        )
        diagnostics = _proof_diagnostics(
            evidence_ids=evidence_ids,
            lkb_statement_ids=lkb_statement_ids,
            lkb_proof_ids=lkb_proof_ids,
            blocking_objections=blocking_objections,
            counterexample_statuses=counterexample_statuses,
            literature_review_labels=literature_review_labels,
            literature_lead_refs=literature_lead_refs,
            is_revision=task_id.endswith("revision"),
        )
        status = "blocked" if blocking_objections or counterexample_statuses & {"candidate", "verified", "blocked"} else "partial"
        required_lemmas = _proof_required_lemmas(
            has_evidence=bool(evidence_ids),
            has_lkb_proof=bool(lkb_proof_ids),
            has_blocker=bool(blocking_objections or counterexample_statuses & {"candidate", "verified", "blocked"}),
            has_literature_leads=bool(literature_lead_refs),
            is_revision=task_id.endswith("revision"),
        )
        if unaligned_evidence_ids:
            diagnostics.append(
                "Additional LKB evidence exists for other claim_ids, but it is not target-aligned for this proof attempt."
            )
        if literature_context_evidence_refs:
            diagnostics.append(
                "Literature external_source evidence refs are available as non-authoritative research context, not proof evidence."
            )
        evidence_alignment = _evidence_alignment_for_claim(
            state,
            claim_id=target_claim_id,
            cited_evidence_refs=evidence_ids,
        )
        proof["payload"].update(
            {
                "status": status,
                "proof_steps": [
                    {
                        "step_id": "step-1",
                        "claim": "Use claim-aligned LKB target metadata as the route anchor.",
                        "justification": (
                            "Metadata-only LKB retrieval identified source-qualified evidence refs for the target claim."
                            if evidence_ids
                            else "No dereferenced LKB statement/proof evidence refs are aligned to the target claim yet."
                        ),
                        "evidence_refs": evidence_ids,
                        "provenance_label": str(ProvenanceLabel.LKB_SUPPORTED if evidence_ids else ProvenanceLabel.CONJECTURAL),
                    },
                    {
                        "step_id": "step-2",
                        "claim": "Check whether route assumptions, objections, and external metadata signals permit a proof attempt.",
                        "justification": _proof_signal_summary(
                            blocking_objections=blocking_objections,
                            counterexample_statuses=counterexample_statuses,
                            literature_review_labels=literature_review_labels,
                        ),
                        "evidence_refs": [],
                        "provenance_label": str(ProvenanceLabel.ORIGINAL_REASONING),
                    },
                    {
                        "step_id": "step-3",
                        "claim": "A complete derivation is not certified by local fallback execution.",
                        "justification": diagnostics[0] if diagnostics else "A real proof worker must fill and verify the mathematical derivation.",
                        "evidence_refs": [],
                        "provenance_label": str(ProvenanceLabel.UNVERIFIED),
                    },
                ],
                "derived_claims": [],
                "required_lemmas": required_lemmas,
                "evidence_refs": evidence_ids,
                "evidence_alignment": evidence_alignment,
                "supplementary_lkb_evidence_refs": unaligned_evidence_ids,
                "literature_lead_refs": literature_lead_refs,
                "literature_context_evidence_refs": literature_context_evidence_refs,
                "literature_next_actions": literature_next_actions,
                "failure_diagnostics": diagnostics,
                "confidence": "medium" if evidence_ids and not blocking_objections else "low",
                "worker_execution_mode": str(self.mode),
                "provenance_label": str(ProvenanceLabel.CONJECTURAL),
            }
        )
        return proof

    def _fallback_required_lemma_proof_attempt(
        self,
        state: Any,
        *,
        task_id: str,
        lemma_scope: dict[str, Any],
    ) -> dict[str, Any]:
        lemma_targets = lemma_scope.get("lemma_targets", [])
        if not isinstance(lemma_targets, list):
            lemma_targets = []
        lemma_alignments = _lemma_evidence_alignments(state, lemma_targets=lemma_targets)
        evidence_ids = sorted(
            {
                ref
                for alignment in lemma_alignments
                for ref in alignment.get("evidence_refs", [])
                if isinstance(ref, str) and ref
            }
        )
        target_summaries = [
            str(
                (target.get("statement") if isinstance(target, dict) else target)
                or (target.get("query") if isinstance(target, dict) else "")
                or ""
            ).strip()
            for target in lemma_targets
        ]
        target_summaries = [summary for summary in target_summaries if summary]
        proof = build_artifact_template(
            artifact_type=ArtifactType.PROOF_ATTEMPT,
            route_id=state.route_id,
            target_claim_id=state.proposition.proposition_id,
            author="proof_worker",
            artifact_id=f"proof-{task_id}",
        )
        proof["payload"].update(
            {
                "status": "partial" if evidence_ids and all(item.get("has_statement_ref") for item in lemma_alignments) else "blocked",
                "proof_steps": [
                    {
                        "step_id": "lemma-step-1",
                        "claim": "Attempt the proof-required lemma targets using claim-aligned LKB metadata.",
                        "justification": (
                            "LKB evidence refs are available for one or more lemma-resolution targets."
                            if evidence_ids
                            else "No dereferenced LKB statement/proof refs were aligned to the required lemma targets."
                        ),
                        "evidence_refs": evidence_ids,
                        "provenance_label": str(ProvenanceLabel.LKB_SUPPORTED if evidence_ids else ProvenanceLabel.CONJECTURAL),
                    },
                    {
                        "step_id": "lemma-step-2",
                        "claim": "Local fallback cannot certify the mathematical lemma derivation.",
                        "justification": "A real proof worker must compose the retrieved cards into a checked lemma derivation.",
                        "evidence_refs": [],
                        "provenance_label": str(ProvenanceLabel.UNVERIFIED),
                    },
                ],
                "derived_claims": [
                    {
                        "claim_id": f"derived-{task_id}-lemma-targets-localized",
                        "statement": "Required lemma targets were localized into a dedicated lemma-resolution proof task.",
                    }
                ],
                "required_lemmas": target_summaries,
                "lemma_resolution_scope": {
                    "source_proof_attempt_ref": str(lemma_scope.get("source_proof_attempt_ref") or ""),
                    "lemma_target_count": len(target_summaries),
                    "lemma_targets": lemma_targets,
                    "lemma_evidence_alignment": lemma_alignments,
                },
                "evidence_refs": evidence_ids,
                "failure_diagnostics": [
                    "Required lemma resolution was attempted as a dedicated task with claim-aligned evidence, but local fallback cannot certify the derivation.",
                    "Run a real proof worker with the LKB evidence refs to compose and check the required lemma proof.",
                ],
                "confidence": "low",
                "worker_execution_mode": str(self.mode),
                "provenance_label": str(ProvenanceLabel.CONJECTURAL),
            }
        )
        return proof

    def _fallback_skeptic_objection(self, state: Any, *, task_id: str) -> dict[str, Any]:
        latest_proof = _latest_payload(state, ArtifactType.PROOF_ATTEMPT)
        proof_status = str(latest_proof.get("status") or "none")
        proof_diagnostics = latest_proof.get("failure_diagnostics", [])
        if not isinstance(proof_diagnostics, list):
            proof_diagnostics = []
        unverified_count = _unverified_step_count(latest_proof.get("proof_steps", []))
        counterexample_statuses = _counterexample_statuses(state)
        objection = build_artifact_template(
            artifact_type=ArtifactType.OBJECTION,
            route_id=state.route_id,
            target_type="route",
            target_id=state.route_id,
            author="skeptic_worker",
            artifact_id=f"objection-{task_id}",
        )
        objection["payload"].update(
            {
                "severity": "needs_review",
                "summary": _skeptic_summary(
                    proof_status=proof_status,
                    unverified_count=unverified_count,
                    counterexample_statuses=counterexample_statuses,
                ),
                "details": _skeptic_details(
                    proof_diagnostics=proof_diagnostics,
                    unverified_count=unverified_count,
                    counterexample_statuses=counterexample_statuses,
                ),
                "suggested_next_tasks": _skeptic_next_tasks(
                    unverified_count=unverified_count,
                    counterexample_statuses=counterexample_statuses,
                ),
                "proof_status_reviewed": proof_status,
                "unverified_step_count": unverified_count,
                "worker_execution_mode": str(self.mode),
                "provenance_label": str(ProvenanceLabel.CONJECTURAL),
            }
        )
        return objection

    def _fallback_referee_verdict(self, state: Any, *, task_id: str) -> dict[str, Any]:
        evidence_ids = _lkb_evidence_ids(state)
        literature_lead_refs = _literature_lead_refs(state)
        literature_context_evidence_refs = _external_evidence_ids_for_claim(state, state.proposition.proposition_id)
        literature_next_actions = _literature_lead_next_actions(state)
        accepted_evidence_refs, rejected_evidence_refs = _referee_evidence_review(state)
        verdict_status, rationale, required_next_tasks, blocking_issues = _referee_decision(state, evidence_ids=evidence_ids)
        verdict = Verdict(
            referee="campaign_local_fallback_referee",
            target_type="route",
            target_id=state.route_id,
            status=verdict_status,
            rationale=rationale,
            final_label=ProvenanceLabel.LKB_SUPPORTED if verdict_status == "proved" else ProvenanceLabel.CONJECTURAL,
            blocking_issues=blocking_issues,
            accepted_evidence_refs=accepted_evidence_refs,
            rejected_evidence_refs=rejected_evidence_refs,
            required_next_tasks=required_next_tasks,
            verdict_id=f"verdict-{task_id}",
        ).artifact().to_dict()
        verdict["payload"]["worker_execution_mode"] = str(self.mode)
        verdict["payload"]["reviewed_literature_lead_refs"] = literature_lead_refs
        verdict["payload"]["reviewed_literature_evidence_refs"] = literature_context_evidence_refs
        verdict["payload"]["literature_next_actions"] = literature_next_actions
        if literature_lead_refs and verdict_status != "proved":
            verdict["payload"]["blocking_issues"] = [
                *verdict["payload"].get("blocking_issues", []),
                "Literature reading leads remain non-authoritative until a proof, skeptic, or referee worker inspects them directly.",
            ]
        return verdict


def execution_for_mode(
    mode: WorkerExecutionMode | str,
    *,
    literature_backend: str = "local_fallback",
    literature_max_results: int = 5,
    literature_secrets_path: Path | None = None,
    spawned_subagent_executor: Any | None = None,
) -> WorkerExecution:
    resolved = WorkerExecutionMode(str(mode))
    if resolved == WorkerExecutionMode.LOCAL_FALLBACK:
        return LocalFallbackExecution(
            literature_backend=literature_backend,
            literature_max_results=literature_max_results,
            literature_secrets_path=literature_secrets_path,
        )
    if resolved == WorkerExecutionMode.HANDOFF:
        return HandoffExecution()
    if resolved == WorkerExecutionMode.SPAWNED_SUBAGENT:
        return SpawnedSubagentExecution(executor=spawned_subagent_executor)
    raise UniLabValidationError(f"unsupported worker execution mode: {mode}")


def load_worker_output(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        return data
    raise UniLabValidationError("worker output must be one artifact object or a list of artifact objects")


def repair_spawned_worker_artifacts(
    artifacts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply narrow, metadata-safe repairs to spawned-subagent JSON.

    Repairs are intentionally structural only.  They do not invent proof
    content, evidence refs, verdicts, or mathematical support.
    """

    repaired = deepcopy(artifacts)
    report: list[dict[str, Any]] = []
    repaired, conversion_report = _convert_nested_lkb_evidence_artifacts(repaired)
    report.extend(conversion_report)
    for artifact in repaired:
        if not isinstance(artifact, dict):
            continue
        artifact_type = str(artifact.get("artifact_type") or "")
        artifact_id = str(artifact.get("artifact_id") or "")
        payload = artifact.get("payload")
        if not isinstance(payload, dict):
            continue
        report.extend(_repair_created_by(artifact, artifact_type=artifact_type, artifact_id=artifact_id))
        report.extend(_sanitize_private_path_strings(payload, artifact_id=artifact_id, prefix="payload"))
        if artifact_type == str(ArtifactType.LKB_FEEDBACK_REQUEST):
            report.extend(_repair_lkb_feedback_payload(payload, artifact_id=artifact_id))
        if artifact_type == str(ArtifactType.LITERATURE_SEARCH):
            report.extend(_repair_literature_search_payload(payload, artifact_id=artifact_id))
        if artifact_type == str(ArtifactType.VERDICT):
            report.extend(_repair_verdict_payload(payload, artifact_id=artifact_id))
        if artifact_type == str(ArtifactType.PROOF_ATTEMPT):
            report.extend(_repair_proof_attempt_payload(payload, artifact_id=artifact_id))
        report.extend(_normalize_payload_provenance_labels(payload, artifact_id=artifact_id))
    return repaired, report


_LOCAL_PRIVATE_PATH_RE = re.compile(
    r"(?P<path>(?:/Users/|/private/(?:tmp|var)/)[^\s,;)\]\"']+)"
)
_PATH_LIKE_KEYS = {
    "path",
    "root",
    "file",
    "filepath",
    "filename",
    "context_pack_path",
    "lkb_root",
    "private_path",
}
_FORBIDDEN_SOURCE_TEXT_KEYS = {
    "abstract",
    "abstract_text",
    "snippet",
    "snippets",
    "source_excerpt",
    "statement_excerpt",
    "proof_excerpt",
    "statement_text",
    "proof_text",
    "raw_source_text",
    "retrieval_text",
    "pdf_text",
    "paper_text",
    "source_payload",
}


def _convert_nested_lkb_evidence_artifacts(
    artifacts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    converted: list[dict[str, Any]] = []
    report: list[dict[str, Any]] = []
    for artifact in artifacts:
        if not isinstance(artifact, dict) or str(artifact.get("artifact_type") or "") != str(ArtifactType.EVIDENCE):
            converted.append(artifact)
            continue
        artifact_id = str(artifact.get("artifact_id") or "")
        payload = artifact.get("payload")
        if not isinstance(payload, dict):
            converted.append(artifact)
            continue
        nested_refs = payload.get("evidence_refs")
        if not isinstance(nested_refs, list) or not nested_refs:
            converted.append(artifact)
            continue
        if _contains_forbidden_source_text_key(payload):
            converted.append(artifact)
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": "payload.evidence_refs",
                    "repair": "skipped_nested_lkb_evidence_conversion_source_text_present",
                }
            )
            continue

        claim_id = _first_nonempty_string(
            payload.get("target_claim_id"),
            payload.get("claim_id"),
            *(payload.get("target_claim_ids") or [] if isinstance(payload.get("target_claim_ids"), list) else []),
        )
        emitted = 0
        for index, nested in enumerate(nested_refs):
            if not isinstance(nested, dict):
                continue
            source_qualified_item_id = _first_nonempty_string(
                nested.get("source_qualified_item_id"),
                nested.get("item_id"),
                nested.get("card_id"),
            )
            if not source_qualified_item_id:
                continue
            nested_claim_id = _first_nonempty_string(
                nested.get("claim_id"),
                *(nested.get("target_claim_ids") or [] if isinstance(nested.get("target_claim_ids"), list) else []),
                claim_id,
            )
            if not nested_claim_id:
                continue
            evidence_id = _safe_artifact_id(_first_nonempty_string(nested.get("ref_id"), nested.get("evidence_id")))
            if not evidence_id:
                evidence_id = f"{artifact_id}-ref-{index + 1}"
            context_pack_id = _first_nonempty_string(
                nested.get("context_pack_id"),
                payload.get("context_pack_id"),
                payload.get("context_pack", {}).get("context_pack_id")
                if isinstance(payload.get("context_pack"), dict)
                else "",
            )
            converted.append(
                EvidenceRef(
                    kind=EvidenceKind.CONTEXT_PACK,
                    claim_id=nested_claim_id,
                    supports=_nested_lkb_support_summary(nested),
                    provenance_label=ProvenanceLabel.CONJECTURAL,
                    source_qualified_item_id=source_qualified_item_id,
                    context_pack_id=context_pack_id or None,
                    dereferenced=False,
                    local_private=True,
                    source_payload_included=False,
                    evidence_id=evidence_id,
                )
                .artifact()
                .to_dict()
            )
            emitted += 1
        if emitted:
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": "payload.evidence_refs",
                    "repair": "converted_nested_lkb_evidence_refs",
                    "converted_count": emitted,
                }
            )
        else:
            converted.append(artifact)
    return converted, report


def _contains_forbidden_source_text_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key) in _FORBIDDEN_SOURCE_TEXT_KEYS:
                return True
            if _contains_forbidden_source_text_key(child):
                return True
    elif isinstance(value, list):
        return any(_contains_forbidden_source_text_key(child) for child in value)
    return False


def _nested_lkb_support_summary(nested: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("item_type", "ref_kind", "verification_status"):
        value = str(nested.get(key) or "").strip()
        if value:
            parts.append(f"{key}={value}")
    if nested.get("proof_available") is not None:
        parts.append(f"proof_available={bool(nested.get('proof_available'))}")
    if not parts:
        parts.append("metadata-only LKB candidate reference")
    return "; ".join(parts)


def _safe_artifact_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.:-]+", "-", str(value or "").strip())
    return cleaned.strip("-")


def _sanitize_private_path_strings(value: Any, *, artifact_id: str, prefix: str) -> list[dict[str, Any]]:
    report: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for key in list(value.keys()):
            child = value[key]
            child_path = f"{prefix}.{key}" if prefix else str(key)
            key_text = str(key).lower()
            if isinstance(child, str) and _LOCAL_PRIVATE_PATH_RE.search(child):
                if key_text in _PATH_LIKE_KEYS or key_text.endswith("_path") or key_text.endswith("_root"):
                    value.pop(key)
                    report.append(
                        {
                            "artifact_id": artifact_id,
                            "path": child_path,
                            "repair": "removed_private_path_field",
                        }
                    )
                else:
                    value[key] = _LOCAL_PRIVATE_PATH_RE.sub("[local-private-path]", child)
                    report.append(
                        {
                            "artifact_id": artifact_id,
                            "path": child_path,
                            "repair": "redacted_private_path_string",
                        }
                    )
                continue
            report.extend(_sanitize_private_path_strings(child, artifact_id=artifact_id, prefix=child_path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            report.extend(_sanitize_private_path_strings(child, artifact_id=artifact_id, prefix=f"{prefix}[{index}]"))
    return report


def _repair_created_by(artifact: dict[str, Any], *, artifact_type: str, artifact_id: str) -> list[dict[str, Any]]:
    created_by = str(artifact.get("created_by") or "")
    valid_actors = {
        str(ActorType.WORKER),
        str(ActorType.REFEREE),
        str(ActorType.STRATEGY),
        str(ActorType.CONTROLLER),
        str(ActorType.SYSTEM),
    }
    if created_by in valid_actors:
        if artifact_type == str(ArtifactType.VERDICT) and created_by != str(ActorType.REFEREE):
            artifact["created_by"] = str(ActorType.REFEREE)
            return [
                {
                    "artifact_id": artifact_id,
                    "path": "created_by",
                    "repair": "normalized_verdict_actor_to_referee",
                }
            ]
        return []
    try:
        WorkerType(created_by)
    except ValueError:
        normalized = created_by.lower().replace("-", "_").replace(" ", "_")
        if artifact_type == str(ArtifactType.VERDICT) and "referee" in normalized:
            artifact["created_by"] = str(ActorType.REFEREE)
            return [
                {
                    "artifact_id": artifact_id,
                    "path": "created_by",
                    "repair": "normalized_referee_alias_to_actor",
                }
            ]
        if artifact_type != str(ArtifactType.VERDICT) and (
            normalized.endswith("_worker") or normalized.endswith("_auditor")
        ):
            artifact["created_by"] = str(ActorType.WORKER)
            return [
                {
                    "artifact_id": artifact_id,
                    "path": "created_by",
                    "repair": "normalized_worker_alias_to_actor",
                }
            ]
        return []
    artifact["created_by"] = str(ActorType.REFEREE) if artifact_type == str(ArtifactType.VERDICT) else str(ActorType.WORKER)
    return [
        {
            "artifact_id": artifact_id,
            "path": "created_by",
            "repair": "normalized_worker_role_to_actor",
        }
    ]


def _repair_literature_search_payload(payload: dict[str, Any], *, artifact_id: str) -> list[dict[str, Any]]:
    report: list[dict[str, Any]] = []
    for alias in ("reading_queue", "recommended_reading", "paper_leads"):
        alias_value = payload.get(alias)
        if alias_value and not payload.get("reading_leads"):
            payload["reading_leads"] = alias_value
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": "payload.reading_leads",
                    "repair": f"filled_from_{alias}",
                }
            )
    if payload.get("strategy_leads") and not payload.get("proof_strategy_leads"):
        payload["proof_strategy_leads"] = payload["strategy_leads"]
        report.append(
            {
                "artifact_id": artifact_id,
                "path": "payload.proof_strategy_leads",
                "repair": "filled_from_strategy_leads",
            }
        )
    for field in (
        "query_plan",
        "query_variants",
        "candidate_papers",
        "citation_neighbors",
        "reading_leads",
        "proof_strategy_leads",
        "possible_variants",
        "possible_counterexample_leads",
    ):
        value = payload.get(field)
        if isinstance(value, list):
            continue
        if isinstance(value, str) and value.strip():
            payload[field] = [value.strip()]
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": f"payload.{field}",
                    "repair": "wrapped_string_as_list",
                }
            )
        elif value is None:
            payload[field] = []
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": f"payload.{field}",
                    "repair": "filled_empty_list",
                }
            )
        elif isinstance(value, dict):
            payload[field] = [value]
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": f"payload.{field}",
                    "repair": "wrapped_object_as_list",
                }
            )
    if not str(payload.get("search_id") or "").strip() and artifact_id:
        payload["search_id"] = artifact_id
        report.append(
            {
                "artifact_id": artifact_id,
                "path": "payload.search_id",
                "repair": "filled_from_artifact_id",
            }
        )
    if payload.get("metadata_only") is None:
        payload["metadata_only"] = True
        report.append(
            {
                "artifact_id": artifact_id,
                "path": "payload.metadata_only",
                "repair": "filled_metadata_only_true",
            }
        )
    if payload.get("source_payload_included") is None:
        payload["source_payload_included"] = False
        report.append(
            {
                "artifact_id": artifact_id,
                "path": "payload.source_payload_included",
                "repair": "filled_source_payload_included_false",
            }
        )
    return report


def _repair_verdict_payload(payload: dict[str, Any], *, artifact_id: str) -> list[dict[str, Any]]:
    report: list[dict[str, Any]] = []
    for alias in ("literature_lead_refs", "used_literature_leads", "reading_lead_refs"):
        alias_value = payload.get(alias)
        if alias_value and not payload.get("reviewed_literature_lead_refs"):
            payload["reviewed_literature_lead_refs"] = alias_value
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": "payload.reviewed_literature_lead_refs",
                    "repair": f"filled_from_{alias}",
                }
            )
    if not str(payload.get("referee") or "").strip():
        payload["referee"] = "referee"
        report.append(
            {
                "artifact_id": artifact_id,
                "path": "payload.referee",
                "repair": "filled_default_referee",
            }
        )
    if not str(payload.get("target_type") or "").strip():
        payload["target_type"] = "route"
        report.append(
            {
                "artifact_id": artifact_id,
                "path": "payload.target_type",
                "repair": "filled_default_route_target_type",
            }
        )
    if not str(payload.get("target_id") or "").strip():
        route_id = str(payload.get("route_id") or "").strip()
        if route_id:
            payload["target_id"] = route_id
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": "payload.target_id",
                    "repair": "filled_from_route_id",
                }
            )
    for field in ("blocking_issues", "accepted_evidence_refs", "rejected_evidence_refs", "required_next_tasks"):
        if payload.get(field) is None:
            payload[field] = []
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": f"payload.{field}",
                    "repair": "filled_empty_list",
                }
            )
    for field in ("reviewed_literature_lead_refs", "literature_next_actions"):
        report.extend(_repair_optional_list_field(payload, artifact_id=artifact_id, field=field, prefix="payload"))
    return report


def _repair_lkb_feedback_payload(payload: dict[str, Any], *, artifact_id: str) -> list[dict[str, Any]]:
    severity = str(payload.get("severity") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if severity not in {"nonblocking", "non_blocking", "asynchronous"}:
        return []
    payload["severity"] = "medium"
    payload["blocking"] = False
    return [
        {
            "artifact_id": artifact_id,
            "path": "payload.severity",
            "repair": "normalized_nonblocking_feedback_severity",
        }
    ]


def _repair_proof_attempt_payload(payload: dict[str, Any], *, artifact_id: str) -> list[dict[str, Any]]:
    report: list[dict[str, Any]] = []
    for alias in ("reading_lead_refs", "used_literature_leads", "literature_refs"):
        alias_value = payload.get(alias)
        if alias_value and not payload.get("literature_lead_refs"):
            payload["literature_lead_refs"] = alias_value
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": "payload.literature_lead_refs",
                    "repair": f"filled_from_{alias}",
                }
            )
    for field in ("literature_lead_refs", "literature_next_actions"):
        report.extend(_repair_optional_list_field(payload, artifact_id=artifact_id, field=field, prefix="payload"))
    steps = payload.get("proof_steps", [])
    if not isinstance(steps, list):
        return report
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        step_ref = str(step.get("step_id") or f"step[{index}]")
        if not str(step.get("claim") or "").strip():
            fallback_claim = _first_nonempty_string(
                step.get("description"),
                step.get("summary"),
                step.get("statement"),
            )
            if fallback_claim:
                step["claim"] = fallback_claim
                report.append(
                    {
                        "artifact_id": artifact_id,
                        "path": f"payload.proof_steps[{index}].claim",
                        "repair": "filled_from_existing_step_text",
                        "step_id": step_ref,
                    }
                )
        if not str(step.get("justification") or "").strip():
            fallback_justification = _first_nonempty_string(
                step.get("rationale"),
                step.get("reason"),
                step.get("description"),
            )
            if fallback_justification:
                step["justification"] = fallback_justification
                report.append(
                    {
                        "artifact_id": artifact_id,
                        "path": f"payload.proof_steps[{index}].justification",
                        "repair": "filled_from_existing_step_text",
                        "step_id": step_ref,
                    }
                )
        if "evidence_refs" not in step:
            step["evidence_refs"] = []
            report.append(
                {
                    "artifact_id": artifact_id,
                    "path": f"payload.proof_steps[{index}].evidence_refs",
                    "repair": "filled_empty_list",
                    "step_id": step_ref,
                }
            )
    return report


def _repair_optional_list_field(
    payload: dict[str, Any],
    *,
    artifact_id: str,
    field: str,
    prefix: str,
) -> list[dict[str, Any]]:
    if field not in payload:
        return []
    value = payload.get(field)
    if isinstance(value, list):
        return []
    if value is None:
        payload[field] = []
        repair = "filled_empty_list"
    else:
        payload[field] = [value]
        repair = "wrapped_value_as_list"
    return [
        {
            "artifact_id": artifact_id,
            "path": f"{prefix}.{field}",
            "repair": repair,
        }
    ]


def _normalize_payload_provenance_labels(payload: dict[str, Any], *, artifact_id: str) -> list[dict[str, Any]]:
    report: list[dict[str, Any]] = []

    def visit(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}" if path else str(key)
                if key == "provenance_label" or key == "final_label":
                    normalized = _canonical_provenance_label(child)
                    if normalized is not None and normalized != child:
                        value[key] = normalized
                        report.append(
                            {
                                "artifact_id": artifact_id,
                                "path": child_path,
                                "repair": "normalized_provenance_label",
                            }
                        )
                else:
                    visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]")

    visit(payload, "payload")
    return report


def _canonical_provenance_label(value: Any) -> str | None:
    raw = str(value or "").strip()
    normalized = raw.lower().replace("-", "_").replace(" ", "_")
    mapping = {
        "lkb_supported": str(ProvenanceLabel.LKB_SUPPORTED),
        "externally_sourced": str(ProvenanceLabel.EXTERNALLY_SOURCED),
        "original_reasoning": str(ProvenanceLabel.ORIGINAL_REASONING),
        "conjectural": str(ProvenanceLabel.CONJECTURAL),
        "unverified": str(ProvenanceLabel.UNVERIFIED),
    }
    return mapping.get(normalized)


def _first_nonempty_string(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _normalize_host_wait_result(
    result: HostSubagentWaitResult | WorkerExecutionResult | dict[str, Any] | list[dict[str, Any]] | None,
) -> tuple[HostSubagentStatus, list[dict[str, Any]], str]:
    if isinstance(result, HostSubagentWaitResult):
        return result.status, list(result.output_artifacts), result.message
    if isinstance(result, WorkerExecutionResult):
        status = (
            HostSubagentStatus.COMPLETED
            if result.status == WorkerExecutionStatus.COMPLETED
            else HostSubagentStatus.TIMED_OUT
        )
        return status, list(result.output_artifacts), result.message
    if isinstance(result, list) and all(isinstance(item, dict) for item in result):
        return HostSubagentStatus.COMPLETED, result, "Host wait callback returned worker artifacts."
    if isinstance(result, dict):
        if "artifact_type" in result:
            return HostSubagentStatus.COMPLETED, [result], "Host wait callback returned one worker artifact."
        raw_status = str(result.get("status") or HostSubagentStatus.COMPLETED)
        try:
            status = HostSubagentStatus(raw_status)
        except ValueError as exc:
            raise UniLabValidationError(f"invalid host subagent wait status: {raw_status}") from exc
        artifacts = result.get("output_artifacts", [])
        if not isinstance(artifacts, list) or not all(isinstance(item, dict) for item in artifacts):
            raise UniLabValidationError("host wait output_artifacts must be a list of artifact objects")
        return status, artifacts, str(result.get("message") or "")
    if result is None:
        return HostSubagentStatus.COMPLETED, [], ""
    raise UniLabValidationError("unsupported host subagent wait result")


def _parse_codex_artifact_response(text: str) -> list[dict[str, Any]]:
    raw = text.strip()
    if raw.startswith("```") and raw.endswith("```"):
        lines = raw.splitlines()
        raw = "\n".join(lines[1:-1]).strip()
    data = json.loads(raw)
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        return data
    raise UniLabValidationError("Codex CLI final response must be one artifact object or a non-empty artifact array")


def _validate_executor_artifacts(
    *,
    state: Any,
    task: dict[str, Any],
    artifacts: list[dict[str, Any]],
) -> None:
    from .controller import validate_worker_output_for_task

    ledger_data = state.ledger.to_dict()
    known_ids = {
        str(artifact.get("artifact_id") or "")
        for artifact in ledger_data.get("artifacts", [])
        if isinstance(artifact, dict)
    }
    known_ids.update(str(artifact.get("artifact_id") or "") for artifact in artifacts)
    lkb_evidence_ids = {
        str(artifact.get("artifact_id") or "")
        for artifact in ledger_data.get("artifacts", [])
        if isinstance(artifact, dict)
        and str(artifact.get("artifact_type") or "") == str(ArtifactType.EVIDENCE)
        and str(artifact.get("payload", {}).get("kind") or "") in {
            str(EvidenceKind.LKB_STATEMENT),
            str(EvidenceKind.LKB_PROOF),
        }
    }
    for artifact in artifacts:
        validate_worker_output_for_task(
            task_artifact=task,
            output_artifact=artifact,
            known_artifact_ids=known_ids,
            lkb_evidence_ids=lkb_evidence_ids,
        )


def _codex_worker_environment() -> dict[str, str]:
    """Use the caller's CLI setup and preserve its sandbox and authentication settings."""
    environment = dict(os.environ)
    environment["NO_COLOR"] = "1"
    environment.setdefault("TERM", "dumb")
    return environment


def _codex_cli_failure_kind(stderr: str, stdout: str = "") -> str:
    text = f"{stderr}\n{stdout}".lower()
    if "readonly database" in text or "attempt to write a readonly database" in text:
        return "codex_state_readonly"
    if "network" in text or "error sending request" in text:
        return "codex_network_unavailable"
    if "timed out" in text or "timeout" in text:
        return "codex_timeout"
    return ""


def _output_snippet(value: Any, *, limit: int = 1000) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    return text.replace("\x1b", "").strip()[:limit]


def _select_supervisor_fallback(spawn_request: dict[str, Any]) -> dict[str, Any]:
    artifacts = spawn_request.get("fallback_output_artifacts", [])
    if not isinstance(artifacts, list) or not artifacts:
        raise UniLabValidationError("host supervisor timeout requires fallback_output_artifacts")
    selected: Any = None
    expected_types = spawn_request.get("expected_output_artifact_types", [])
    if isinstance(expected_types, list):
        for expected_type in expected_types:
            selected = next(
                (
                    artifact
                    for artifact in artifacts
                    if isinstance(artifact, dict)
                    and str(artifact.get("artifact_type") or "") == str(expected_type)
                ),
                None,
            )
            if selected is not None:
                break
    if selected is None:
        selected = artifacts[0]
    if not isinstance(selected, dict):
        raise UniLabValidationError("host supervisor fallback artifact must be an object")
    fallback = deepcopy(selected)
    payload = fallback.setdefault("payload", {})
    if isinstance(payload, dict):
        payload.setdefault("worker_execution_mode", str(WorkerExecutionMode.SPAWNED_SUBAGENT))
        payload.setdefault("supervisor_fallback", True)
    return fallback


def _artifacts_include_fallback(artifacts: list[dict[str, Any]]) -> bool:
    for artifact in artifacts:
        if str(artifact.get("artifact_id") or "").startswith("fallback-"):
            return True
        payload = artifact.get("payload", {})
        if isinstance(payload, dict) and bool(payload.get("supervisor_fallback")):
            return True
    return False


def _host_agent_id(agent_handle: Any) -> str:
    if isinstance(agent_handle, dict):
        return str(agent_handle.get("agent_id") or agent_handle.get("id") or "")
    return str(getattr(agent_handle, "agent_id", "") or getattr(agent_handle, "id", "") or agent_handle or "")


def _coerce_spawned_result(
    result: WorkerExecutionResult | dict[str, Any] | list[dict[str, Any]] | None,
    *,
    scheduled: dict[str, Any],
) -> WorkerExecutionResult:
    if isinstance(result, WorkerExecutionResult):
        output_artifacts = list(result.output_artifacts)
        if result.status == WorkerExecutionStatus.COMPLETED and not output_artifacts:
            output_artifacts = _load_scheduled_output_if_present(scheduled)
        if result.status == WorkerExecutionStatus.COMPLETED and not output_artifacts:
            raise UniLabValidationError("spawned_subagent executor completed without worker output artifacts")
        return WorkerExecutionResult(
            status=result.status,
            worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
            output_artifacts=output_artifacts,
            awaiting_task_id=result.awaiting_task_id or _scheduled_task_id(scheduled),
            message=result.message,
        )
    if result is None:
        output_artifacts = _load_scheduled_output_if_present(scheduled)
        if output_artifacts:
            return WorkerExecutionResult(
                status=WorkerExecutionStatus.COMPLETED,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                output_artifacts=output_artifacts,
                message="Spawned subagent wrote bounded worker-output JSON.",
            )
        return _awaiting_spawned_subagent_result(
            scheduled=scheduled,
            message="Spawned subagent did not return or write worker-output JSON yet.",
        )
    if isinstance(result, dict):
        output_artifacts = [result]
    elif isinstance(result, list) and all(isinstance(item, dict) for item in result):
        output_artifacts = result
    else:
        raise UniLabValidationError("spawned_subagent executor must return worker artifacts or WorkerExecutionResult")
    if not output_artifacts:
        raise UniLabValidationError("spawned_subagent executor returned no worker output artifacts")
    return WorkerExecutionResult(
        status=WorkerExecutionStatus.COMPLETED,
        worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
        output_artifacts=output_artifacts,
        message="Spawned subagent returned bounded worker artifacts.",
    )


def _awaiting_spawned_subagent_result(*, scheduled: dict[str, Any], message: str) -> WorkerExecutionResult:
    return WorkerExecutionResult(
        status=WorkerExecutionStatus.AWAITING_WORKER_OUTPUT,
        worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
        awaiting_task_id=_scheduled_task_id(scheduled),
        message=message,
    )


def _load_scheduled_output_if_present(scheduled: dict[str, Any]) -> list[dict[str, Any]]:
    output_path = Path(str(scheduled.get("expected_output_path") or ""))
    if output_path.exists():
        return load_worker_output(output_path)
    return []


def _scheduled_task_id(scheduled: dict[str, Any]) -> str:
    return str(scheduled.get("spawn_request", {}).get("task_id") or "")


def _lkb_evidence_ids(state: Any, *, kinds: set[EvidenceKind] | None = None) -> list[str]:
    accepted_kinds = {str(kind) for kind in (kinds or {EvidenceKind.LKB_STATEMENT, EvidenceKind.LKB_PROOF})}
    return [
        str(artifact.get("artifact_id"))
        for artifact in state.ledger.by_type(ArtifactType.EVIDENCE)
        if artifact.get("payload", {}).get("kind") in accepted_kinds
    ]


def _lkb_evidence_records(
    state: Any,
    *,
    claim_id: str | None = None,
    kinds: set[EvidenceKind] | None = None,
) -> list[dict[str, Any]]:
    accepted_kinds = {str(kind) for kind in (kinds or {EvidenceKind.LKB_STATEMENT, EvidenceKind.LKB_PROOF})}
    records: list[dict[str, Any]] = []
    for artifact in state.ledger.by_type(ArtifactType.EVIDENCE):
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        if payload.get("kind") not in accepted_kinds:
            continue
        if claim_id is not None and str(payload.get("claim_id") or "") != claim_id:
            continue
        records.append(
            {
                "artifact_id": str(artifact.get("artifact_id") or ""),
                "claim_id": str(payload.get("claim_id") or ""),
                "kind": str(payload.get("kind") or ""),
                "source_qualified_item_id": str(payload.get("source_qualified_item_id") or ""),
                "supports": str(payload.get("supports") or ""),
            }
        )
    return records


def _lkb_evidence_ids_for_claim(
    state: Any,
    claim_id: str,
    *,
    kinds: set[EvidenceKind] | None = None,
) -> list[str]:
    return [record["artifact_id"] for record in _lkb_evidence_records(state, claim_id=claim_id, kinds=kinds)]


def _external_evidence_ids_for_claim(state: Any, claim_id: str) -> list[str]:
    ids: list[str] = []
    for artifact in state.ledger.by_type(ArtifactType.EVIDENCE):
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        if payload.get("kind") != str(EvidenceKind.EXTERNAL_SOURCE):
            continue
        if str(payload.get("claim_id") or "") != claim_id:
            continue
        artifact_id = str(artifact.get("artifact_id") or "")
        if artifact_id:
            ids.append(artifact_id)
    return ids


def _latest_payload(state: Any, artifact_type: ArtifactType) -> dict[str, Any]:
    artifacts = state.ledger.by_type(artifact_type)
    if not artifacts:
        return {}
    payload = artifacts[-1].get("payload", {})
    return payload if isinstance(payload, dict) else {}


def _fallback_required_lemma_lkb_evidence_outputs(
    state: Any,
    *,
    task_id: str,
    retrieval_targets: list[Any],
) -> list[dict[str, Any]]:
    context_pack_path = getattr(state, "lkb_context_pack_path", None)
    if not retrieval_targets or not isinstance(context_pack_path, Path) or not context_pack_path.exists():
        return []
    outputs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for target_index, target in enumerate(retrieval_targets, start=1):
        if not isinstance(target, dict):
            continue
        if str(target.get("target_type") or "") != "required_lemma":
            continue
        lemma_id = str(target.get("lemma_id") or f"lemma-{target_index}").strip()
        query = str(target.get("query") or target.get("statement") or "").strip()
        if not query:
            continue
        refs = evidence_refs_from_context_pack_metadata(
            claim_id=lemma_id,
            query=query,
            context_pack_path=context_pack_path,
            evidence_id_prefix=f"evidence-{task_id}-{_slug(lemma_id)}",
            limit=3,
            desired_dependency_roles=["lemma", "theorem", "definition", "proof"],
            required_item_types=["lemma", "theorem", "proposition", "definition"],
            supports="required lemma metadata match",
        )
        for ref in refs:
            item_id = str(ref.source_qualified_item_id or "").strip()
            key = (lemma_id, item_id, str(ref.kind))
            if item_id and key not in seen:
                seen.add(key)
                outputs.append(ref.artifact().to_dict())
    return outputs


def _fallback_proposition_lkb_evidence_outputs(state: Any, *, task_id: str) -> list[dict[str, Any]]:
    context_pack_path = getattr(state, "lkb_context_pack_path", None)
    proposition = getattr(state, "proposition", None)
    if not isinstance(context_pack_path, Path) or not context_pack_path.exists() or proposition is None:
        return []
    query = " ".join(
        part
        for part in [
            str(getattr(proposition, "title", "") or ""),
            str(getattr(proposition, "statement", "") or ""),
            " ".join(str(item) for item in getattr(proposition, "keywords", []) or []),
        ]
        if part
    ).strip()
    refs = evidence_refs_from_context_pack_metadata(
        claim_id=str(getattr(proposition, "proposition_id", "") or "campaign-target"),
        query=query,
        context_pack_path=context_pack_path,
        evidence_id_prefix=f"evidence-{task_id}-target",
        limit=3,
        desired_dependency_roles=["theorem", "lemma", "definition", "proof"],
        required_item_types=["theorem", "lemma", "proposition", "definition"],
        supports="campaign target metadata match",
    )
    return [ref.artifact().to_dict() for ref in refs]


def _latest_literature_payload(state: Any) -> dict[str, Any]:
    return _latest_payload(state, ArtifactType.LITERATURE_SEARCH)


def _literature_lead_refs(state: Any, *, limit: int = 5) -> list[str]:
    payload = _latest_literature_payload(state)
    leads = payload.get("reading_leads", [])
    if not isinstance(leads, list):
        return []
    refs: list[str] = []
    for index, lead in enumerate(leads, start=1):
        if not isinstance(lead, dict):
            continue
        ref = str(lead.get("lead_id") or lead.get("candidate_id") or f"reading-lead-{index}").strip()
        if ref:
            refs.append(ref)
    return refs[:limit]


def _literature_lead_next_actions(state: Any, *, limit: int = 5) -> list[dict[str, str]]:
    payload = _latest_literature_payload(state)
    leads = payload.get("reading_leads", [])
    if not isinstance(leads, list):
        return []
    actions: list[dict[str, str]] = []
    for index, lead in enumerate(leads, start=1):
        if not isinstance(lead, dict):
            continue
        lead_id = str(lead.get("lead_id") or lead.get("candidate_id") or f"reading-lead-{index}").strip()
        title = str(lead.get("title_or_query") or lead.get("title") or lead_id).strip()
        possible_use = str(lead.get("possible_use") or "background").strip()
        instructions = str(lead.get("reading_instructions") or "Inspect this lead without copying source text.").strip()
        actions.append(
            {
                "lead_id": lead_id,
                "title_or_query": title,
                "possible_use": possible_use,
                "action": instructions,
                "status": "unverified_research_context",
            }
        )
    return actions[:limit]


def _blocking_objections(state: Any) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    for artifact in state.ledger.by_type(ArtifactType.OBJECTION):
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        severity = str(payload.get("severity") or "")
        if severity in {"blocking", "high"}:
            blockers.append(payload)
    return blockers


def _counterexample_statuses(state: Any) -> set[str]:
    statuses: set[str] = set()
    for artifact in state.ledger.by_type(ArtifactType.COUNTEREXAMPLE):
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        status = str(payload.get("status") or "")
        if status:
            statuses.add(status)
    return statuses


def _literature_review_labels(state: Any) -> set[str]:
    labels: set[str] = set()
    for artifact in state.ledger.by_type(ArtifactType.OBJECTION):
        payload = artifact.get("payload", {}) if isinstance(artifact.get("payload"), dict) else {}
        review = payload.get("literature_candidate_review")
        if not isinstance(review, dict):
            continue
        outcomes = review.get("candidate_outcomes", [])
        if not isinstance(outcomes, list):
            continue
        for outcome in outcomes:
            if isinstance(outcome, dict) and str(outcome.get("review_label") or ""):
                labels.add(str(outcome.get("review_label")))
    return labels


def _proof_diagnostics(
    *,
    evidence_ids: list[str],
    lkb_statement_ids: list[str],
    lkb_proof_ids: list[str],
    blocking_objections: list[dict[str, Any]],
    counterexample_statuses: set[str],
    literature_review_labels: set[str],
    literature_lead_refs: list[str],
    is_revision: bool,
) -> list[str]:
    diagnostics: list[str] = []
    if not evidence_ids:
        diagnostics.append("No dereferenced LKB statement/proof evidence refs are available for a proof attempt.")
    elif not lkb_statement_ids or not lkb_proof_ids:
        diagnostics.append("LKB evidence is incomplete; both statement and proof refs are needed before proof certification.")
    if blocking_objections:
        diagnostics.append("A blocking/high-severity objection must be resolved before this route can be certified.")
    if counterexample_statuses & {"candidate", "verified", "blocked"}:
        diagnostics.append("Counterexample or obstruction signals block proof certification until reviewed by a referee.")
    if literature_review_labels & {"same_claim", "variant", "counterexample_lead"}:
        diagnostics.append("Literature review labels require novelty, assumption, or obstruction follow-up before certification.")
    if literature_lead_refs:
        diagnostics.append(
            "Literature reading leads are available as non-authoritative research context and should be inspected before certification."
        )
    if is_revision:
        diagnostics.append("Revision pass localized remaining proof gaps but still requires a real proof worker or human review.")
    if not diagnostics:
        diagnostics.append("Local fallback can organize evidence and gaps, but cannot certify the mathematical derivation.")
    return diagnostics


def _proof_required_lemmas(
    *,
    has_evidence: bool,
    has_lkb_proof: bool,
    has_blocker: bool,
    has_literature_leads: bool,
    is_revision: bool,
) -> list[str]:
    required: list[str] = []
    if not has_evidence:
        required.append("dereferenced LKB statement/proof evidence refs")
    elif not has_lkb_proof:
        required.append("dereferenced LKB proof evidence ref")
    if has_blocker:
        required.append("resolved blocker before proof continuation")
    if has_literature_leads:
        required.append("inspection of literature reading leads without treating them as evidence")
    required.append("checked derivation by real proof worker or human reviewer")
    if is_revision:
        required.append("final referee review after revised derivation")
    return required


def _proof_signal_summary(
    *,
    blocking_objections: list[dict[str, Any]],
    counterexample_statuses: set[str],
    literature_review_labels: set[str],
) -> str:
    signals: list[str] = []
    if blocking_objections:
        signals.append("blocking/high-severity objections are present")
    if counterexample_statuses:
        signals.append(f"counterexample statuses: {', '.join(sorted(counterexample_statuses))}")
    if literature_review_labels:
        signals.append(f"literature review labels: {', '.join(sorted(literature_review_labels))}")
    return "; ".join(signals) if signals else "No blocking objection or counterexample signal is present in local metadata."


def _referee_decision(
    state: Any,
    *,
    evidence_ids: list[str],
) -> tuple[str, str, list[str], list[str]]:
    latest_proof = _latest_payload(state, ArtifactType.PROOF_ATTEMPT)
    proof_status = str(latest_proof.get("status") or "")
    proof_diagnostics = latest_proof.get("failure_diagnostics", [])
    proof_steps = latest_proof.get("proof_steps", [])
    cited_evidence_refs = _proof_cited_evidence_refs(latest_proof)
    target_claim_id = str(getattr(state.proposition, "proposition_id", "") or "")
    target_evidence_ids = set(_lkb_evidence_ids_for_claim(state, target_claim_id))
    target_proof_ids = set(_lkb_evidence_ids_for_claim(state, target_claim_id, kinds={EvidenceKind.LKB_PROOF}))
    accepted_cited_refs = sorted(target_evidence_ids.intersection(cited_evidence_refs))
    blocking_objections = _blocking_objections(state)
    counterexample_statuses = _counterexample_statuses(state)
    literature_review_labels = _literature_review_labels(state)
    blocking_issues: list[str] = []

    if "verified" in counterexample_statuses:
        return (
            "refuted",
            "A verified counterexample artifact is present, so the route cannot be accepted.",
            [],
            ["Verified counterexample artifact present."],
        )
    if counterexample_statuses & {"candidate", "blocked"}:
        return (
            "blocked",
            "A counterexample or obstruction signal blocks proof certification until reviewed.",
            [],
            ["Counterexample/obstruction signal present."],
        )
    if blocking_objections:
        blocking_issues = [str(item.get("summary") or "Blocking objection present.") for item in blocking_objections]
        if state.first_referee_seen:
            return (
                "needs_human_decision",
                "A blocking or high-severity objection persisted after autonomous follow-up.",
                ["definition_assumption_auditor", "human_mathematical_review"],
                blocking_issues,
            )
        return (
            "needs_assumption_change",
            "A blocking or high-severity objection requires definition/assumption repair before proof continuation.",
            ["definition_assumption_auditor", "referee"],
            blocking_issues,
        )
    if not accepted_cited_refs:
        return (
            "needs_more_evidence",
            "No proof-cited, target-aligned dereferenced LKB statement/proof evidence refs are available for referee certification.",
            ["lkb_retrieval_dereference_worker", "referee"],
            ["No proof-cited, target-aligned dereferenced LKB statement/proof evidence was available."],
        )
    if not target_proof_ids:
        issue = "Target-aligned LKB statement refs exist, but no target-aligned LKB proof refs are available for certification."
        return (
            "needs_more_evidence",
            "The proof attempt cites target-aligned LKB statement evidence, but certification needs proof evidence or an explicit derivation.",
            ["lkb_retrieval", "proof_revision", "referee"],
            [issue],
        )
    if proof_status == "complete" and not proof_diagnostics and not _has_unverified_step(proof_steps):
        return (
            "proved",
            "The latest proof attempt is complete, cites known evidence where needed, and has no unverified steps.",
            [],
            [],
        )
    if literature_review_labels & {"same_claim", "variant", "counterexample_lead"} and not state.first_referee_seen:
        return (
            "inconclusive",
            "Literature metadata raised novelty, variant, or obstruction follow-up signals before certification.",
            ["skeptic_worker", "definition_assumption_auditor", "counterexample_worker", "proof_revision"],
            [],
        )
    if not state.first_referee_seen:
        return (
            "inconclusive",
            "The campaign has organized evidence and objections, but the local fallback proof is not certifiable.",
            ["proof_revision", "final_referee_review"],
            [],
        )
    return (
        "needs_human_decision",
        "The autonomous local fallback run localized remaining gaps, but cannot certify the derivation without a real proof worker or human review.",
        ["real_subagent_proof_worker", "human_mathematical_review"],
        [],
    )


def _has_unverified_step(proof_steps: Any) -> bool:
    if not isinstance(proof_steps, list):
        return True
    for step in proof_steps:
        if not isinstance(step, dict):
            return True
        label = str(step.get("provenance_label") or "")
        if label.lower().replace("-", "_").replace(" ", "_") == "unverified":
            return True
    return False


def _classify_literature_candidate(candidate: dict[str, Any], *, proposition: Any) -> str:
    title_terms = set(_search_terms(str(candidate.get("title") or ""), []))
    target_terms = set(_search_terms(str(proposition.title or proposition.statement or ""), proposition.keywords))
    target_acronyms = {
        acronym
        for acronym in (_acronym(str(keyword)) for keyword in proposition.keywords)
        if acronym
    }
    matched_terms = {
        _normalize_token(str(term))
        for term in candidate.get("matched_terms", [])
        if _normalize_token(str(term))
    } if isinstance(candidate.get("matched_terms"), list) else set()
    query_terms = set(_search_terms(str(candidate.get("query_source") or ""), []))
    relevance_score = _numeric_score(candidate.get("relevance_score"))
    risk_terms = {"counterexample", "failure", "fails", "obstruction", "negative", "independence"}
    variant_terms = {"variant", "generalization", "extension", "weaker", "stronger", "hypothesis", "assumption"}
    relation_terms = {"implies", "equivalent", "equivalence", "characterization", "characterizes"}
    overlap = (title_terms | matched_terms | query_terms) & target_terms
    searchable_terms = title_terms | query_terms
    acronym_overlap = title_terms & target_acronyms
    if searchable_terms & risk_terms:
        return "counterexample_lead"
    if target_terms and target_terms.issubset(title_terms) and relevance_score >= 8:
        return "same_claim"
    if acronym_overlap and searchable_terms & relation_terms and relevance_score >= 7:
        return "variant"
    if relevance_score >= 8 and (len(overlap) >= 2 or searchable_terms & variant_terms):
        return "variant"
    if relevance_score >= 5 or overlap:
        return "background"
    return "noise"


def _literature_candidate_rationale(candidate: dict[str, Any], *, review_label: str) -> str:
    relevance_score = _numeric_score(candidate.get("relevance_score"))
    matched_terms = candidate.get("matched_terms", [])
    matched_count = len(matched_terms) if isinstance(matched_terms, list) else 0
    return (
        f"Metadata-only classification used title/query overlap, {matched_count} matched terms, "
        f"and relevance score {relevance_score}; assigned label {review_label}."
    )


def _assumption_gaps(proposition: Any) -> list[str]:
    gaps: list[str] = []
    if not proposition.assumptions:
        gaps.append("No explicit assumptions were provided for the campaign target.")
    if not proposition.domain or str(proposition.domain).lower() == "unknown":
        gaps.append("Target domain is unknown, so notation and background conventions are underspecified.")
    if proposition.source_constraints:
        gaps.append("Source constraints are present and must be checked against every evidence ref.")
    return gaps


def _definition_risks(proposition: Any) -> list[str]:
    terms = set(_search_terms(proposition.title or proposition.statement, proposition.keywords))
    risk_terms = {
        "canonical",
        "closure",
        "compact",
        "complete",
        "dense",
        "embedding",
        "finite",
        "generic",
        "ideal",
        "limit",
        "measurable",
        "normal",
        "regular",
        "rank",
        "stationary",
        "unique",
    }
    risks = [f"Definition-sensitive term appears in metadata: {term}" for term in sorted(terms & risk_terms)]
    if not risks:
        risks.append("No high-risk definition terms were detected from title/keyword metadata.")
    return risks


def _evidence_alignment(
    *,
    evidence_ids: list[str],
    lkb_statement_ids: list[str],
    lkb_proof_ids: list[str],
) -> dict[str, Any]:
    return {
        "lkb_statement_ref_count": len(lkb_statement_ids),
        "lkb_proof_ref_count": len(lkb_proof_ids),
        "has_statement_and_proof_refs": bool(lkb_statement_ids and lkb_proof_ids),
        "evidence_refs": evidence_ids,
    }


def _evidence_alignment_for_claim(
    state: Any,
    *,
    claim_id: str,
    cited_evidence_refs: list[str],
) -> dict[str, Any]:
    statement_ids = _lkb_evidence_ids_for_claim(state, claim_id, kinds={EvidenceKind.LKB_STATEMENT})
    proof_ids = _lkb_evidence_ids_for_claim(state, claim_id, kinds={EvidenceKind.LKB_PROOF})
    evidence_ids = sorted(set(statement_ids + proof_ids))
    cited = sorted(set(cited_evidence_refs))
    return {
        "claim_id": claim_id,
        "lkb_statement_ref_count": len(statement_ids),
        "lkb_proof_ref_count": len(proof_ids),
        "has_statement_ref": bool(statement_ids),
        "has_proof_ref": bool(proof_ids),
        "has_statement_and_proof_refs": bool(statement_ids and proof_ids),
        "evidence_refs": evidence_ids,
        "cited_evidence_refs": cited,
        "uncited_evidence_refs": [ref for ref in evidence_ids if ref not in set(cited)],
    }


def _lemma_evidence_alignments(state: Any, *, lemma_targets: list[Any]) -> list[dict[str, Any]]:
    alignments: list[dict[str, Any]] = []
    for index, target in enumerate(lemma_targets, start=1):
        lemma_id = ""
        statement = ""
        if isinstance(target, dict):
            lemma_id = str(target.get("lemma_id") or target.get("claim_id") or f"lemma-{index}").strip()
            statement = str(target.get("statement") or target.get("query") or target.get("statement_shape") or "").strip()
        else:
            lemma_id = f"lemma-{index}"
            statement = str(target or "").strip()
        alignment = _evidence_alignment_for_claim(state, claim_id=lemma_id, cited_evidence_refs=[])
        alignment["lemma_id"] = lemma_id
        alignment["statement_shape"] = statement
        alignment["cited_evidence_refs"] = alignment["evidence_refs"]
        alignment["uncited_evidence_refs"] = []
        alignments.append(alignment)
    return alignments


def _proof_cited_evidence_refs(proof_payload: dict[str, Any]) -> set[str]:
    refs: set[str] = set()
    for value in proof_payload.get("evidence_refs", []):
        if isinstance(value, str) and value:
            refs.add(value)
    proof_steps = proof_payload.get("proof_steps", [])
    if isinstance(proof_steps, list):
        for step in proof_steps:
            if not isinstance(step, dict):
                continue
            for value in step.get("evidence_refs", []):
                if isinstance(value, str) and value:
                    refs.add(value)
    return refs


def _referee_evidence_review(state: Any) -> tuple[list[str], list[str]]:
    latest_proof = _latest_payload(state, ArtifactType.PROOF_ATTEMPT)
    cited_refs = _proof_cited_evidence_refs(latest_proof)
    target_claim_id = str(getattr(state.proposition, "proposition_id", "") or "")
    target_refs = set(_lkb_evidence_ids_for_claim(state, target_claim_id))
    all_refs = set(_lkb_evidence_ids(state))
    accepted = sorted(cited_refs.intersection(target_refs))
    rejected = sorted(all_refs - set(accepted))
    return accepted, rejected


def _audit_summary(
    *,
    assumption_gaps: list[str],
    definition_risks: list[str],
    literature_review_labels: set[str],
) -> str:
    if literature_review_labels & {"same_claim", "variant"}:
        return "Literature metadata indicates same-claim or variant risk; definition and assumption alignment must be reviewed."
    if assumption_gaps:
        return "Assumption audit found underspecified route metadata that should be resolved before certification."
    if definition_risks:
        return "Definition audit found metadata-level terms or conventions to check during proof review."
    return "Definition and assumption audit found no immediate metadata-level blocker."


def _audit_details(
    *,
    proposition: Any,
    assumption_gaps: list[str],
    definition_risks: list[str],
    evidence_alignment: dict[str, Any],
    literature_review_labels: set[str],
) -> list[str]:
    details = [
        f"Domain metadata: {proposition.domain or 'unknown'}.",
        f"Known assumptions count: {len(proposition.assumptions)}.",
        f"LKB statement refs: {evidence_alignment['lkb_statement_ref_count']}; LKB proof refs: {evidence_alignment['lkb_proof_ref_count']}.",
    ]
    details.extend(assumption_gaps[:3])
    details.extend(definition_risks[:3])
    if literature_review_labels:
        details.append(f"Literature review labels requiring route audit: {', '.join(sorted(literature_review_labels))}.")
    return details


def _audit_next_tasks(*, assumption_gaps: list[str], literature_review_labels: set[str]) -> list[str]:
    if literature_review_labels & {"same_claim", "variant"}:
        return ["definition_assumption_auditor", "skeptic_worker", "proof_revision"]
    if assumption_gaps:
        return ["assumption_review", "proof_attempt"]
    return ["proof_attempt", "skeptic_review"]


def _obstruction_leads(proposition: Any, *, literature_review_labels: set[str]) -> list[dict[str, str]]:
    leads: list[dict[str, str]] = []
    if "counterexample_lead" in literature_review_labels:
        leads.append(
            {
                "lead_type": "literature_counterexample_signal",
                "description": "Metadata-only literature review produced a counterexample lead label.",
                "confidence": "medium",
            }
        )
    if not proposition.assumptions:
        leads.append(
            {
                "lead_type": "missing_assumptions",
                "description": "Search for failures under weakened or implicit assumptions.",
                "confidence": "low",
            }
        )
    if not leads:
        leads.append(
            {
                "lead_type": "boundary_case",
                "description": "Check boundary cases and degenerate instances before accepting the proof route.",
                "confidence": "low",
            }
        )
    return leads


def _counterexample_search_strategy(proposition: Any, *, obstruction_leads: list[dict[str, str]]) -> list[str]:
    terms = _search_terms(proposition.title or proposition.statement, proposition.keywords)
    focus = ", ".join(terms[:5]) if terms else "target metadata"
    return [
        f"Use metadata terms ({focus}) to enumerate boundary and degenerate cases.",
        "Test whether each explicit assumption is necessary by weakening or removing it.",
        *[f"Follow obstruction lead: {lead['lead_type']}." for lead in obstruction_leads[:3]],
    ]


def _counterexample_repairs(obstruction_leads: list[dict[str, str]]) -> list[str]:
    repairs = []
    for lead in obstruction_leads:
        lead_type = str(lead.get("lead_type") or "")
        if lead_type == "missing_assumptions":
            repairs.append("State the missing assumptions explicitly before proof continuation.")
        elif lead_type == "literature_counterexample_signal":
            repairs.append("Route candidate through counterexample worker and referee before proof continuation.")
    return repairs


def _skeptic_summary(
    *,
    proof_status: str,
    unverified_count: int,
    counterexample_statuses: set[str],
) -> str:
    if counterexample_statuses & {"candidate", "verified", "blocked"}:
        return "Skeptic found obstruction signals that prevent proof acceptance."
    if unverified_count:
        return "Skeptic found unverified proof steps that require revision or stronger worker review."
    return f"Skeptic reviewed proof status {proof_status} and found no metadata-level blocker."


def _skeptic_details(
    *,
    proof_diagnostics: list[Any],
    unverified_count: int,
    counterexample_statuses: set[str],
) -> list[str]:
    details = [
        f"Unverified proof steps: {unverified_count}.",
        f"Counterexample statuses: {', '.join(sorted(counterexample_statuses)) or 'none'}.",
    ]
    details.extend(str(item) for item in proof_diagnostics[:4])
    if not proof_diagnostics:
        details.append("No proof diagnostics were reported, but local fallback cannot certify the derivation.")
    return details


def _skeptic_next_tasks(*, unverified_count: int, counterexample_statuses: set[str]) -> list[str]:
    if counterexample_statuses & {"candidate", "verified", "blocked"}:
        return ["counterexample_worker", "referee"]
    if unverified_count:
        return ["proof_revision", "full_referee_or_human_review"]
    return ["referee"]


def _unverified_step_count(proof_steps: Any) -> int:
    if not isinstance(proof_steps, list):
        return 1
    count = 0
    for step in proof_steps:
        if not isinstance(step, dict):
            count += 1
            continue
        label = str(step.get("provenance_label") or "")
        if label.lower().replace("-", "_").replace(" ", "_") == "unverified":
            count += 1
    return count


def _numeric_score(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _normalize_token(value: str) -> str:
    return "".join(ch.lower() for ch in value if ch.isalnum())


def _safe_context_pack_id(path: Path | None) -> str:
    if path is None:
        return "local-private-lkb-context-pack"
    return f"local-private-{_slug(path.name)}"


def _search_terms(title: str, keywords: list[str]) -> list[str]:
    seen: set[str] = set()
    terms: list[str] = []
    for raw in [title, *keywords]:
        for token in str(raw).replace("_", " ").replace("-", " ").split():
            cleaned = "".join(ch.lower() for ch in token if ch.isalnum())
            is_acronym = token.isupper() and len(cleaned) >= 2
            if (len(cleaned) < 3 and not is_acronym) or cleaned in seen:
                continue
            seen.add(cleaned)
            terms.append(cleaned)
    return terms


def _acronym(value: str) -> str:
    stopwords = {"a", "an", "the", "of", "on", "for", "to", "and", "or", "in", "with"}
    letters = [
        term[0]
        for term in _search_terms(value, [])
        if term not in stopwords
    ]
    return "".join(letters) if len(letters) >= 2 else ""


def _slug(value: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "-" for ch in value)[:80].strip("-") or "target"
