import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from scripts.unilab_append_artifact import main as append_artifact_main
from scripts.unilab_init_ledger import main as init_ledger_main
from scripts.unilab_mark_route_status import main as mark_route_status_main
from scripts.unilab_mark_task_status import main as mark_task_status_main
from scripts.unilab_status import main as status_main
from unilab.ledger import ProofLedger
from unilab.lkb import context_pack_evidence_ref, dereferenced_lkb_evidence_ref
from unilab.projections import ProjectionBuilder, compact_research_memory
from unilab.schema import (
    ActorType,
    Artifact,
    ArtifactType,
    EvidenceKind,
    EvidenceRef,
    ProvenanceLabel,
    Route,
    RouteStatus,
    Task,
    TaskGraph,
    TaskStatus,
    Verdict,
)
from unilab.status import summarize_ledger
from unilab.templates import build_artifact_template
from unilab.validation import UniLabValidationError


class UniLabCoreTests(unittest.TestCase):
    def test_ledger_appends_routes_tasks_and_verdicts(self):
        ledger = ProofLedger()
        route = Route(
            proposition_id="prop-1",
            kind="proof",
            title="Direct route",
            rationale="Try the direct argument first.",
        )
        task = Task(
            route_id=route.route_id,
            kind="proof_attempt",
            objective="Prove the core implication.",
            owner="proof-worker",
            assigned_worker_type="proof",
        )
        verdict = Verdict(
            referee="referee-1",
            target_type="route",
            target_id=route.route_id,
            status="inconclusive",
            rationale="No proof artifact has been submitted.",
            final_label=ProvenanceLabel.CONJECTURAL,
        )

        ledger.append(route.artifact())
        ledger.append(task.artifact())
        ledger.append(verdict.artifact())

        self.assertEqual(len(ledger.by_type(ArtifactType.ROUTE)), 1)
        self.assertEqual(len(ledger.by_type(ArtifactType.TASK)), 1)
        self.assertEqual(len(ledger.by_type(ArtifactType.VERDICT)), 1)

    def test_ledger_round_trips_json(self):
        ledger = ProofLedger()
        ledger.append(
            Route(
                proposition_id="prop-1",
                kind="disproof",
                title="Counterexample route",
                rationale="Look for a counterexample.",
            ).artifact()
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            ledger.write_json(path)
            loaded = ProofLedger.read_json(path)

        self.assertEqual(loaded.artifacts[0]["artifact_type"], "route")

    def test_init_ledger_cli_writes_proposition_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            argv = [
                "unilab_init_ledger.py",
                "--proposition",
                "Every even square is divisible by four.",
                "--proposition-id",
                "prop-even-square",
                "--output",
                str(path),
            ]
            with mock.patch("sys.argv", argv):
                init_ledger_main()
            loaded = ProofLedger.read_json(path)

        self.assertEqual(loaded.artifacts[0]["artifact_type"], "proposition")
        self.assertEqual(loaded.artifacts[0]["payload"]["proposition_id"], "prop-even-square")

    def test_append_artifact_cli_validates_and_persists_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            artifact_path = Path(tmp) / "route.json"
            ledger = ProofLedger()
            ledger.append(
                Artifact(
                    artifact_id="prop-1",
                    artifact_type=ArtifactType.PROPOSITION,
                    created_by=ActorType.SYSTEM,
                    payload={
                        "proposition_id": "prop-1",
                        "statement": "Every even square is divisible by four.",
                        "status": "open",
                    },
                )
            )
            ledger.write_json(ledger_path)
            route = Route(
                proposition_id="prop-1",
                kind="proof",
                title="Direct route",
                rationale="Try the parity definition.",
                route_id="route-direct",
            )
            artifact_path.write_text(json.dumps(route.artifact().to_dict()), encoding="utf-8")

            argv = [
                "unilab_append_artifact.py",
                "--ledger",
                str(ledger_path),
                "--artifact-json",
                str(artifact_path),
            ]
            with mock.patch("sys.argv", argv):
                append_artifact_main()

            loaded = ProofLedger.read_json(ledger_path)
        self.assertEqual(len(loaded.by_type(ArtifactType.ROUTE)), 1)

    def test_summarize_ledger_counts_artifacts_and_statuses(self):
        ledger = ProofLedger()
        route = Route(
            proposition_id="prop-1",
            kind="proof",
            title="Direct route",
            rationale="Try the parity definition.",
            route_id="route-direct",
            status="proposed",
        )
        task = Task(
            route_id="route-direct",
            kind="proof_attempt",
            objective="Prove the parity implication.",
            owner="proof-worker",
            assigned_worker_type="proof",
            task_id="task-proof",
            status="pending",
        )
        ledger.append(route.artifact())
        ledger.append(task.artifact())

        summary = summarize_ledger(ledger.to_dict())

        self.assertEqual(summary["total_artifacts"], 2)
        self.assertEqual(summary["artifact_counts"]["route"], 1)
        self.assertEqual(summary["task_statuses"]["pending"], 1)
        self.assertEqual(summary["route_statuses"]["proposed"], 1)

    def test_summarize_ledger_projects_latest_task_status(self):
        ledger = ProofLedger()
        task = Task(
            route_id="route-direct",
            kind="proof_attempt",
            objective="Prove the parity implication.",
            owner="proof-worker",
            assigned_worker_type="proof",
            task_id="task-proof",
            status="pending",
        )
        ledger.append(task.artifact())
        ledger.append(
            TaskStatus(
                task_id="task-proof",
                status="completed",
                reason="Worker output appended.",
                output_refs=["proof-1"],
                status_id="task-status-1",
            ).artifact()
        )

        summary = summarize_ledger(ledger.to_dict())

        self.assertEqual(summary["task_statuses"], {"completed": 1})
        self.assertEqual(summary["tasks"][0]["status"], "completed")
        self.assertEqual(summary["tasks"][0]["output_refs"], ["proof-1"])

    def test_summarize_ledger_projects_latest_route_status(self):
        ledger = ProofLedger()
        route = Route(
            proposition_id="prop-1",
            kind="proof",
            title="Direct route",
            rationale="Try direct proof.",
            route_id="route-1",
        )
        ledger.append(route.artifact())
        ledger.append(
            RouteStatus(
                route_id="route-1",
                status="succeeded",
                verdict_refs=["verdict-1"],
                status_id="route-status-1",
            ).artifact()
        )

        summary = summarize_ledger(ledger.to_dict())

        self.assertEqual(summary["route_statuses"], {"succeeded": 1})
        self.assertEqual(summary["routes"][0]["status"], "succeeded")
        self.assertEqual(summary["routes"][0]["verdict_refs"], ["verdict-1"])

    def test_research_memory_projection_collects_generic_worker_signals(self):
        ledger = ProofLedger()
        route = Route(
            proposition_id="prop-1",
            kind="proof",
            title="Primary route",
            rationale="Try the direct implication.",
            route_id="route-1",
        ).artifact()
        proof = build_artifact_template(
            artifact_type="proof_attempt",
            route_id="route-1",
            target_claim_id="prop-1",
            artifact_id="proof-1",
        )
        proof["payload"].update(
            {
                "status": "blocked",
                "proof_steps": [
                    {
                        "step_id": "step-1",
                        "claim": "intermediate claim",
                        "justification": "uses accepted local evidence",
                        "evidence_refs": ["evidence-1"],
                        "provenance_label": "unverified",
                    }
                ],
                "required_lemmas": ["missing bridge lemma"],
                "failure_diagnostics": ["missing bridge lemma"],
            }
        )
        objection = build_artifact_template(
            artifact_type="objection",
            route_id="route-1",
            target_id="proof-1",
            artifact_id="objection-1",
        )
        objection["payload"].update({"summary": "missing bridge lemma", "details": ["check dependency"]})
        verdict = Verdict(
            referee="referee",
            target_type="route",
            target_id="route-1",
            status="inconclusive",
            rationale="Route needs repair.",
            final_label=ProvenanceLabel.CONJECTURAL,
            blocking_issues=["missing bridge lemma"],
            required_next_tasks=["proof_revision"],
            verdict_id="verdict-1",
        ).artifact()
        ledger.append(route)
        ledger.append(proof)
        ledger.append(objection)
        ledger.append(verdict)

        memory = ProjectionBuilder().build(ledger.to_dict()).research_memory
        digest = compact_research_memory(memory)

        self.assertEqual(memory["quality_signals"]["attempted_proof_count"], 1)
        self.assertEqual(memory["quality_signals"]["objection_count"], 1)
        self.assertEqual(memory["latest_required_actions"], ["proof_revision"])
        self.assertEqual(memory["proof_attempts"][0]["quality"]["uses_evidence_refs"], True)
        self.assertEqual(memory["recurring_blockers"][0]["text"], "missing bridge lemma")
        self.assertGreaterEqual(memory["recurring_blockers"][0]["count"], 2)
        self.assertEqual(digest["latest_proof_attempt_refs"], ["proof-1"])

    def test_summarize_ledger_projects_route_status_from_verdict(self):
        ledger = ProofLedger()
        route = Route(
            proposition_id="prop-1",
            kind="proof",
            title="Direct route",
            rationale="Try direct proof.",
            route_id="route-1",
        )
        ledger.append(route.artifact())
        ledger.append(
            Verdict(
                referee="referee-1",
                target_type="route",
                target_id="route-1",
                status="proved",
                rationale="Accepted synthetic route.",
                final_label=ProvenanceLabel.CONJECTURAL,
                verdict_id="verdict-1",
            ).artifact()
        )

        summary = summarize_ledger(ledger.to_dict())

        self.assertEqual(summary["route_statuses"], {"succeeded": 1})
        self.assertEqual(summary["routes"][0]["latest_status_artifact_id"], "verdict-1")

    def test_projection_builder_matches_status_summary(self):
        ledger = ProofLedger()
        route = Route(
            proposition_id="prop-1",
            kind="proof",
            title="Direct route",
            rationale="Try direct proof.",
            route_id="route-1",
        )
        task = Task(
            route_id="route-1",
            kind="proof_attempt",
            objective="Prove the target.",
            owner="proof-worker",
            assigned_worker_type="proof",
            task_id="task-proof",
        )
        ledger.append(route.artifact())
        ledger.append(task.artifact())
        ledger.append(
            TaskStatus(
                task_id="task-proof",
                status="completed",
                output_refs=["proof-1"],
                status_id="task-status-1",
            ).artifact()
        )
        ledger_data = ledger.to_dict()

        bundle = ProjectionBuilder().build(ledger_data)

        self.assertEqual(bundle.status, summarize_ledger(ledger_data))
        self.assertEqual(bundle.tasks[0]["status"], "completed")
        self.assertEqual(bundle.routes[0]["status"], "proposed")

    def test_projection_builder_task_queue_only_includes_pending_tasks(self):
        ledger = ProofLedger()
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove the target.",
                owner="proof-worker",
                assigned_worker_type="proof",
                task_id="task-pending",
            ).artifact()
        )
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Check an already scheduled attempt.",
                owner="proof-worker",
                assigned_worker_type="proof",
                task_id="task-running",
            ).artifact()
        )
        ledger.append(
            TaskStatus(
                task_id="task-running",
                status="running",
                output_refs=["spawn-1"],
                status_id="task-status-running",
            ).artifact()
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], ["task-pending"])

    def test_summarize_ledger_respects_zero_latest_limit(self):
        ledger = ProofLedger()
        ledger.append(
            Route(
                proposition_id="prop-1",
                kind="proof",
                title="Direct route",
                rationale="Try the parity definition.",
                route_id="route-direct",
            ).artifact()
        )

        summary = summarize_ledger(ledger.to_dict(), latest_limit=0)

        self.assertEqual(summary["latest_artifacts"], [])

    def test_status_cli_prints_json_summary(self):
        ledger = ProofLedger()
        ledger.append(
            Route(
                proposition_id="prop-1",
                kind="proof",
                title="Direct route",
                rationale="Try the parity definition.",
                route_id="route-direct",
            ).artifact()
        )

        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            ledger.write_json(ledger_path)
            argv = ["unilab_status.py", "--ledger", str(ledger_path), "--json"]
            with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
                status_main()

        output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
        self.assertIn('"total_artifacts": 1', output)
        self.assertIn('"route": 1', output)

    def test_controller_cannot_create_routes(self):
        artifact = Artifact(
            artifact_id="route-bad",
            artifact_type=ArtifactType.ROUTE,
            created_by=ActorType.CONTROLLER,
            payload={"route_id": "route-bad"},
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_strategy_cannot_schedule_tasks(self):
        artifact = Artifact(
            artifact_id="task-bad",
            artifact_type=ArtifactType.TASK,
            created_by=ActorType.STRATEGY,
            payload={
                "task_id": "task-bad",
                "route_id": "route-1",
                "owner": "proof-worker",
                "assigned_worker_type": "proof",
            },
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_strategy_can_append_task_graph(self):
        graph = TaskGraph(
            proposition_id="prop-1",
            route_id="route-1",
            nodes=[
                {"task_id": "task-audit", "worker_type": "definition_assumption_auditor"},
                {"task_id": "task-proof", "worker_type": "proof_worker"},
            ],
            edges=[{"from": "task-audit", "to": "task-proof", "kind": "depends_on"}],
            task_graph_id="task-graph-1",
        )

        row = ProofLedger().append(graph.artifact())

        self.assertEqual(row["artifact_type"], "task_graph")
        self.assertEqual(row["created_by"], "strategy")
        self.assertEqual(row["payload"]["edges"][0]["from"], "task-audit")

    def test_task_graph_rejects_duplicate_nodes(self):
        graph = TaskGraph(
            proposition_id="prop-1",
            route_id="route-1",
            nodes=[{"task_id": "task-a"}, {"task_id": "task-a"}],
            task_graph_id="task-graph-1",
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(graph.artifact())

    def test_task_graph_rejects_edges_outside_nodes(self):
        graph = TaskGraph(
            proposition_id="prop-1",
            route_id="route-1",
            nodes=[{"task_id": "task-a"}],
            edges=[{"from": "task-a", "to": "task-b"}],
            task_graph_id="task-graph-1",
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(graph.artifact())

    def test_task_rejects_self_dependency(self):
        task = Task(
            route_id="route-1",
            kind="proof_attempt",
            objective="Try proof.",
            owner="proof-worker",
            assigned_worker_type="proof_worker",
            task_id="task-proof",
            depends_on=["task-proof"],
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(task.artifact())

    def test_worker_cannot_create_task_status(self):
        artifact = Artifact(
            artifact_id="task-status-bad",
            artifact_type=ArtifactType.TASK_STATUS,
            created_by=ActorType.WORKER,
            payload={"task_id": "task-1", "status": "completed"},
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_worker_cannot_create_route_status(self):
        artifact = Artifact(
            artifact_id="route-status-bad",
            artifact_type=ArtifactType.ROUTE_STATUS,
            created_by=ActorType.WORKER,
            payload={"route_id": "route-1", "status": "succeeded"},
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_task_status_rejects_invalid_status(self):
        artifact = Artifact(
            artifact_id="task-status-bad",
            artifact_type=ArtifactType.TASK_STATUS,
            created_by=ActorType.CONTROLLER,
            payload={"task_id": "task-1", "status": "done"},
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_route_status_rejects_invalid_status(self):
        artifact = Artifact(
            artifact_id="route-status-bad",
            artifact_type=ArtifactType.ROUTE_STATUS,
            created_by=ActorType.CONTROLLER,
            payload={"route_id": "route-1", "status": "done"},
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_mark_task_status_cli_appends_status_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            ledger = ProofLedger()
            ledger.append(
                Task(
                    route_id="route-direct",
                    kind="proof_attempt",
                    objective="Prove the parity implication.",
                    owner="proof-worker",
                    assigned_worker_type="proof",
                    task_id="task-proof",
                ).artifact()
            )
            ledger.write_json(path)
            argv = [
                "unilab_mark_task_status.py",
                "--ledger",
                str(path),
                "--task-id",
                "task-proof",
                "--status",
                "completed",
                "--status-id",
                "task-status-cli",
                "--output-ref",
                "proof-1",
            ]
            with mock.patch("sys.argv", argv):
                mark_task_status_main()
            loaded = ProofLedger.read_json(path)

        summary = summarize_ledger(loaded.to_dict())
        self.assertEqual(summary["task_statuses"], {"completed": 1})

    def test_mark_route_status_cli_appends_status_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            ledger = ProofLedger()
            ledger.append(
                Route(
                    proposition_id="prop-1",
                    kind="proof",
                    title="Direct route",
                    rationale="Try direct proof.",
                    route_id="route-1",
                ).artifact()
            )
            ledger.write_json(path)
            argv = [
                "unilab_mark_route_status.py",
                "--ledger",
                str(path),
                "--route-id",
                "route-1",
                "--status",
                "succeeded",
                "--status-id",
                "route-status-cli",
                "--verdict-ref",
                "verdict-1",
            ]
            with mock.patch("sys.argv", argv):
                mark_route_status_main()
            loaded = ProofLedger.read_json(path)

        summary = summarize_ledger(loaded.to_dict())
        self.assertEqual(summary["route_statuses"], {"succeeded": 1})

    def test_referee_cannot_create_routes(self):
        artifact = Artifact(
            artifact_id="route-bad",
            artifact_type=ArtifactType.ROUTE,
            created_by=ActorType.REFEREE,
            payload={"route_id": "route-bad"},
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_task_requires_exactly_one_owner(self):
        task = Task(
            route_id="route-1",
            kind="proof_attempt",
            objective="Try proof.",
            owner="worker-a,worker-b",
            assigned_worker_type="proof",
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(task.artifact())

    def test_context_pack_cannot_be_lkb_supported(self):
        bad = EvidenceRef(
            kind=EvidenceKind.CONTEXT_PACK,
            claim_id="claim-1",
            context_pack_id="pack-1",
            dereferenced=False,
            supports="background",
            provenance_label=ProvenanceLabel.LKB_SUPPORTED,
            source_payload_included=False,
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(bad.artifact())

    def test_dereferenced_lkb_statement_can_support_lkb_supported(self):
        evidence = dereferenced_lkb_evidence_ref(
            claim_id="claim-1",
            item_id="source-a:card-00001",
            kind=EvidenceKind.LKB_STATEMENT,
        )
        row = ProofLedger().append(evidence.artifact())

        self.assertEqual(row["payload"]["provenance_label"], "LKB-supported")
        self.assertTrue(row["payload"]["dereferenced"])

    def test_lkb_statement_must_be_dereferenced(self):
        evidence = EvidenceRef(
            kind=EvidenceKind.LKB_STATEMENT,
            claim_id="claim-1",
            source_qualified_item_id="source-a:card-00001",
            dereferenced=False,
            supports="direct",
            provenance_label=ProvenanceLabel.LKB_SUPPORTED,
            source_payload_included=False,
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(evidence.artifact())

    def test_external_source_cannot_be_lkb_supported(self):
        evidence = EvidenceRef(
            kind=EvidenceKind.EXTERNAL_SOURCE,
            claim_id="claim-1",
            supports="direct",
            provenance_label=ProvenanceLabel.LKB_SUPPORTED,
            source_payload_included=False,
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(evidence.artifact())

    def test_lkb_feedback_rejects_source_payload(self):
        feedback = Artifact(
            artifact_id="feedback-1",
            artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
            created_by=ActorType.WORKER,
            payload={
                "request_type": "card_polish",
                "source_key": "source-a",
                "item_id": "source-a:card-00001",
                "statement_excerpt": "source text must not be copied",
            },
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(feedback)

    def test_lkb_feedback_requires_metadata_only_flag(self):
        feedback = Artifact(
            artifact_id="feedback-1",
            artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
            created_by=ActorType.WORKER,
            payload={
                "feedback_id": "feedback-1",
                "request_type": "metadata_review",
                "source_key": "source-a",
                "source_qualified_item_id": "source-a:card-00001",
                "reason": "Metadata issue only.",
            },
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(feedback)

    def test_lkb_feedback_rejects_invalid_severity(self):
        feedback = Artifact(
            artifact_id="feedback-1",
            artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
            created_by=ActorType.WORKER,
            payload={
                "feedback_id": "feedback-1",
                "request_type": "metadata_review",
                "source_key": "source-a",
                "source_qualified_item_id": "source-a:card-00001",
                "reason": "Metadata issue only.",
                "metadata_only": True,
                "severity": "urgent",
            },
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(feedback)

    def test_literature_search_artifact_is_metadata_only(self):
        artifact = Artifact(
            artifact_id="literature-search-1",
            artifact_type=ArtifactType.LITERATURE_SEARCH,
            created_by=ActorType.WORKER,
            payload={
                "search_id": "literature-search-1",
                "route_id": "route-1",
                "target_claim_id": "claim-1",
                "metadata_only": True,
                "source_payload_included": False,
                "external_api_used": False,
                "query_plan": ["Search theorem aliases and counterexample leads."],
                "query_variants": ["alpha beta counterexample"],
                "candidate_papers": [
                    {
                        "title": "Candidate metadata record",
                        "authors": ["A. Author"],
                        "year": "2024",
                        "source": "semantic_scholar",
                        "paper_id": "paper-1",
                        "url": "https://example.org/paper",
                        "doi": "",
                        "why_relevant": "The title metadata suggests a possible theorem-name variant.",
                    }
                ],
                "citation_neighbors": [],
                "reading_leads": [
                    {
                        "lead_id": "lead-1",
                        "title_or_query": "Candidate metadata record",
                        "why_read": "Inspect for theorem-name variants.",
                        "possible_use": "background",
                        "priority": "high",
                        "confidence": "medium",
                        "reading_instructions": "Read for statement and hypotheses only; do not copy source text.",
                        "verification_status": str(ProvenanceLabel.UNVERIFIED),
                    }
                ],
                "proof_strategy_leads": [{"lead_type": "neighboring_proof_strategy"}],
                "possible_variants": [],
                "possible_counterexample_leads": [],
                "novelty_risk": "unknown",
                "source_support_label": str(ProvenanceLabel.UNVERIFIED),
            },
        )

        ProofLedger().append(artifact)

    def test_literature_search_artifact_rejects_source_payload(self):
        artifact = Artifact(
            artifact_id="literature-search-bad",
            artifact_type=ArtifactType.LITERATURE_SEARCH,
            created_by=ActorType.WORKER,
            payload={
                "search_id": "literature-search-bad",
                "metadata_only": True,
                "source_payload_included": False,
                "query_plan": [],
                "query_variants": ["alpha beta"],
                "candidate_papers": [{"title": "Bad", "abstract": "source text is not allowed"}],
                "citation_neighbors": [],
                "reading_leads": [],
                "proof_strategy_leads": [],
                "possible_variants": [],
                "possible_counterexample_leads": [],
                "novelty_risk": "unknown",
                "source_support_label": str(ProvenanceLabel.UNVERIFIED),
            },
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_literature_search_artifact_cannot_be_lkb_supported(self):
        artifact = Artifact(
            artifact_id="literature-search-bad-label",
            artifact_type=ArtifactType.LITERATURE_SEARCH,
            created_by=ActorType.WORKER,
            payload={
                "search_id": "literature-search-bad-label",
                "metadata_only": True,
                "source_payload_included": False,
                "query_plan": [],
                "query_variants": ["alpha beta"],
                "candidate_papers": [],
                "citation_neighbors": [],
                "reading_leads": [],
                "proof_strategy_leads": [],
                "possible_variants": [],
                "possible_counterexample_leads": [],
                "novelty_risk": "unknown",
                "source_support_label": str(ProvenanceLabel.LKB_SUPPORTED),
            },
        )

        with self.assertRaises(UniLabValidationError):
            ProofLedger().append(artifact)

    def test_context_pack_adapter_outputs_conjectural_context_ref(self):
        evidence = context_pack_evidence_ref(claim_id="claim-1", context_pack_id="pack-1")
        row = ProofLedger().append(evidence.artifact())

        self.assertEqual(row["payload"]["kind"], "context_pack")
        self.assertEqual(row["payload"]["provenance_label"], "conjectural")


if __name__ == "__main__":
    unittest.main()
