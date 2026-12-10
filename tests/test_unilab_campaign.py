import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.unilab_run_research_campaign import main as campaign_main
from unilab.campaign import (
    CampaignConfig,
    CampaignOutcome,
    CampaignRunStatus,
    CampaignRunner,
    CampaignState,
    PropositionInput,
    _host_supervisor_worker_policy,
    _metadata_safe_lkb_context,
    context_pack_path_for_root,
    run_research_campaign,
)
from unilab.controller import find_task_by_id, schedule_pending_task
from unilab.execution import (
    CallableSpawnedSubagentExecutor,
    CodexCliSubagentExecutor,
    HostSubagentStatus,
    HostSubagentSupervisorExecutor,
    HostSubagentWaitResult,
    LocalFallbackExecution,
    WorkerExecutionMode,
    _classify_literature_candidate,
    _codex_cli_failure_kind,
    _codex_worker_environment,
    repair_spawned_worker_artifacts,
)
from unilab.ledger import ProofLedger
from unilab.literature import LiteratureSearchResult
from unilab.projections import ProjectionBuilder
from unilab.schema import EvidenceKind, EvidenceRef, ProvenanceLabel
from unilab.status import summarize_ledger
from unilab.templates import WorkerType, build_artifact_template, build_task_template
from unilab.validation import UniLabValidationError, validate_artifact


class UniLabCampaignTests(unittest.TestCase):
    def test_lkb_local_context_is_metadata_safe_for_private_absolute_paths(self):
        context = _metadata_safe_lkb_context(
            lkb_root=Path("/Users/example/Academia/logic-knowledge-base/private-root"),
            context_pack_path=Path(
                "/Users/example/Academia/logic-knowledge-base/references/metadata-drafts/paper-workspace-ingest/current/paper-workspace-context-pack.jsonl"
            ),
        )
        task = build_task_template(
            route_id="route-private-path-test",
            worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
            objective="Validate metadata-safe LKB context.",
            task_id="task-private-path-test",
        )
        task["payload"].update(
            {
                "local_context": context,
            }
        )

        validate_artifact(task)
        rendered = json.dumps(context, sort_keys=True)

        self.assertTrue(context["lkb_root_configured"])
        self.assertTrue(context["context_pack_available"])
        self.assertEqual(context["context_pack_name"], "paper-workspace-context-pack.jsonl")
        self.assertNotIn("/Users/", rendered)

    def test_codex_cli_worker_environment_preserves_existing_home(self):
        with mock.patch.dict('os.environ', {'CODEX_HOME': '/example/codex-home', 'HOME': '/example/home'}):
            environment = _codex_worker_environment()
        self.assertEqual(environment['CODEX_HOME'], '/example/codex-home')
        self.assertEqual(environment['HOME'], '/example/home')

    def test_codex_cli_failure_kind_detects_readonly_state_db(self):
        kind = _codex_cli_failure_kind(
            "failed to open state db at /Users/example/.codex/sqlite/state_5.sqlite: "
            "attempt to write a readonly database"
        )

        self.assertEqual(kind, "codex_state_readonly")

    def test_host_supervisor_policy_uses_draft_first_for_proof_and_referee(self):
        proof = _host_supervisor_worker_policy(
            worker_type=str(WorkerType.PROOF_WORKER),
            output_path=Path("/private/tmp/proof.json"),
        )
        referee = _host_supervisor_worker_policy(
            worker_type=str(WorkerType.REFEREE),
            output_path=Path("/private/tmp/referee.json"),
        )
        lkb = _host_supervisor_worker_policy(
            worker_type=str(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER),
            output_path=Path("/private/tmp/lkb.json"),
        )

        self.assertTrue(proof["draft_first"])
        self.assertEqual(proof["first_output_timeout_seconds"], 20)
        self.assertEqual(proof["final_output_timeout_seconds"], 180)
        self.assertIn("minimal real", proof["interrupt_message"])
        self.assertNotIn("copy one fallback", proof["replacement_message"])

        self.assertTrue(referee["draft_first"])
        self.assertEqual(referee["first_output_timeout_seconds"], 20)
        self.assertEqual(referee["final_output_timeout_seconds"], 180)
        self.assertIn("real non-accepting verdict", referee["replacement_message"])

        self.assertTrue(lkb["draft_first"])
        self.assertEqual(lkb["first_output_timeout_seconds"], 20)
        self.assertEqual(lkb["final_output_timeout_seconds"], 180)
        self.assertIn("real role-appropriate", lkb["interrupt_message"])

    def test_repeated_more_evidence_plans_use_unique_graph_and_task_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign"))
            state = runner.start()

            runner._append_more_evidence_task_graph(state)
            runner._append_more_evidence_task_graph(state)

            graph_ids = [
                artifact["artifact_id"]
                for artifact in state.ledger.by_type("task_graph")
                if artifact["artifact_id"].startswith("task-graph-campaign-more-evidence")
            ]
            task_ids = [
                artifact["artifact_id"]
                for artifact in state.ledger.by_type("task")
                if "more-evidence" in artifact["artifact_id"]
            ]

        self.assertEqual(
            graph_ids,
            ["task-graph-campaign-more-evidence", "task-graph-campaign-more-evidence-2"],
        )
        self.assertEqual(
            task_ids,
            [
                "task-campaign-lkb-more-evidence",
                "task-campaign-referee-more-evidence",
                "task-campaign-lkb-more-evidence-2",
                "task-campaign-referee-more-evidence-2",
            ],
        )

    def test_context_pack_selection_prefers_real_pack_over_validation_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            validation_report = root / "context-pack-schema-validation-report.json"
            real_pack = root / "paper-workspace-context-pack.jsonl"
            validation_report.write_text('{"schema_status":"passed"}\n', encoding="utf-8")
            real_pack.write_text('{"primary_cards":[]}\n', encoding="utf-8")

            selected = context_pack_path_for_root(root)

        self.assertEqual(selected, real_pack)

    def test_proof_required_lemmas_append_lkb_backed_resolution_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign"))
            state = runner.start()
            proof = build_artifact_template(
                artifact_type="proof_attempt",
                route_id=state.route_id,
                target_claim_id=state.proposition.proposition_id,
                artifact_id="proof-main",
            )
            proof["payload"].update(
                {
                    "required_lemmas": [
                        {
                            "lemma_id": "lemma-closure",
                            "statement_shape": "For every relevant input, the closure lemma holds.",
                            "role": "successor step",
                            "status": "unverified_required",
                        },
                        "checked derivation by real proof worker or human reviewer",
                    ]
                }
            )

            runner._handle_proof_worker_progress(
                state,
                task_payload={"assigned_worker_type": str(WorkerType.PROOF_WORKER)},
                output_artifacts=[proof],
            )

            graph = state.ledger.by_type("task_graph")[-1]
            tasks = [
                task
                for task in state.ledger.by_type("task")
                if task.get("payload", {}).get("task_graph_id") == graph["artifact_id"]
            ]
            queue = ProjectionBuilder().build(state.ledger.to_dict()).task_queue
            next_task = runner._select_next_task(queue)

        self.assertEqual(graph["artifact_id"], "task-graph-campaign-required-lemmas")
        self.assertEqual(graph["payload"]["strategy_source_proof_id"], "proof-main")
        self.assertEqual(len(graph["payload"]["lemma_targets"]), 1)
        self.assertEqual(
            [task["payload"]["task_id"] for task in tasks],
            [
                "task-campaign-lkb-required-lemmas",
                "task-campaign-proof-required-lemmas",
                "task-campaign-referee-required-lemmas",
            ],
        )
        self.assertEqual(tasks[0]["payload"]["retrieval_targets"][0]["lemma_id"], "lemma-closure")
        self.assertEqual(
            tasks[1]["payload"]["lemma_resolution_scope"]["source_proof_attempt_ref"],
            "proof-main",
        )
        self.assertEqual(next_task["payload"]["task_id"], "task-campaign-lkb-required-lemmas")

    def test_required_lemma_lkb_task_uses_context_pack_for_evidence_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign", lkb_root=root))
            state = runner.start()
            proof = build_artifact_template(
                artifact_type="proof_attempt",
                route_id=state.route_id,
                target_claim_id=state.proposition.proposition_id,
                artifact_id="proof-main",
            )
            proof["payload"].update(
                {
                    "required_lemmas": [
                        {
                            "lemma_id": "lemma-boolean-identity",
                            "statement_shape": "A modest Boolean algebra identity supports the proof route.",
                        }
                    ]
                }
            )

            runner._handle_proof_worker_progress(
                state,
                task_payload={"assigned_worker_type": str(WorkerType.PROOF_WORKER)},
                output_artifacts=[proof],
            )
            lkb_task = find_task_by_id(state.ledger.to_dict(), "task-campaign-lkb-required-lemmas")
            outputs = LocalFallbackExecution().build_outputs(state=state, task=lkb_task)

        evidence_payloads = [
            output["payload"]
            for output in outputs
            if output.get("artifact_type") == "evidence"
        ]
        self.assertIn("lkb_statement", {payload["kind"] for payload in evidence_payloads})
        self.assertIn("lkb_proof", {payload["kind"] for payload in evidence_payloads})
        self.assertIn("lemma-boolean-identity", {payload["claim_id"] for payload in evidence_payloads})

    def test_missing_source_never_becomes_fallback_proof_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            next(root.rglob("body.tex")).unlink()
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign", lkb_root=root))
            state = runner.start()
            task = find_task_by_id(state.ledger.to_dict(), "task-campaign-lkb")
            outputs = LocalFallbackExecution().build_outputs(state=state, task=task)

        evidence = [row["payload"] for row in outputs if row["artifact_type"] == "evidence"]
        self.assertTrue(evidence)
        self.assertTrue(all(row["kind"] == "context_pack" and not row["dereferenced"] for row in evidence))
        self.assertTrue(any(row["artifact_type"] == "lkb_feedback_request" for row in outputs))

    def test_lkb_task_matches_external_proposition_against_context_pack_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            proposition_file = Path(tmp) / "proposition.json"
            proposition_file.write_text(
                json.dumps(
                    {
                        "proposition_id": "prop-external-boolean",
                        "title": "Boolean algebra identity",
                        "statement": "Prove a modest Boolean algebra identity.",
                        "keywords": ["Boolean algebra", "identity"],
                    }
                ),
                encoding="utf-8",
            )
            runner = CampaignRunner(
                CampaignConfig(out_dir=Path(tmp) / "campaign", proposition_file=proposition_file, lkb_root=root)
            )
            state = runner.start()
            lkb_task = find_task_by_id(state.ledger.to_dict(), "task-campaign-lkb")
            outputs = LocalFallbackExecution().build_outputs(state=state, task=lkb_task)

        evidence_payloads = [
            output["payload"]
            for output in outputs
            if output.get("artifact_type") == "evidence"
        ]
        target_evidence = [
            payload
            for payload in evidence_payloads
            if payload.get("claim_id") == "prop-external-boolean"
            and payload.get("kind") in {"lkb_statement", "lkb_proof"}
        ]
        self.assertTrue(target_evidence)
        self.assertTrue(all(payload["source_payload_included"] is False for payload in target_evidence))

    def test_proof_and_referee_use_claim_aligned_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            proposition_file = Path(tmp) / "proposition.json"
            proposition_file.write_text(
                json.dumps(
                    {
                        "proposition_id": "prop-external-boolean",
                        "title": "Boolean algebra identity",
                        "statement": "Prove a modest Boolean algebra identity.",
                        "keywords": ["Boolean algebra", "identity"],
                    }
                ),
                encoding="utf-8",
            )
            result = run_research_campaign(
                out_dir=Path(tmp) / "campaign",
                proposition_file=proposition_file,
                lkb_root=root,
                max_rounds=1,
                max_tasks=8,
            )
            ledger = json.loads(Path(result["ledger_json_path"]).read_text(encoding="utf-8"))

        proof_payload = next(
            artifact["payload"]
            for artifact in ledger["artifacts"]
            if artifact.get("artifact_type") == "proof_attempt"
        )
        verdict_payload = next(
            artifact["payload"]
            for artifact in ledger["artifacts"]
            if artifact.get("artifact_type") == "verdict"
        )
        alignment = proof_payload["evidence_alignment"]
        self.assertEqual(alignment["claim_id"], "prop-external-boolean")
        self.assertGreaterEqual(alignment["lkb_statement_ref_count"], 1)
        self.assertEqual(sorted(proof_payload["evidence_refs"]), sorted(alignment["cited_evidence_refs"]))
        self.assertEqual(sorted(verdict_payload["accepted_evidence_refs"]), sorted(proof_payload["evidence_refs"]))

    def test_referee_route_revision_supersedes_route_and_schedules_dynamic_followup(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign"))
            state = runner.start()
            verdict = build_artifact_template(
                artifact_type="verdict",
                route_id=state.route_id,
                target_type="route",
                target_id=state.route_id,
                artifact_id="verdict-route-revision",
            )
            verdict["payload"].update(
                {
                    "status": "inconclusive",
                    "rationale": "The current route has a structural gap.",
                    "blocking_issues": ["The central reduction does not follow from the stated assumptions."],
                    "required_next_tasks": [
                        "route_strategy_revision",
                        "definition_assumption_audit",
                        "proof_revision",
                        "skeptic_review",
                    ],
                }
            )
            state.ledger.append(verdict)

            runner._handle_referee_progress(state, verdict)

            route_statuses = state.ledger.by_type("route_status")
            routes = state.ledger.by_type("route")
            graph = state.ledger.by_type("task_graph")[-1]
            tasks = [
                task
                for task in state.ledger.by_type("task")
                if task.get("payload", {}).get("task_graph_id") == graph["artifact_id"]
            ]

        self.assertEqual(state.route_id, "route-campaign-alternative-1")
        self.assertEqual(route_statuses[-1]["payload"]["status"], "superseded")
        self.assertEqual(routes[-1]["payload"]["dependencies"], ["route-campaign-primary"])
        self.assertEqual(
            graph["payload"]["strategy_actions"],
            [
                "route_strategy_revision",
                "definition_assumption_audit",
                "proof_revision",
                "skeptic_review",
            ],
        )
        self.assertTrue(all(task["payload"]["route_id"] == state.route_id for task in tasks))

    def test_repeated_needs_more_evidence_verdict_stops_for_human_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign"))
            state = runner.start()
            for index in (1, 2):
                verdict = build_artifact_template(
                    artifact_type="verdict",
                    route_id=state.route_id,
                    target_type="route",
                    target_id=state.route_id,
                    artifact_id=f"verdict-more-evidence-{index}",
                )
                verdict["payload"].update(
                    {
                        "status": "needs_more_evidence",
                        "rationale": f"Evidence cycle {index} remains unresolved.",
                        "final_label": "conjectural",
                    }
                )
                state.ledger.append(verdict)
                runner._handle_referee_progress(state, verdict)

            follow_up_graph_ids = [
                artifact["artifact_id"]
                for artifact in state.ledger.by_type("task_graph")
                if artifact["artifact_id"].startswith("task-graph-campaign-followup")
            ]

        self.assertEqual(state.outcome, CampaignOutcome.NEEDS_HUMAN_DECISION)
        self.assertEqual(state.run_status, CampaignRunStatus.TERMINAL)
        self.assertEqual(follow_up_graph_ids, ["task-graph-campaign-followup"])
        self.assertIn("Repeated referee outcome needs_more_evidence made no new evidence", state.final_reason)

    def test_repeated_needs_more_evidence_continues_when_new_evidence_arrives(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign", max_rounds=4, max_tasks=20))
            state = runner.start()
            first = build_artifact_template(
                artifact_type="verdict",
                route_id=state.route_id,
                target_type="route",
                target_id=state.route_id,
                artifact_id="verdict-more-evidence-1",
            )
            first["payload"].update(
                {
                    "status": "needs_more_evidence",
                    "rationale": "First evidence cycle remains unresolved.",
                    "final_label": "conjectural",
                }
            )
            state.ledger.append(first)
            runner._handle_referee_progress(state, first)
            state.ledger.append(
                EvidenceRef(
                    kind=EvidenceKind.LKB_STATEMENT,
                    claim_id=state.proposition.proposition_id,
                    source_qualified_item_id="source-a:card-new",
                    supports="new metadata source for repeated evidence cycle",
                    provenance_label=ProvenanceLabel.LKB_SUPPORTED,
                    dereferenced=True,
                    local_private=True,
                    source_payload_included=False,
                    evidence_id="evidence-new-between-verdicts",
                ).artifact()
            )
            second = build_artifact_template(
                artifact_type="verdict",
                route_id=state.route_id,
                target_type="route",
                target_id=state.route_id,
                artifact_id="verdict-more-evidence-2",
            )
            second["payload"].update(
                {
                    "status": "needs_more_evidence",
                    "rationale": "Second evidence cycle has new evidence but still needs proof review.",
                    "final_label": "conjectural",
                }
            )
            state.ledger.append(second)
            runner._handle_referee_progress(state, second)

            follow_up_graph_ids = [
                artifact["artifact_id"]
                for artifact in state.ledger.by_type("task_graph")
                if artifact["artifact_id"].startswith("task-graph-campaign-followup")
            ]

        self.assertEqual(state.outcome, CampaignOutcome.NEEDS_MORE_EVIDENCE)
        self.assertEqual(state.run_status, CampaignRunStatus.RUNNING)
        self.assertEqual(follow_up_graph_ids, ["task-graph-campaign-followup", "task-graph-campaign-followup-2"])

    def test_research_campaign_runs_two_rounds_with_lkb_grounded_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"

            result = run_research_campaign(
                lkb_root=root,
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
            )

            ledger = ProofLedger.read_json(Path(result["ledger_json_path"]))
            status = json.loads(Path(result["status_path"]).read_text(encoding="utf-8"))
            evidence = json.loads(Path(result["evidence_path"]).read_text(encoding="utf-8"))
            verdict = json.loads(Path(result["verdict_path"]).read_text(encoding="utf-8"))
            report = Path(result["report_path"]).read_text(encoding="utf-8")
            memory = json.loads((out_dir / "research-memory.json").read_text(encoding="utf-8"))
            round_report = out_dir / "round-reports" / f"round-{result['round_count']:03d}.md"
            round_report_exists = round_report.exists()
            round_report_names = sorted(path.name for path in (out_dir / "round-reports").glob("*.md"))
            ledger_jsonl_exists = Path(result["ledger_path"]).exists()

        artifact_counts = status["artifact_counts"]
        self.assertGreaterEqual(result["round_count"], 2)
        self.assertEqual(result["worker_execution_mode"], "local_fallback")
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertEqual(result["next_recommended_action"]["worker_type"], "human_mathematical_review")
        self.assertIn("Escalate", result["next_recommended_action"]["action"])
        self.assertTrue(result["proposition"]["selected_from_lkb"])
        self.assertEqual(result["proposition"]["lkb_item_id"], "source-a:card-00001")
        self.assertEqual(artifact_counts["task_graph"], 2)
        self.assertEqual(artifact_counts["proof_attempt"], 2)
        self.assertEqual(artifact_counts["verdict"], 2)
        self.assertEqual(artifact_counts["objection"], 2)
        self.assertEqual(artifact_counts["counterexample"], 1)
        self.assertEqual({item["payload"]["kind"] for item in evidence["evidence"]}, {"context_pack", "lkb_statement", "lkb_proof"})
        self.assertEqual(verdict["latest"]["payload"]["status"], "needs_human_decision")
        self.assertIn("UniLab Research Campaign Report", report)
        self.assertIn("Research Memory", report)
        self.assertIn("Round Narrative", report)
        self.assertIn("Round 1:", report)
        self.assertIn("Source/proof text included: false", report)
        self.assertIn("Academic Content Timeline", report)
        self.assertIn("Proof Attempt", report)
        self.assertIn("Proof steps:", report)
        self.assertIn("Required lemmas", report)
        self.assertIn("Counterexample Search", report)
        self.assertIn("Objection / Skeptic Note", report)
        self.assertIn("Referee Verdict", report)
        self.assertIn("Validation Summary", report)
        self.assertIn("Evidence Quality", report)
        self.assertIn("Proof Quality", report)
        self.assertIn("Cited evidence refs", report)
        self.assertIn("evidence-task-campaign-lkb-target-1-proof", report)
        self.assertIn("Objection Quality", report)
        self.assertIn("Referee Quality", report)
        self.assertIn("Outcome Basis", report)
        self.assertIn("Next recommended worker", report)
        self.assertIn("Next Recommended Actions", report)
        self.assertTrue(ledger_jsonl_exists)
        self.assertTrue(round_report_exists)
        self.assertEqual(round_report_names, ["round-001.md", "round-002.md"])
        self.assertEqual(memory["projection_type"], "compact_research_memory")
        self.assertGreaterEqual(memory["quality_signals"]["attempted_proof_count"], 1)
        self.assertGreaterEqual(memory["quality_signals"]["unresolved_gap_count"], 1)
        self.assertTrue(any(artifact["artifact_type"] == "task_graph" for artifact in ledger.artifacts))
        for artifact in evidence["evidence"]:
            payload = artifact["payload"]
            self.assertFalse(payload["source_payload_included"])
            self.assertNotIn("statement_excerpt", payload)
            self.assertNotIn("proof_excerpt", payload)
            self.assertNotIn("statement_text", payload)
            self.assertNotIn("proof_text", payload)

    def test_campaign_marks_lkb_feedback_as_asynchronous_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = CampaignRunner(CampaignConfig(out_dir=Path(tmp) / "campaign"))
            state = runner.start()
            task = find_task_by_id(state.ledger.to_dict(), "task-campaign-lkb")

        self.assertEqual(
            task["payload"]["feedback_policy"],
            {"blocking_allowed": False, "default_delivery": "asynchronous"},
        )

    def test_research_campaign_cli_reports_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            argv = [
                "unilab_run_research_campaign.py",
                "--worker-execution-mode", "local_fallback",
                "--lkb-root",
                str(root),
                "--out",
                str(out_dir),
                "--max-rounds",
                "3",
                "--max-tasks",
                "12",
                "--json",
            ]
            with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
                rc = campaign_main()
            output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            result = json.loads(output)
            report_exists = Path(result["report_path"]).exists()

        self.assertEqual(rc, 0)
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertTrue(report_exists)

    def test_research_campaign_cli_can_print_starter_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            argv = [
                "unilab_run_research_campaign.py",
                "--worker-execution-mode", "local_fallback",
                "--lkb-root",
                str(root),
                "--out",
                str(out_dir),
                "--max-rounds",
                "3",
                "--max-tasks",
                "12",
                "--view",
            ]
            with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
                rc = campaign_main()
            output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)

        self.assertEqual(rc, 0)
        self.assertIn("UniLab campaign complete.", output)
        self.assertIn("Outcome: needs_human_decision", output)
        self.assertIn("Next worker:", output)
        self.assertIn("Report:", output)

    def test_research_campaign_cli_accepts_inline_proposition_with_default_private_out_dir(self):
        argv = [
            "unilab_run_research_campaign.py",
            "--proposition",
            "Every synthetic diagnostic object admits a stable local route.",
            "--title",
            "Synthetic direct CLI proposition",
            "--max-rounds",
            "1",
            "--max-tasks",
            "8",
        ]
        out_dir = None
        report_exists = False
        try:
            with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
                rc = campaign_main()
            output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            for line in output.splitlines():
                if line.startswith("Out dir: "):
                    out_dir = Path(line.removeprefix("Out dir: "))
                    break
            report = out_dir / "campaign-report.md" if out_dir else Path("/nonexistent")
            report_exists = report.exists()
        finally:
            if out_dir and out_dir.exists():
                shutil.rmtree(out_dir)

        self.assertEqual(rc, 0)
        self.assertIsNotNone(out_dir)
        self.assertTrue(out_dir.name.startswith("unilab-synthetic-direct-cli-proposition-"))
        self.assertIn("Target: Synthetic direct CLI proposition", output)
        self.assertIn("Next worker:", output)
        self.assertIn("Safe to continue:", output)
        self.assertTrue(report_exists)

    def test_research_campaign_cli_rejects_resume_with_new_proposition_input(self):
        argv = [
            "unilab_run_research_campaign.py",
            "--resume",
            "/private/tmp/unilab-existing-campaign",
            "--proposition",
            "A new proposition should not replace a resumed campaign target.",
        ]

        with mock.patch("sys.argv", argv), mock.patch("sys.stderr") as stderr:
            with self.assertRaises(SystemExit) as raised:
                campaign_main()
        error = "".join(call.args[0] for call in stderr.write.call_args_list if call.args)

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("only apply to new campaigns", error)

    def test_research_campaign_cli_accepts_spawned_subagent_mode_and_awaits_host_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--lkb-root",
                    str(root),
                    "--out",
                    str(out_dir),
                    "--worker-execution-mode",
                    "spawned_subagent",
                    "--json",
                ]
            )
            status = summarize_ledger(ProofLedger.read_json(out_dir / "ledger.json").to_dict())
            plan = result["host_supervisor_plan"]
            spawn_request = json.loads((out_dir / "spawn-requests" / "task-campaign-lkb.json").read_text(encoding="utf-8"))
            task_artifact = json.loads((out_dir / "artifacts" / "task-campaign-lkb.json").read_text(encoding="utf-8"))
            spawn_request_exists = Path(plan["spawn_request_path"]).exists()
            worker_instructions_exists = Path(plan["worker_instructions_path"]).exists()
            worker_instructions = Path(plan["worker_instructions_path"]).read_text(encoding="utf-8")
            task_payload_text = json.dumps(task_artifact["payload"], sort_keys=True)

        self.assertEqual(result["worker_execution_mode"], "spawned_subagent")
        self.assertEqual(result["run_status"], "awaiting_worker_output")
        self.assertEqual(result["awaiting_task_id"], "task-campaign-lkb")
        self.assertIsInstance(plan, dict)
        self.assertEqual(plan["plan_type"], "codex_host_supervisor_loop")
        self.assertEqual(plan["task_id"], "task-campaign-lkb")
        self.assertEqual(plan["worker_type"], "lkb_retrieval_dereference_worker")
        self.assertTrue(spawn_request_exists)
        self.assertTrue(worker_instructions_exists)
        self.assertEqual(plan["expected_output_path"], str(out_dir / "worker-output" / "task-campaign-lkb.json"))
        self.assertIn("--collect", plan["collect_command"])
        self.assertTrue(plan["controller_validates_collect"])
        self.assertTrue(plan["schema_repair_on_spawned_collect"])
        self.assertEqual(plan["preferred_output_delivery"], "agent_response_json")
        self.assertTrue(plan["host_persists_agent_response"])
        self.assertEqual(status["task_statuses"]["running"], 1)
        self.assertEqual(spawn_request["research_memory_digest"]["projection_type"], "compact_research_memory")
        self.assertEqual(spawn_request["private_worker_context"]["context_pack_path"], str(root / "ebook-tex-context-pack.jsonl"))
        self.assertEqual(spawn_request["private_worker_context"]["lkb_root"], str(root))
        self.assertNotIn(str(root), task_payload_text)
        self.assertIn("context_pack_id", task_payload_text)
        self.assertIn("Research memory digest", worker_instructions)
        self.assertIn("Private worker context", worker_instructions)

    def test_campaign_collect_records_external_host_worker_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            runner = CampaignRunner(
                CampaignConfig(
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                )
            )
            state = runner.start()
            runner.step(state)
            spawn_request = json.loads(
                (out_dir / "spawn-requests" / "task-campaign-lkb.json").read_text(encoding="utf-8")
            )
            output = spawn_request["fallback_output_artifacts"][0]
            output_path = Path(spawn_request["expected_output_path"])
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(output) + "\n", encoding="utf-8")

            result = runner.collect(continue_after_collect=False)
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["worker_execution_record_count"], 1)
        self.assertEqual(execution["records"][0]["task_id"], "task-campaign-lkb")
        self.assertEqual(execution["records"][0]["worker_type"], "lkb_retrieval_dereference_worker")
        self.assertEqual(execution["records"][0]["collection_source"], "campaign_collect")
        self.assertTrue(execution["records"][0]["used_fallback"])

    def test_campaign_collect_execution_records_persist_across_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            runner = CampaignRunner(
                CampaignConfig(
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                )
            )
            state = runner.start()
            runner.step(state)
            first_request = json.loads(
                (out_dir / "spawn-requests" / "task-campaign-lkb.json").read_text(encoding="utf-8")
            )
            first_output = Path(first_request["expected_output_path"])
            first_output.parent.mkdir(parents=True, exist_ok=True)
            first_output.write_text(
                json.dumps(first_request["fallback_output_artifacts"][0]) + "\n",
                encoding="utf-8",
            )
            runner.collect(continue_after_collect=True)

            resumed = CampaignRunner(
                CampaignConfig(
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                )
            )
            state = resumed.resume()
            resumed_status = summarize_ledger(state.ledger.to_dict())
            second_request = json.loads(
                (out_dir / "spawn-requests" / f"{state.awaiting_task_id}.json").read_text(encoding="utf-8")
            )
            second_output = Path(second_request["expected_output_path"])
            second_output.parent.mkdir(parents=True, exist_ok=True)
            second_output.write_text(
                json.dumps(second_request["fallback_output_artifacts"][0]) + "\n",
                encoding="utf-8",
            )

            result = resumed.collect(continue_after_collect=False)
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["worker_execution_record_count"], 2)
        self.assertEqual(resumed_status["task_statuses"]["completed"], 1)
        self.assertEqual(resumed_status["task_statuses"]["running"], 1)
        self.assertEqual(resumed_status["task_statuses"]["pending"], 4)
        self.assertEqual(state.task_count, 1)
        self.assertEqual(
            {record["task_id"] for record in execution["records"]},
            {"task-campaign-lkb", "task-campaign-definition-audit"},
        )

    def test_spawned_subagent_campaign_uses_fake_executor_and_controller_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            fake = _FakeSpawnedSubagentExecutor()

            result = run_research_campaign(
                lkb_root=root,
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                spawned_subagent_executor=CallableSpawnedSubagentExecutor(fake),
            )

            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))

        self.assertEqual(result["worker_execution_mode"], "spawned_subagent")
        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertIn("referee", result["worker_roles_used"])
        self.assertGreaterEqual(len(fake.calls), 6)
        self.assertEqual(status["task_statuses"]["completed"], result["task_count"])
        self.assertEqual(status["artifact_counts"]["verdict"], 2)

    def test_codex_cli_executor_runs_full_campaign_without_manual_collect(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            command_runner = _FallbackCodexCommandRunner()
            executor = CodexCliSubagentExecutor(
                repo_root=Path(__file__).resolve().parents[1],
                timeout_seconds=5,
                max_replacements=1,
                runner=command_runner,
            )

            result = run_research_campaign(
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                spawned_subagent_executor=executor,
            )
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertEqual(result["task_count"], 6)
        self.assertGreaterEqual(command_runner.call_count, 6)
        self.assertEqual(execution["record_count"], 6)
        self.assertTrue(all(record["collection_source"] == "codex_cli_autonomous_host" for record in execution["records"]))
        self.assertTrue(all(record["attempt_count"] >= 1 for record in execution["records"]))

    def test_codex_cli_executor_retries_invalid_json_and_accepts_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            runner = CampaignRunner(
                CampaignConfig(
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                )
            )
            state = runner.start()
            task = find_task_by_id(state.ledger.to_dict(), "task-campaign-lkb")
            scheduled = schedule_pending_task(
                ledger=state.ledger,
                ledger_path=runner.ledger_path,
                out_dir=out_dir,
                task_id="task-campaign-lkb",
            )
            valid = scheduled["spawn_request"]["fallback_output_artifacts"][0]
            command_runner = _SequenceCodexCommandRunner(["not-json", json.dumps(valid)])
            executor = CodexCliSubagentExecutor(
                repo_root=Path(__file__).resolve().parents[1],
                timeout_seconds=5,
                max_replacements=1,
                runner=command_runner,
            )

            result = executor.execute_scheduled(state=state, task=task, scheduled=scheduled)
            record = executor.execution_records()[0]

        self.assertEqual(result.status.value, "completed")
        self.assertEqual(result.output_artifacts[0]["artifact_id"], valid["artifact_id"])
        self.assertEqual(record["attempt_count"], 2)
        self.assertEqual(record["attempts"][0]["status"], "failed")
        self.assertEqual(record["attempts"][1]["status"], "completed")
        self.assertIn("Prior validation failure:", command_runner.prompts[1])

    def test_codex_cli_executor_timeout_uses_contract_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            runner = CampaignRunner(
                CampaignConfig(
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                )
            )
            state = runner.start()
            task = find_task_by_id(state.ledger.to_dict(), "task-campaign-lkb")
            scheduled = schedule_pending_task(
                ledger=state.ledger,
                ledger_path=runner.ledger_path,
                out_dir=out_dir,
                task_id="task-campaign-lkb",
            )
            executor = CodexCliSubagentExecutor(
                repo_root=Path(__file__).resolve().parents[1],
                timeout_seconds=0.01,
                max_replacements=1,
                runner=_TimeoutCodexCommandRunner(),
            )

            result = executor.execute_scheduled(state=state, task=task, scheduled=scheduled)
            record = executor.execution_records()[0]

        self.assertTrue(record["used_fallback"])
        self.assertEqual(record["attempt_count"], 2)
        self.assertTrue(all(attempt["status"] == "timed_out" for attempt in record["attempts"]))
        self.assertIn("partial stdout", record["attempts"][0]["stdout"])
        self.assertIn("partial stderr", record["attempts"][0]["stderr"])
        self.assertTrue(result.output_artifacts[0]["artifact_id"].startswith("fallback-"))

    def test_spawned_worker_repair_normalizes_role_actor_and_nonblocking_feedback_severity(self):
        artifacts, repairs = repair_spawned_worker_artifacts(
            [
                {
                    "artifact_id": "feedback-1",
                    "artifact_type": "lkb_feedback_request",
                    "created_by": "lkb_retrieval_dereference_worker",
                    "payload": {
                        "feedback_id": "feedback-1",
                        "request_type": "metadata_review",
                        "source_key": "",
                        "source_qualified_item_id": "",
                        "reason": "No local context pack path was provided.",
                        "metadata_only": True,
                        "severity": "nonblocking",
                        "blocking": False,
                        "blocks_task_ids": [],
                        "blocks_route_ids": [],
                    },
                }
            ]
        )

        self.assertEqual(artifacts[0]["created_by"], "worker")
        self.assertEqual(artifacts[0]["payload"]["severity"], "medium")
        self.assertFalse(artifacts[0]["payload"]["blocking"])
        self.assertEqual(
            {repair["repair"] for repair in repairs},
            {"normalized_worker_role_to_actor", "normalized_nonblocking_feedback_severity"},
        )

    def test_spawned_worker_repair_normalizes_referee_alias_and_verdict_actor(self):
        for created_by, repair_name in (
            ("referee_worker", "normalized_referee_alias_to_actor"),
            ("worker", "normalized_verdict_actor_to_referee"),
        ):
            artifacts, repairs = repair_spawned_worker_artifacts(
                [
                    {
                        "artifact_id": f"verdict-{created_by}",
                        "artifact_type": "verdict",
                        "created_by": created_by,
                        "payload": {
                            "verdict_id": f"verdict-{created_by}",
                            "referee": "referee",
                            "target_id": "route-campaign-primary",
                            "target_type": "route",
                            "status": "needs_human_decision",
                            "rationale": "Synthetic non-accepting verdict.",
                            "final_label": "conjectural",
                            "blocking_issues": ["Synthetic review remains open."],
                            "accepted_evidence_refs": [],
                            "rejected_evidence_refs": [],
                            "required_next_tasks": ["human_mathematical_review"],
                        },
                    }
                ]
            )

            self.assertEqual(artifacts[0]["created_by"], "referee")
            self.assertIn(repair_name, {repair["repair"] for repair in repairs})

    def test_spawned_worker_repair_normalizes_literature_list_fields(self):
        artifacts, repairs = repair_spawned_worker_artifacts(
            [
                {
                    "artifact_id": "literature-search-1",
                    "artifact_type": "literature_search",
                    "created_by": "literature_search_worker",
                    "payload": {
                        "route_id": "route-campaign-primary",
                        "target_claim_id": "prop-1",
                        "author": "literature_search_worker",
                        "metadata_only": True,
                        "source_payload_included": False,
                        "external_api_used": False,
                        "source_support_label": "unverified",
                        "query_plan": {"step": "Search theorem aliases and obstruction forms."},
                        "query_variants": None,
                        "candidate_papers": [],
                        "citation_neighbors": None,
                        "possible_variants": [],
                        "possible_counterexample_leads": [],
                    },
                }
            ]
        )

        payload = artifacts[0]["payload"]
        self.assertEqual(artifacts[0]["created_by"], "worker")
        self.assertEqual(payload["query_plan"], [{"step": "Search theorem aliases and obstruction forms."}])
        self.assertEqual(payload["query_variants"], [])
        self.assertEqual(payload["citation_neighbors"], [])
        self.assertEqual(payload["search_id"], "literature-search-1")
        self.assertGreaterEqual(len(repairs), 4)

    def test_spawned_worker_repair_fills_verdict_metadata_from_existing_fields(self):
        artifacts, repairs = repair_spawned_worker_artifacts(
            [
                {
                    "artifact_id": "verdict-repair",
                    "artifact_type": "verdict",
                    "created_by": "worker",
                    "payload": {
                        "verdict_id": "verdict-repair",
                        "route_id": "route-campaign-primary",
                        "status": "needs_human_decision",
                        "rationale": "Synthetic non-accepting verdict.",
                        "final_label": "conjectural",
                        "blocking_issues": None,
                        "accepted_evidence_refs": None,
                        "rejected_evidence_refs": None,
                        "required_next_tasks": ["human_mathematical_review"],
                    },
                }
            ]
        )

        payload = artifacts[0]["payload"]
        self.assertEqual(artifacts[0]["created_by"], "referee")
        self.assertEqual(payload["referee"], "referee")
        self.assertEqual(payload["target_type"], "route")
        self.assertEqual(payload["target_id"], "route-campaign-primary")
        self.assertEqual(payload["blocking_issues"], [])
        self.assertIn("filled_from_route_id", {repair["repair"] for repair in repairs})

    def test_spawned_worker_repair_normalizes_literature_lead_aliases(self):
        artifacts, repairs = repair_spawned_worker_artifacts(
            [
                {
                    "artifact_id": "proof-with-leads",
                    "artifact_type": "proof_attempt",
                    "created_by": "proof_worker",
                    "payload": {
                        "proof_attempt_id": "proof-with-leads",
                        "route_id": "route-campaign-primary",
                        "target_claim_id": "prop-1",
                        "author": "proof_worker",
                        "status": "partial",
                        "proof_steps": [
                            {
                                "step_id": "step-1",
                                "claim": "A lead-aware proof step.",
                                "justification": "Synthetic regression.",
                                "evidence_refs": [],
                                "provenance_label": "original_reasoning",
                            }
                        ],
                        "derived_claims": [],
                        "required_lemmas": [],
                        "evidence_refs": [],
                        "failure_diagnostics": [],
                        "used_literature_leads": "lead-1",
                        "provenance_label": "conjectural",
                    },
                },
                {
                    "artifact_id": "verdict-with-leads",
                    "artifact_type": "verdict",
                    "created_by": "referee_worker",
                    "payload": {
                        "verdict_id": "verdict-with-leads",
                        "referee": "referee",
                        "target_id": "route-campaign-primary",
                        "target_type": "route",
                        "status": "needs_human_decision",
                        "rationale": "Synthetic non-accepting verdict.",
                        "final_label": "conjectural",
                        "blocking_issues": [],
                        "accepted_evidence_refs": [],
                        "rejected_evidence_refs": [],
                        "required_next_tasks": ["human_mathematical_review"],
                        "reading_lead_refs": "lead-1",
                    },
                },
            ]
        )

        proof_payload = artifacts[0]["payload"]
        verdict_payload = artifacts[1]["payload"]
        self.assertEqual(proof_payload["literature_lead_refs"], ["lead-1"])
        self.assertEqual(verdict_payload["reviewed_literature_lead_refs"], ["lead-1"])
        self.assertIn("filled_from_used_literature_leads", {repair["repair"] for repair in repairs})
        self.assertIn("filled_from_reading_lead_refs", {repair["repair"] for repair in repairs})

    def test_spawned_worker_repair_converts_metadata_only_nested_lkb_evidence_refs(self):
        artifacts, repairs = repair_spawned_worker_artifacts(
            [
                {
                    "artifact_id": "evidence-aggregate",
                    "artifact_type": "evidence",
                    "created_by": "lkb_retrieval_dereference_worker",
                    "payload": {
                        "target_claim_id": "claim-generic",
                        "context_pack": {
                            "context_pack_id": "context-pack-generic",
                            "context_pack_path": "/Users/example/private/context-pack.jsonl",
                        },
                        "metadata_diagnostics": {
                            "skill_file_missing": "/Users/example/private/skill/SKILL.md",
                        },
                        "evidence_refs": [
                            {
                                "ref_id": "source:card-00001",
                                "source_qualified_item_id": "source:card-00001",
                                "target_claim_ids": ["claim-generic"],
                                "ref_kind": "statement_pointer",
                                "item_type": "card",
                                "verification_status": "metadata_candidate",
                                "proof_available": False,
                            },
                            {
                                "ref_id": "source:card-00002",
                                "source_qualified_item_id": "source:card-00002",
                                "target_claim_ids": ["claim-generic"],
                                "ref_kind": "proof_pointer",
                                "item_type": "card",
                                "verification_status": "metadata_candidate",
                                "proof_available": True,
                            },
                        ],
                    },
                }
            ]
        )

        serialized = json.dumps(artifacts, sort_keys=True)
        self.assertNotIn("/Users/example", serialized)
        self.assertEqual([artifact["artifact_type"] for artifact in artifacts], ["evidence", "evidence"])
        self.assertEqual({artifact["payload"]["kind"] for artifact in artifacts}, {"context_pack"})
        self.assertEqual({artifact["payload"]["claim_id"] for artifact in artifacts}, {"claim-generic"})
        self.assertTrue(all(artifact["payload"]["source_payload_included"] is False for artifact in artifacts))
        self.assertTrue(all(artifact["payload"]["dereferenced"] is False for artifact in artifacts))
        for artifact in artifacts:
            validate_artifact(artifact)
        self.assertIn("converted_nested_lkb_evidence_refs", {repair["repair"] for repair in repairs})

    def test_spawned_worker_repair_does_not_convert_nested_evidence_with_source_text(self):
        artifacts, repairs = repair_spawned_worker_artifacts(
            [
                {
                    "artifact_id": "evidence-aggregate-source-text",
                    "artifact_type": "evidence",
                    "created_by": "lkb_retrieval_dereference_worker",
                    "payload": {
                        "target_claim_id": "claim-generic",
                        "evidence_refs": [
                            {
                                "ref_id": "source:card-00001",
                                "source_qualified_item_id": "source:card-00001",
                                "source_excerpt": "forbidden source text",
                            }
                        ],
                    },
                }
            ]
        )

        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0]["artifact_id"], "evidence-aggregate-source-text")
        self.assertIn(
            "skipped_nested_lkb_evidence_conversion_source_text_present",
            {repair["repair"] for repair in repairs},
        )
        with self.assertRaises(UniLabValidationError):
            validate_artifact(artifacts[0])

    def test_campaign_cli_autonomous_host_runs_until_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            fake = _FakeSpawnedSubagentExecutor()
            argv = [
                "unilab_run_research_campaign.py",
                "--out",
                str(out_dir),
                "--worker-execution-mode",
                "spawned_subagent",
                "--autonomous-host",
                "--max-rounds",
                "3",
                "--max-tasks",
                "12",
                "--json",
            ]
            with (
                mock.patch("sys.argv", argv),
                mock.patch(
                    "scripts.unilab_run_research_campaign.CodexCliSubagentExecutor",
                    return_value=CallableSpawnedSubagentExecutor(fake),
                ),
                mock.patch("sys.stdout") as stdout,
            ):
                rc = campaign_main()
            output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            result = json.loads(output)

        self.assertEqual(rc, 0)
        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertGreaterEqual(len(fake.calls), 6)

    def test_spawned_subagent_rejects_invalid_fake_executor_output_without_completing_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            runner = CampaignRunner(
                CampaignConfig(
                    lkb_root=root,
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                    spawned_subagent_executor=CallableSpawnedSubagentExecutor(_invalid_lkb_spawned_output),
                )
            )
            state = runner.start()

            with self.assertRaises(UniLabValidationError) as raised:
                runner.step(state)
            status = summarize_ledger(state.ledger.to_dict())

        self.assertIn("cannot return proof_attempt", str(raised.exception))
        self.assertEqual(status["task_statuses"]["running"], 1)
        self.assertNotIn("completed", status["task_statuses"])
        self.assertNotIn("proof_attempt", status["artifact_counts"])

    def test_host_subagent_supervisor_runs_full_campaign_and_records_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            host = _FakeHostSubagentRuntime()
            supervisor = HostSubagentSupervisorExecutor(
                spawn_callback=host.spawn,
                wait_callback=host.wait,
                close_callback=host.close,
                timeout_seconds=5,
            )

            result = run_research_campaign(
                lkb_root=root,
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                spawned_subagent_executor=supervisor,
            )
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertGreaterEqual(result["worker_execution_record_count"], 6)
        self.assertEqual(execution["record_count"], result["worker_execution_record_count"])
        self.assertTrue(all(record["status"] == "completed" for record in execution["records"]))
        self.assertTrue(all(record["used_fallback"] is False for record in execution["records"]))
        self.assertEqual(len(host.closed), execution["record_count"])

    def test_host_subagent_supervisor_timeout_fallback_completes_full_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            host = _TimeoutHostSubagentRuntime()
            supervisor = HostSubagentSupervisorExecutor(
                spawn_callback=host.spawn,
                wait_callback=host.wait,
                close_callback=host.close,
                timeout_seconds=0.01,
            )

            result = run_research_campaign(
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                spawned_subagent_executor=supervisor,
            )
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))
            status = json.loads(Path(result["status_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertEqual(result["task_count"], 6)
        self.assertEqual(execution["record_count"], 6)
        self.assertTrue(all(record["status"] == "timed_out" for record in execution["records"]))
        self.assertTrue(all(record["used_fallback"] is True for record in execution["records"]))
        self.assertEqual(len(host.closed), 6)
        self.assertEqual(status["artifact_counts"]["verdict"], 1)

    def test_host_subagent_supervisor_first_output_guard_records_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            host = _FirstOutputGuardHostSubagentRuntime()
            supervisor = HostSubagentSupervisorExecutor(
                spawn_callback=host.spawn,
                wait_callback=host.wait,
                first_output_callback=host.first_output,
                close_callback=host.close,
                timeout_seconds=5,
                first_output_timeout_seconds=0.01,
            )

            result = run_research_campaign(
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                spawned_subagent_executor=supervisor,
            )
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["task_count"], 6)
        self.assertEqual(len(host.guard_calls), 6)
        self.assertEqual(len(host.closed), 6)
        self.assertTrue(all(record["first_output_guard_triggered"] for record in execution["records"]))
        self.assertTrue(all(record["used_fallback"] for record in execution["records"]))

    def test_host_subagent_supervisor_timeout_prefers_raced_worker_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            host = _RacedOutputHostSubagentRuntime()
            supervisor = HostSubagentSupervisorExecutor(
                spawn_callback=host.spawn,
                wait_callback=host.wait,
                close_callback=host.close,
                timeout_seconds=0.01,
            )

            result = run_research_campaign(
                lkb_root=root,
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                spawned_subagent_executor=supervisor,
            )
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["run_status"], "terminal")
        self.assertTrue(all(record["status"] == "completed" for record in execution["records"]))
        self.assertTrue(all(record["used_fallback"] is False for record in execution["records"]))
        self.assertEqual(len(host.closed), execution["record_count"])

    def test_host_subagent_supervisor_replaces_invalid_worker_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            host = _InvalidThenValidHostSubagentRuntime()
            supervisor = HostSubagentSupervisorExecutor(
                spawn_callback=host.spawn,
                wait_callback=host.wait,
                close_callback=host.close,
                timeout_seconds=5,
                max_replacements=1,
            )

            result = run_research_campaign(
                lkb_root=root,
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=12,
                worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                spawned_subagent_executor=supervisor,
            )
            execution = json.loads(Path(result["worker_execution_path"]).read_text(encoding="utf-8"))

        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["outcome"], "needs_human_decision")
        task_ids = [record["task_id"] for record in execution["records"]]
        self.assertEqual(len(task_ids), len(set(task_ids)))
        self.assertGreaterEqual(execution["record_count"], 6)
        self.assertEqual(len(host.closed), execution["record_count"] + 1)
        self.assertTrue(any(prompt.startswith("Replacement bounded UniLab worker") for prompt in host.prompts))
        first_record = execution["records"][0]
        self.assertEqual(first_record["task_id"], "task-campaign-lkb")
        self.assertTrue(first_record["replacement_used"])
        self.assertIn("cannot return proof_attempt", first_record["replacement_reason"])

    def test_host_subagent_supervisor_completed_without_output_fails_and_closes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            host = _EmptyCompletedHostSubagentRuntime()
            supervisor = HostSubagentSupervisorExecutor(
                spawn_callback=host.spawn,
                wait_callback=host.wait,
                close_callback=host.close,
                max_replacements=0,
            )
            runner = CampaignRunner(
                CampaignConfig(
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                    spawned_subagent_executor=supervisor,
                )
            )
            state = runner.start()

            with self.assertRaisesRegex(UniLabValidationError, "completed without worker output"):
                runner.step(state)

        self.assertEqual(len(host.closed), 1)

    def test_host_subagent_supervisor_rejects_stale_worker_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"
            host = _EmptyCompletedHostSubagentRuntime()
            supervisor = HostSubagentSupervisorExecutor(
                spawn_callback=host.spawn,
                wait_callback=host.wait,
                close_callback=host.close,
            )
            runner = CampaignRunner(
                CampaignConfig(
                    out_dir=out_dir,
                    worker_execution_mode=WorkerExecutionMode.SPAWNED_SUBAGENT,
                    spawned_subagent_executor=supervisor,
                )
            )
            state = runner.start()
            stale = out_dir / "worker-output" / "task-campaign-lkb.json"
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_text("{}\n", encoding="utf-8")

            with self.assertRaisesRegex(UniLabValidationError, "refuses stale worker output"):
                runner.step(state)

        self.assertEqual(host.spawned, [])

    def test_autonomous_campaign_without_lkb_target_stops_with_next_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "campaign"

            result = run_research_campaign(
                out_dir=out_dir,
                max_rounds=4,
                max_tasks=20,
            )

            verdict = json.loads(Path(result["verdict_path"]).read_text(encoding="utf-8"))
            report = Path(result["report_path"]).read_text(encoding="utf-8")

        self.assertEqual(result["run_status"], "terminal")
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertEqual(result["next_recommended_action"]["worker_type"], "human_mathematical_review")
        self.assertIn("real proof worker", result["next_recommended_action"]["action"])
        self.assertEqual(verdict["latest"]["payload"]["status"], "needs_more_evidence")
        self.assertIn("No proof-cited, target-aligned dereferenced LKB", verdict["latest"]["payload"]["blocking_issues"][0])
        self.assertIn("Next recommended action", report)

    def test_next_action_prioritizes_human_decision_over_proof_revision(self):
        runner = CampaignRunner(CampaignConfig(out_dir=Path("/private/tmp/unilab-next-action-test")))
        state = CampaignState(
            proposition=PropositionInput(
                proposition_id="prop-next-action",
                title="Next action regression",
                statement="Synthetic next-action regression.",
            ),
            route_id="route-campaign-primary",
            ledger=ProofLedger(),
            outcome=CampaignOutcome.NEEDS_HUMAN_DECISION,
            run_status=CampaignRunStatus.TERMINAL,
        )

        action = runner._next_recommended_action(
            state,
            latest_verdict_payload={
                "required_next_tasks": ["proof_revision", "human_mathematical_review"],
            },
        )

        self.assertEqual(action["worker_type"], "human_mathematical_review")

    def test_research_campaign_can_enable_metadata_safe_literature_search_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"

            result = run_research_campaign(
                lkb_root=root,
                out_dir=out_dir,
                max_rounds=3,
                max_tasks=14,
                literature_search_enabled=True,
            )

            status = json.loads(Path(result["status_path"]).read_text(encoding="utf-8"))
            literature = json.loads(Path(result["literature_search_path"]).read_text(encoding="utf-8"))
            task_graph = json.loads(Path(result["task_graph_path"]).read_text(encoding="utf-8"))
            ledger = json.loads(Path(result["ledger_json_path"]).read_text(encoding="utf-8"))
            verdict = json.loads(Path(result["verdict_path"]).read_text(encoding="utf-8"))
            report = Path(result["report_path"]).read_text(encoding="utf-8")

        latest = literature["latest"]
        latest_payload = latest["payload"]
        initial_nodes = task_graph["task_graphs"][0]["payload"]["nodes"]
        proof_node = next(node for node in initial_nodes if node["task_id"] == "task-campaign-proof")
        proof_artifact = next(
            artifact for artifact in ledger["artifacts"] if artifact["artifact_type"] == "proof_attempt"
        )
        latest_verdict_payload = verdict["latest"]["payload"]
        graph_ids = {graph["payload"]["task_graph_id"] for graph in task_graph["task_graphs"]}
        task_ids = {
            task["task_id"]
            for task in status["tasks"]
        }
        external_evidence = [
            artifact
            for artifact in ledger["artifacts"]
            if artifact["artifact_type"] == "evidence"
            and artifact["payload"].get("kind") == "external_source"
        ]

        self.assertTrue(result["literature_search_enabled"])
        self.assertEqual(result["outcome"], "needs_human_decision")
        self.assertGreaterEqual(result["task_count"], 11)
        self.assertIn("task-graph-campaign-literature-response", graph_ids)
        self.assertIn("task-campaign-literature-variant-audit", task_ids)
        self.assertIn("task-campaign-literature-counterexample-review", task_ids)
        self.assertIn("task-campaign-literature-novelty-review", task_ids)
        self.assertEqual(status["artifact_counts"]["literature_search"], 2)
        self.assertIn("task-campaign-literature-followup", task_ids)
        self.assertIn("literature_search_worker", result["worker_roles_used"])
        self.assertIn("skeptic_worker", result["worker_roles_used"])
        self.assertEqual(latest["artifact_type"], "literature_search")
        self.assertTrue(latest_payload["metadata_only"])
        self.assertFalse(latest_payload["source_payload_included"])
        self.assertFalse(latest_payload["external_api_used"])
        self.assertGreaterEqual(len(latest_payload["reading_leads"]), 1)
        self.assertGreaterEqual(len(latest_payload["proof_strategy_leads"]), 1)
        self.assertNotIn("abstract", json.dumps(latest_payload).lower())
        self.assertIn("task-campaign-literature-search", proof_node["depends_on"])
        skeptic_task = next(task for task in status["tasks"] if task["task_id"] == "task-campaign-skeptic")
        self.assertIn("task-campaign-literature-search", skeptic_task["input_refs"])
        self.assertGreaterEqual(len(external_evidence), 1)
        self.assertTrue(all(item["payload"]["source_payload_included"] is False for item in external_evidence))
        self.assertGreaterEqual(len(proof_artifact["payload"]["literature_context_evidence_refs"]), 1)
        self.assertGreaterEqual(len(proof_artifact["payload"]["literature_lead_refs"]), 1)
        self.assertGreaterEqual(len(proof_artifact["payload"]["literature_next_actions"]), 1)
        self.assertGreaterEqual(len(latest_verdict_payload["reviewed_literature_evidence_refs"]), 1)
        self.assertFalse(
            set(latest_verdict_payload["accepted_evidence_refs"])
            & {artifact["artifact_id"] for artifact in external_evidence}
        )
        self.assertGreaterEqual(len(latest_verdict_payload["reviewed_literature_lead_refs"]), 1)
        self.assertGreaterEqual(len(latest_verdict_payload["literature_next_actions"]), 1)
        self.assertIn("Literature Search Summary", report)
        self.assertIn("Literature lead refs", report)
        self.assertIn("Literature context evidence refs", report)
        self.assertIn("Reviewed literature lead refs", report)
        self.assertIn("Reviewed literature evidence refs", report)
        self.assertIn("Reading leads", report)
        self.assertIn("Novelty risk", report)
        self.assertIn("Quality decision", report)
        self.assertIn("Recommended follow-up tasks", report)

    def test_research_campaign_can_use_arxiv_metadata_backend_for_literature_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            backend_result = LiteratureSearchResult(
                backend="arxiv",
                query_variants=["Boolean algebra identity theorem"],
                candidate_papers=[
                    {
                        "candidate_id": "arxiv-2401-00001",
                        "title": "A metadata-only Boolean algebra identity variant",
                        "authors": ["A. Author"],
                        "year": "2024",
                        "source": "arxiv",
                        "paper_id": "2401.00001",
                        "url": "https://arxiv.org/abs/2401.00001",
                        "doi": "",
                        "why_relevant": "Returned by fake arXiv metadata backend for campaign integration.",
                        "support_status": "externally sourced",
                    }
                ],
            )

            with mock.patch("unilab.execution.search_literature_metadata", return_value=backend_result):
                result = run_research_campaign(
                    lkb_root=root,
                    out_dir=out_dir,
                    max_rounds=3,
                    max_tasks=14,
                    literature_search_enabled=True,
                    literature_backend="arxiv",
                    literature_max_results=1,
                )

            literature = json.loads(Path(result["literature_search_path"]).read_text(encoding="utf-8"))
            task_graph = json.loads(Path(result["task_graph_path"]).read_text(encoding="utf-8"))

        latest_payload = literature["latest"]["payload"]
        graph_ids = {graph["payload"]["task_graph_id"] for graph in task_graph["task_graphs"]}
        serialized = json.dumps(latest_payload).lower()
        self.assertEqual(result["literature_backend"], "arxiv")
        self.assertTrue(latest_payload["external_api_used"])
        self.assertEqual(latest_payload["backend"], "arxiv")
        self.assertEqual(latest_payload["candidate_papers"][0]["paper_id"], "2401.00001")
        self.assertEqual(latest_payload["reading_leads"][0]["candidate_id"], "arxiv-2401-00001")
        self.assertIn("task-graph-campaign-literature-response", graph_ids)
        self.assertNotIn("abstract", serialized)

    def test_literature_candidate_review_uses_generic_acronym_variant_signal(self):
        proposition = PropositionInput(
            proposition_id="prop-acronym",
            title="Long hypothesis implies target conclusion",
            statement="Long hypothesis implies target conclusion.",
            keywords=["Long hypothesis", "target conclusion"],
        )

        label = _classify_literature_candidate(
            {
                "title": "LH implies TC",
                "matched_terms": ["lh", "implies"],
                "relevance_score": 7,
            },
            proposition=proposition,
        )

        self.assertEqual(label, "variant")

    def test_local_fallback_closes_literature_candidate_review_to_followup_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            backend_result = LiteratureSearchResult(
                backend="arxiv",
                query_variants=["alpha beta"],
                candidate_papers=[
                    {
                        "candidate_id": "candidate-1",
                        "title": "Alpha Beta",
                        "authors": ["A. Author"],
                        "year": "2024",
                        "source": "arxiv",
                        "paper_id": "2401.00001",
                        "url": "https://example.invalid/2401.00001",
                        "doi": "",
                        "why_relevant": "Synthetic metadata-only candidate.",
                        "support_status": "externally sourced",
                        "relevance_score": 9,
                        "matched_terms": ["alpha", "beta"],
                        "query_source": "alpha beta",
                    }
                ],
            )

            with mock.patch("unilab.execution.search_literature_metadata", return_value=backend_result):
                result = run_research_campaign(
                    lkb_root=root,
                    out_dir=out_dir,
                    max_rounds=3,
                    max_tasks=18,
                    literature_search_enabled=True,
                    literature_backend="arxiv",
                    literature_max_results=1,
                )

            status = json.loads(Path(result["status_path"]).read_text(encoding="utf-8"))
            report = Path(result["report_path"]).read_text(encoding="utf-8")

        task_ids = {task["task_id"] for task in status["tasks"]}
        self.assertIn("task-campaign-literature-candidate-review", task_ids)
        self.assertIn("task-campaign-literature-reviewed-followup", task_ids)
        self.assertIn("Candidate review artifacts: 1", report)
        self.assertIn("Candidate review labels", report)

    def test_handoff_campaign_collects_multi_role_outputs_and_reaches_revision_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            start_result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--lkb-root",
                    str(root),
                    "--out",
                    str(out_dir),
                    "--max-rounds",
                    "3",
                    "--max-tasks",
                    "12",
                    "--worker-execution-mode",
                    "handoff",
                    "--json",
                ]
            )

            self.assertEqual(start_result["run_status"], "awaiting_worker_output")
            self.assertEqual(start_result["awaiting_task_id"], "task-campaign-lkb")

            seen_tasks = []
            result = start_result
            while result["awaiting_task_id"] and result["awaiting_task_id"] != "task-campaign-followup-1-proof":
                task_id = result["awaiting_task_id"]
                seen_tasks.append(task_id)
                _write_local_fallback_output(out_dir, task_id)
                result = _run_cli(
                    [
                        "unilab_run_research_campaign.py",
                        "--resume",
                        str(out_dir),
                        "--max-rounds",
                        "3",
                        "--max-tasks",
                        "12",
                        "--worker-execution-mode",
                        "handoff",
                        "--collect",
                        "--json",
                    ]
                )

            status = json.loads(Path(result["status_path"]).read_text(encoding="utf-8"))
            report = Path(result["report_path"]).read_text(encoding="utf-8")

        self.assertEqual(
            seen_tasks,
            [
                "task-campaign-lkb",
                "task-campaign-definition-audit",
                "task-campaign-counterexample",
                "task-campaign-proof",
                "task-campaign-skeptic",
                "task-campaign-referee",
            ],
        )
        self.assertEqual(result["run_status"], "awaiting_worker_output")
        self.assertEqual(result["awaiting_task_id"], "task-campaign-followup-1-proof")
        self.assertEqual(result["task_count"], 6)
        self.assertEqual(status["artifact_counts"]["task_graph"], 2)
        self.assertEqual(status["verdict_statuses"], {"inconclusive": 1})
        self.assertIn("Worker execution mode: handoff", report)
        self.assertIn("Referee Verdicts", report)

    def test_handoff_collects_real_metadata_literature_search_and_appends_response_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--lkb-root",
                    str(root),
                    "--out",
                    str(out_dir),
                    "--max-rounds",
                    "3",
                    "--max-tasks",
                    "14",
                    "--worker-execution-mode",
                    "handoff",
                    "--enable-literature-search",
                    "--json",
                ]
            )
            while result["awaiting_task_id"] != "task-campaign-literature-search":
                _write_local_fallback_output(out_dir, result["awaiting_task_id"])
                result = _run_cli(
                    [
                        "unilab_run_research_campaign.py",
                        "--resume",
                        str(out_dir),
                        "--max-rounds",
                        "3",
                        "--max-tasks",
                        "14",
                        "--worker-execution-mode",
                        "handoff",
                        "--collect",
                        "--json",
                    ]
                )
            _write_worker_output(
                out_dir,
                "task-campaign-literature-search",
                _metadata_literature_search_artifact(),
            )
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--max-rounds",
                    "3",
                    "--max-tasks",
                    "14",
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
            literature_projection = json.loads((out_dir / "projections" / "literature.json").read_text(encoding="utf-8"))

        task_ids = {task["task_id"] for task in status["tasks"]}
        self.assertEqual(result["awaiting_task_id"], "task-campaign-literature-candidate-review")
        self.assertEqual(status["artifact_counts"]["literature_search"], 1)
        self.assertIn("task-campaign-literature-candidate-review", task_ids)
        self.assertNotIn("task-campaign-literature-reviewed-variant-audit", task_ids)
        self.assertEqual(
            literature_projection["literature"][0]["recommended_task_types"],
            [
                "counterexample_worker",
                "definition_assumption_auditor",
                "human_novelty_review",
                "literature_candidate_review",
            ],
        )

    def test_handoff_collects_literature_candidate_review_and_routes_followup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--lkb-root",
                    str(root),
                    "--out",
                    str(out_dir),
                    "--max-rounds",
                    "3",
                    "--max-tasks",
                    "16",
                    "--worker-execution-mode",
                    "handoff",
                    "--enable-literature-search",
                    "--json",
                ]
            )
            while result["awaiting_task_id"] != "task-campaign-literature-search":
                _write_local_fallback_output(out_dir, result["awaiting_task_id"])
                result = _run_cli(
                    [
                        "unilab_run_research_campaign.py",
                        "--resume",
                        str(out_dir),
                        "--max-rounds",
                        "3",
                        "--max-tasks",
                        "16",
                        "--worker-execution-mode",
                        "handoff",
                        "--collect",
                        "--json",
                    ]
                )
            _write_worker_output(out_dir, "task-campaign-literature-search", _metadata_literature_search_artifact())
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--max-rounds",
                    "3",
                    "--max-tasks",
                    "16",
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )
            self.assertEqual(result["awaiting_task_id"], "task-campaign-literature-candidate-review")

            _write_worker_output(
                out_dir,
                "task-campaign-literature-candidate-review",
                _literature_candidate_review_objection(review_label="variant"),
            )
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--max-rounds",
                    "3",
                    "--max-tasks",
                    "16",
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
            task_graph = json.loads((out_dir / "task-graph.json").read_text(encoding="utf-8"))

        task_ids = {task["task_id"] for task in status["tasks"]}
        graph_ids = {graph["payload"]["task_graph_id"] for graph in task_graph["task_graphs"]}
        self.assertEqual(result["awaiting_task_id"], "task-campaign-literature-reviewed-variant-audit")
        self.assertIn("task-graph-campaign-literature-review-response", graph_ids)
        self.assertIn("task-campaign-literature-reviewed-variant-audit", task_ids)
        self.assertEqual(status["artifact_counts"]["objection"], 2)

    def test_handoff_collect_rejects_invalid_worker_output_without_completing_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "campaign"
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--lkb-root",
                    str(root),
                    "--out",
                    str(out_dir),
                    "--worker-execution-mode",
                    "handoff",
                    "--json",
                ]
            )
            invalid = build_artifact_template(
                artifact_type="proof_attempt",
                route_id="route-campaign-primary",
                target_claim_id=result["proposition"]["proposition_id"],
                author="proof_worker",
                artifact_id="proof-invalid-lkb-output",
            )
            output_path = out_dir / "worker-output" / f"{result['awaiting_task_id']}.json"
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(invalid, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            argv = [
                "unilab_run_research_campaign.py",
                "--resume",
                str(out_dir),
                "--worker-execution-mode",
                "handoff",
                "--collect",
                "--json",
            ]
            with mock.patch("sys.argv", argv), mock.patch("sys.stderr") as stderr:
                rc = campaign_main()
            error_output = "".join(call.args[0] for call in stderr.write.call_args_list if call.args)
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))

        self.assertEqual(rc, 2)
        self.assertIn("cannot return proof_attempt", error_output)
        self.assertEqual(status["task_statuses"]["running"], 1)
        self.assertNotIn("completed", status["task_statuses"])
        self.assertNotIn("proof_attempt", status["artifact_counts"])

    def test_handoff_collect_rejects_semantically_incomplete_proof_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = _start_handoff_campaign(Path(tmp))
            _collect_with_local_fallback_until(out_dir, "task-campaign-proof")
            proof = _proof_artifact(
                status="complete",
                proof_steps=[],
                failure_diagnostics=[],
            )
            _write_worker_output(out_dir, "task-campaign-proof", proof)
            rc, error_output = _run_cli_failure(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))

        self.assertEqual(rc, 2)
        self.assertIn("proof_steps or failure_diagnostics", error_output)
        self.assertEqual(status["task_statuses"]["running"], 1)

    def test_spawned_collect_repairs_structural_proof_step_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = _start_handoff_campaign(Path(tmp))
            _collect_with_local_fallback_until(out_dir, "task-campaign-proof")
            proof = _proof_artifact(
                status="partial",
                proof_steps=[
                    {
                        "step_id": "step-1",
                        "description": "A worker-authored step already states the claim.",
                        "rationale": "A worker-authored rationale already justifies the step.",
                        "provenance_label": "original_reasoning",
                    }
                ],
                failure_diagnostics=["Synthetic spawned-subagent structural repair regression."],
            )
            _write_worker_output(out_dir, "task-campaign-proof", proof)
            result = _run_cli(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--worker-execution-mode",
                    "spawned_subagent",
                    "--collect",
                    "--json",
                ]
            )
            execution = json.loads((out_dir / "worker-execution.json").read_text(encoding="utf-8"))
            proof_artifact = json.loads(
                (out_dir / "worker-artifacts" / "proof-semantic-regression.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result["awaiting_task_id"], "task-campaign-skeptic")
        self.assertGreaterEqual(execution["records"][-1]["schema_repair_count"], 3)
        step = proof_artifact["payload"]["proof_steps"][0]
        self.assertEqual(step["claim"], "A worker-authored step already states the claim.")
        self.assertEqual(step["justification"], "A worker-authored rationale already justifies the step.")
        self.assertEqual(step["evidence_refs"], [])
        self.assertEqual(step["provenance_label"], "original reasoning")

    def test_handoff_collect_rejects_unknown_evidence_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = _start_handoff_campaign(Path(tmp))
            _collect_with_local_fallback_until(out_dir, "task-campaign-proof")
            proof = _proof_artifact(
                status="partial",
                proof_steps=[
                    {
                        "step_id": "step-1",
                        "claim": "A proof step cites missing evidence.",
                        "justification": "Regression test.",
                        "evidence_refs": ["missing-evidence"],
                        "provenance_label": "original reasoning",
                    }
                ],
                evidence_refs=["missing-evidence"],
            )
            _write_worker_output(out_dir, "task-campaign-proof", proof)
            rc, error_output = _run_cli_failure(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )

        self.assertEqual(rc, 2)
        self.assertIn("unknown artifact", error_output)

    def test_handoff_collect_rejects_lkb_supported_step_without_lkb_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = _start_handoff_campaign(Path(tmp))
            _collect_with_local_fallback_until(out_dir, "task-campaign-proof")
            proof = _proof_artifact(
                status="partial",
                proof_steps=[
                    {
                        "step_id": "step-1",
                        "claim": "A proof step claims LKB support without evidence.",
                        "justification": "Regression test.",
                        "evidence_refs": [],
                        "provenance_label": "LKB-supported",
                    }
                ],
            )
            _write_worker_output(out_dir, "task-campaign-proof", proof)
            rc, error_output = _run_cli_failure(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )

        self.assertEqual(rc, 2)
        self.assertIn("LKB-supported proof step requires evidence_refs", error_output)

    def test_handoff_collect_rejects_snake_case_lkb_supported_step_without_lkb_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = _start_handoff_campaign(Path(tmp))
            _collect_with_local_fallback_until(out_dir, "task-campaign-proof")
            proof = _proof_artifact(
                status="partial",
                proof_steps=[
                    {
                        "step_id": "step-1",
                        "claim": "A proof step claims LKB support without evidence.",
                        "justification": "Regression test.",
                        "evidence_refs": [],
                        "provenance_label": "lkb_supported",
                    }
                ],
            )
            _write_worker_output(out_dir, "task-campaign-proof", proof)
            rc, error_output = _run_cli_failure(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )

        self.assertEqual(rc, 2)
        self.assertIn("LKB-supported proof step requires evidence_refs", error_output)

    def test_handoff_collect_rejects_invalid_referee_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = _start_handoff_campaign(Path(tmp))
            _collect_with_local_fallback_until(out_dir, "task-campaign-referee")
            verdict = {
                "artifact_id": "verdict-invalid-status",
                "artifact_type": "verdict",
                "created_by": "referee",
                "payload": {
                    "verdict_id": "verdict-invalid-status",
                    "referee": "referee",
                    "target_type": "route",
                    "target_id": "route-campaign-primary",
                    "status": "maybe",
                    "rationale": "Invalid status regression.",
                    "final_label": "conjectural",
                    "blocking_issues": [],
                    "accepted_evidence_refs": [],
                    "rejected_evidence_refs": [],
                    "required_next_tasks": [],
                },
            }
            _write_worker_output(out_dir, "task-campaign-referee", verdict)
            rc, error_output = _run_cli_failure(
                [
                    "unilab_run_research_campaign.py",
                    "--resume",
                    str(out_dir),
                    "--worker-execution-mode",
                    "handoff",
                    "--collect",
                    "--json",
                ]
            )

        self.assertEqual(rc, 2)
        self.assertIn("invalid verdict status", error_output)


class _FakeSpawnedSubagentExecutor:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fallback = LocalFallbackExecution()

    def __call__(self, *, state, task, scheduled):
        self.calls.append(str(scheduled["spawn_request"]["task_id"]))
        artifacts = self.fallback.build_outputs(state=state, task=task)
        for artifact in artifacts:
            payload = artifact.setdefault("payload", {})
            if isinstance(payload, dict):
                payload["worker_execution_mode"] = "spawned_subagent"
        return artifacts


class _FakeHostSubagentRuntime:
    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.closed: list[str] = []
        self.fallback = LocalFallbackExecution()

    def spawn(self, *, spawn_request, **kwargs):
        task_id = str(spawn_request["task_id"])
        self.spawned.append(task_id)
        return {"agent_id": f"agent-{task_id}"}

    def wait(self, *, state, task, **kwargs):
        return HostSubagentWaitResult(
            status=HostSubagentStatus.COMPLETED,
            output_artifacts=self.fallback.build_outputs(state=state, task=task),
        )

    def close(self, *, agent_handle, **kwargs):
        self.closed.append(str(agent_handle["agent_id"]))


class _TimeoutHostSubagentRuntime:
    def __init__(self) -> None:
        self.closed: list[str] = []

    def spawn(self, *, spawn_request, **kwargs):
        return {"agent_id": f"agent-{spawn_request['task_id']}"}

    def wait(self, **kwargs):
        return HostSubagentWaitResult(
            status=HostSubagentStatus.TIMED_OUT,
            message="Synthetic host timeout.",
        )

    def close(self, *, agent_handle, **kwargs):
        self.closed.append(str(agent_handle["agent_id"]))


class _FirstOutputGuardHostSubagentRuntime:
    def __init__(self) -> None:
        self.closed: list[str] = []
        self.guard_calls: list[str] = []
        self.wait_calls: dict[str, int] = {}

    def spawn(self, *, spawn_request, **kwargs):
        return {"agent_id": f"agent-{spawn_request['task_id']}"}

    def wait(self, *, agent_handle, **kwargs):
        agent_id = str(agent_handle["agent_id"])
        self.wait_calls[agent_id] = self.wait_calls.get(agent_id, 0) + 1
        if self.wait_calls[agent_id] == 1:
            return HostSubagentWaitResult(
                status=HostSubagentStatus.TIMED_OUT,
                message="Synthetic first-output timeout.",
            )
        return HostSubagentWaitResult(
            status=HostSubagentStatus.COMPLETED,
            message="Synthetic second wait after first-output guard.",
        )

    def first_output(self, *, expected_output_path, spawn_request, **kwargs):
        self.guard_calls.append(str(spawn_request["task_id"]))
        artifacts = spawn_request["fallback_output_artifacts"]
        expected_output_path.parent.mkdir(parents=True, exist_ok=True)
        expected_output_path.write_text(json.dumps(artifacts[0], indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def close(self, *, agent_handle, **kwargs):
        self.closed.append(str(agent_handle["agent_id"]))


class _RacedOutputHostSubagentRuntime(_FakeHostSubagentRuntime):
    def wait(self, *, expected_output_path, state, task, **kwargs):
        artifacts = self.fallback.build_outputs(state=state, task=task)
        expected_output_path.parent.mkdir(parents=True, exist_ok=True)
        expected_output_path.write_text(json.dumps(artifacts, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return HostSubagentWaitResult(
            status=HostSubagentStatus.TIMED_OUT,
            message="Synthetic timeout raced with worker output.",
        )


class _InvalidThenValidHostSubagentRuntime(_FakeHostSubagentRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []
        self.wait_count = 0

    def spawn(self, *, prompt, spawn_request, **kwargs):
        self.prompts.append(str(prompt))
        return super().spawn(spawn_request=spawn_request, **kwargs)

    def wait(self, *, state, task, **kwargs):
        self.wait_count += 1
        if self.wait_count == 1:
            return HostSubagentWaitResult(
                status=HostSubagentStatus.COMPLETED,
                output_artifacts=[
                    {
                        "artifact_id": "invalid-proof-for-lkb",
                        "artifact_type": "proof_attempt",
                        "created_by": "worker",
                        "payload": {
                            "proof_attempt_id": "invalid-proof-for-lkb",
                            "route_id": "route-campaign-primary",
                            "target_claim_id": "prop-invalid",
                            "author": "wrong_worker",
                            "status": "blocked",
                            "proof_steps": [],
                            "derived_claims": [],
                            "required_lemmas": [],
                            "evidence_refs": [],
                            "failure_diagnostics": ["Wrong artifact type for LKB worker."],
                            "provenance_label": "conjectural",
                        },
                    }
                ],
            )
        return super().wait(state=state, task=task, **kwargs)


class _EmptyCompletedHostSubagentRuntime:
    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.closed: list[str] = []

    def spawn(self, *, spawn_request, **kwargs):
        task_id = str(spawn_request["task_id"])
        self.spawned.append(task_id)
        return {"agent_id": f"agent-{task_id}"}

    def wait(self, **kwargs):
        return HostSubagentWaitResult(status=HostSubagentStatus.COMPLETED)

    def close(self, *, agent_handle, **kwargs):
        self.closed.append(str(agent_handle["agent_id"]))


class _SequenceCodexCommandRunner:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.call_count = 0
        self.prompts: list[str] = []

    def __call__(self, command, **kwargs):
        self.prompts.append(str(kwargs["input"]))
        response_path = Path(command[command.index("--output-last-message") + 1])
        response_path.write_text(self.responses[self.call_count], encoding="utf-8")
        self.call_count += 1
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


class _FallbackCodexCommandRunner:
    def __init__(self) -> None:
        self.call_count = 0

    def __call__(self, command, **kwargs):
        prompt = str(kwargs["input"])
        marker = "Direct fallback artifacts:\n```json\n"
        if marker in prompt:
            start = prompt.index(marker) + len(marker)
            end = prompt.index("\n```", start)
            artifact = json.loads(prompt[start:end])[0]
        elif "Worker type: proof_worker" in prompt:
            artifact = {
                "artifact_id": "proof-fake-codex-cli",
                "artifact_type": "proof_attempt",
                "created_by": "worker",
                "payload": {
                    "proof_attempt_id": "proof-fake-codex-cli",
                    "route_id": "route-campaign-primary",
                    "target_claim_id": "prop-campaign-user-needed",
                    "author": "proof_worker",
                    "status": "partial",
                    "proof_steps": [
                        {
                            "step_id": "step-1",
                            "claim": "Synthetic bounded proof step.",
                            "justification": "Exercise autonomous host collection.",
                            "evidence_refs": [],
                            "provenance_label": "original reasoning",
                        }
                    ],
                    "derived_claims": [],
                    "required_lemmas": [],
                    "evidence_refs": [],
                    "failure_diagnostics": ["Synthetic proof remains partial."],
                    "provenance_label": "conjectural",
                },
            }
        else:
            artifact = {
                "artifact_id": "verdict-fake-codex-cli",
                "artifact_type": "verdict",
                "created_by": "referee",
                "payload": {
                    "verdict_id": "verdict-fake-codex-cli",
                    "referee": "referee",
                    "target_id": "route-campaign-primary",
                    "target_type": "route",
                    "status": "needs_human_decision",
                    "rationale": "Synthetic autonomous host referee stop.",
                    "final_label": "conjectural",
                    "blocking_issues": ["Synthetic review is not a mathematical certification."],
                    "accepted_evidence_refs": [],
                    "rejected_evidence_refs": [],
                    "required_next_tasks": ["human_mathematical_review"],
                },
            }
        response_path = Path(command[command.index("--output-last-message") + 1])
        response_path.write_text(json.dumps(artifact), encoding="utf-8")
        self.call_count += 1
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


class _TimeoutCodexCommandRunner:
    def __call__(self, command, **kwargs):
        raise subprocess.TimeoutExpired(
            command,
            kwargs["timeout"],
            output="partial stdout from codex",
            stderr="partial stderr from codex",
        )


def _invalid_lkb_spawned_output(*, state, task, scheduled):
    return build_artifact_template(
        artifact_type="proof_attempt",
        route_id="route-campaign-primary",
        target_claim_id=state.proposition.proposition_id,
        author="proof_worker",
        artifact_id="proof-invalid-spawned-lkb-output",
    )


def _write_context_pack(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    source = root / "references/tex-source/general-logic/source-a/cleaned/body.tex"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("\n" * 7 + "For every Boolean value b, b AND true equals b.\n\n"
                      + "If b is true the conjunction is true.\nIf b is false the conjunction is false.\n"
                      + "These two cases exhaust the Boolean values.\n", encoding="utf-8")
    (root / "ebook-tex-context-pack.jsonl").write_text(
        json.dumps(
            {
                "primary_cards": [
                    {
                        "item_id": "source-a:card-00001",
                        "card_id": "card-00001",
                        "source_key": "source-a",
                        "item_type": "theorem",
                        "card_type": "theorem",
                        "display_title": "Proposition - A modest Boolean algebra identity",
                        "generated_title": "Proposition - A modest Boolean algebra identity",
                        "proof_available": True,
                        "proof_pointer": {"proof_range": {"line_start": 10, "line_end": 12}},
                        "statement_pointer": {"statement_range": {"line_start": 8, "line_end": 8}},
                        "statement_line_count": 1,
                        "needs_range_review": False,
                        "keywords": ["Boolean algebra", "identity"],
                    }
                ],
                "supporting_cards": [],
                "background_definitions": [],
                "context_items": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _run_cli(argv: list[str]) -> dict:
    with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
        rc = campaign_main()
    output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
    result = json.loads(output)
    if rc != 0:
        raise AssertionError(f"campaign CLI failed with {rc}: {result}")
    return result


def _run_cli_failure(argv: list[str]) -> tuple[int, str]:
    with mock.patch("sys.argv", argv), mock.patch("sys.stderr") as stderr:
        rc = campaign_main()
    error_output = "".join(call.args[0] for call in stderr.write.call_args_list if call.args)
    return rc, error_output


def _start_handoff_campaign(tmp: Path) -> Path:
    root = tmp / "lkb"
    _write_context_pack(root)
    out_dir = tmp / "campaign"
    result = _run_cli(
        [
            "unilab_run_research_campaign.py",
            "--lkb-root",
            str(root),
            "--out",
            str(out_dir),
            "--worker-execution-mode",
            "handoff",
            "--json",
        ]
    )
    if result["run_status"] != "awaiting_worker_output":
        raise AssertionError(result)
    return out_dir


def _collect_with_local_fallback_until(out_dir: Path, target_task_id: str) -> dict:
    state = json.loads((out_dir / "campaign-state.json").read_text(encoding="utf-8"))
    result = {"awaiting_task_id": state.get("awaiting_task_id", "")}
    while result["awaiting_task_id"] and result["awaiting_task_id"] != target_task_id:
        task_id = result["awaiting_task_id"]
        _write_local_fallback_output(out_dir, task_id)
        result = _run_cli(
            [
                "unilab_run_research_campaign.py",
                "--resume",
                str(out_dir),
                "--worker-execution-mode",
                "handoff",
                "--collect",
                "--json",
            ]
        )
    if result["awaiting_task_id"] != target_task_id:
        raise AssertionError(result)
    return result


def _write_local_fallback_output(out_dir: Path, task_id: str) -> None:
    runner = CampaignRunner(CampaignConfig(out_dir=out_dir, worker_execution_mode="handoff"))
    state = runner.resume()
    task = find_task_by_id(state.ledger.to_dict(), task_id)
    artifacts = LocalFallbackExecution().build_outputs(state=state, task=task)
    path = out_dir / "worker-output" / f"{task_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(artifacts, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_worker_output(out_dir: Path, task_id: str, artifact: dict) -> None:
    path = out_dir / "worker-output" / f"{task_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _proof_artifact(
    *,
    status: str,
    proof_steps: list[dict],
    failure_diagnostics: list[str] | None = None,
    evidence_refs: list[str] | None = None,
) -> dict:
    return {
        "artifact_id": "proof-semantic-regression",
        "artifact_type": "proof_attempt",
        "created_by": "worker",
        "payload": {
            "proof_attempt_id": "proof-semantic-regression",
            "route_id": "route-campaign-primary",
            "target_claim_id": "prop-lkb-source-a-card-00001",
            "author": "proof_worker",
            "status": status,
            "proof_steps": proof_steps,
            "derived_claims": [],
            "required_lemmas": [],
            "evidence_refs": evidence_refs or [],
            "failure_diagnostics": failure_diagnostics or [],
            "provenance_label": "conjectural",
        },
    }


def _metadata_literature_search_artifact() -> dict:
    return {
        "artifact_id": "literature-search-task-campaign-literature-search",
        "artifact_type": "literature_search",
        "created_by": "worker",
        "payload": {
            "search_id": "literature-search-task-campaign-literature-search",
            "route_id": "route-campaign-primary",
            "target_claim_id": "prop-lkb-source-a-card-00001",
            "author": "literature_search_worker",
            "metadata_only": True,
            "source_payload_included": False,
            "external_api_used": True,
            "backend": "arxiv_metadata",
            "query_plan": [
                "Search theorem aliases, weaker hypotheses, and counterexample metadata leads.",
            ],
            "query_variants": [
                "alpha beta weaker hypotheses",
                "alpha beta counterexample",
            ],
            "candidate_papers": [
                {
                    "candidate_id": "arxiv-candidate-1",
                    "title": "Metadata-only candidate for an alpha beta variant",
                    "authors": ["A. Author"],
                    "year": "2024",
                    "source": "arxiv",
                    "paper_id": "2401.00001",
                    "url": "https://arxiv.org/abs/2401.00001",
                    "doi": "",
                    "why_relevant": "The title metadata suggests a possible variant of the target theme.",
                    "support_status": "externally sourced",
                    "relevance_score": 9,
                    "matched_terms": ["alpha", "beta"],
                    "query_source": "alpha beta",
                }
            ],
            "citation_neighbors": [],
            "possible_variants": [
                {
                    "variant_type": "hypothesis_change",
                    "description": "Check whether the candidate conclusion appears under stronger assumptions.",
                    "confidence": "medium",
                }
            ],
            "possible_counterexample_leads": [
                {
                    "lead_type": "missing_hypothesis",
                    "description": "Check metadata leads for failures when the assumed closure condition is removed.",
                    "confidence": "medium",
                }
            ],
            "novelty_risk": "high",
            "source_support_label": "externally sourced",
        },
    }


def _literature_candidate_review_objection(*, review_label: str) -> dict:
    return {
        "artifact_id": "objection-task-campaign-literature-candidate-review",
        "artifact_type": "objection",
        "created_by": "worker",
        "payload": {
            "objection_id": "objection-task-campaign-literature-candidate-review",
            "target_type": "literature_search",
            "target_id": "literature-search-task-campaign-literature-search",
            "author": "literature_search_worker",
            "severity": "needs_review",
            "summary": "Metadata-only candidate review completed.",
            "details": [
                "Reviewed sanitized candidate metadata only.",
                "No source text, proof text, abstract, PDF, OCR, or raw source payload was used.",
            ],
            "suggested_next_tasks": ["route_by_review_label"],
            "provenance_label": "unverified",
            "literature_candidate_review": {
                "review_id": "literature-review-task-campaign-literature-candidate-review",
                "metadata_only": True,
                "source_payload_included": False,
                "candidate_outcomes": [
                    {
                        "candidate_id": "arxiv-candidate-1",
                        "review_label": review_label,
                        "rationale": "Synthetic metadata-only review label for campaign routing.",
                    }
                ],
            },
        },
    }


if __name__ == "__main__":
    unittest.main()
