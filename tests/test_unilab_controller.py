import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.unilab_controller_append_worker_output import main as append_worker_output_main
from scripts.unilab_controller_schedule_next import main as schedule_next_main
from scripts.unilab_controller_step import main as controller_step_main
from scripts.unilab_worker_handoff_once import main as worker_handoff_main
from unilab.controller import (
    append_scheduled_worker_outputs,
    append_worker_output,
    append_worker_outputs,
    build_worker_handoff,
    schedule_pending_task,
    select_schedulable_task,
    validate_spawn_request_for_task,
    validate_worker_output_for_task,
)
from unilab.ledger import ProofLedger
from unilab.lkb import context_pack_evidence_ref
from unilab.schema import ActorType, Artifact, ArtifactType, TaskStatus
from unilab.status import summarize_ledger
from unilab.templates import WorkerType, build_artifact_template, build_task_template
from unilab.validation import UniLabValidationError
from unilab.workers import build_worker_spawn_request


class UniLabControllerTests(unittest.TestCase):
    def test_schedule_pending_task_marks_running_and_embeds_contract(self):
        ledger = ProofLedger()
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
            objective="Retrieve LKB evidence.",
            task_id="task-lkb",
        )
        ledger.append(task)

        with tempfile.TemporaryDirectory() as tmp:
            result = schedule_pending_task(
                ledger=ledger,
                ledger_path=Path(tmp) / "ledger.json",
                out_dir=Path(tmp) / "controller",
                spawn_id="spawn-lkb",
                task_status_id="task-status-running",
            )

        self.assertEqual(result["spawn_request"]["spawn_id"], "spawn-lkb")
        self.assertEqual(result["spawn_request"]["role_contract"]["role_id"], "lkb_retrieval_dereference_worker")
        self.assertEqual(result["task_status"]["payload"]["status"], "running")
        summary = summarize_ledger(ledger.to_dict())
        self.assertEqual(summary["task_statuses"], {"running": 1})

    def test_schedule_pending_task_uses_projection_task_queue(self):
        ledger = ProofLedger()
        ledger.append(
            build_task_template(
                route_id="route-1",
                worker_type=WorkerType.PROOF_WORKER,
                objective="Already running.",
                task_id="task-running",
            )
        )
        ledger.append(
            TaskStatus(
                task_id="task-running",
                status="running",
                output_refs=["spawn-running"],
                status_id="task-status-running-existing",
            ).artifact()
        )
        ledger.append(
            build_task_template(
                route_id="route-1",
                worker_type=WorkerType.REFEREE,
                objective="Adjudicate route.",
                task_id="task-referee",
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            result = schedule_pending_task(
                ledger=ledger,
                ledger_path=Path(tmp) / "ledger.json",
                out_dir=Path(tmp) / "controller",
                task_status_id="task-status-referee-running",
            )

        self.assertEqual(result["spawn_request"]["task_id"], "task-referee")
        self.assertEqual(result["spawn_request"]["worker_type"], "referee")

    def test_select_schedulable_task_rejects_non_pending_task_id(self):
        ledger = ProofLedger()
        ledger.append(
            build_task_template(
                route_id="route-1",
                worker_type=WorkerType.PROOF_WORKER,
                objective="Already complete.",
                task_id="task-completed",
            )
        )
        ledger.append(
            TaskStatus(
                task_id="task-completed",
                status="completed",
                output_refs=["proof-1"],
                status_id="task-status-completed",
            ).artifact()
        )

        with self.assertRaises(UniLabValidationError):
            select_schedulable_task(ledger.to_dict(), task_id="task-completed")

    def test_schedule_pending_task_skips_dependency_blocked_task(self):
        ledger = ProofLedger()
        ledger.append(
            build_task_template(
                route_id="route-1",
                worker_type=WorkerType.PROOF_WORKER,
                objective="Proof waits for retrieval.",
                task_graph_id="task-graph-1",
                depends_on=["task-lkb"],
                task_id="task-proof",
            )
        )
        ledger.append(
            build_task_template(
                route_id="route-1",
                worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
                objective="Retrieve first.",
                task_graph_id="task-graph-1",
                task_id="task-lkb",
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            result = schedule_pending_task(
                ledger=ledger,
                ledger_path=Path(tmp) / "ledger.json",
                out_dir=Path(tmp) / "controller",
                task_status_id="task-status-lkb-running",
            )

        self.assertEqual(result["spawn_request"]["task_id"], "task-lkb")

    def test_schedule_pending_task_resolves_dependency_outputs_and_persists_current_ledger(self):
        ledger = ProofLedger()
        proof_task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Produce proof.",
            task_id="task-proof",
        )
        referee_task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.REFEREE,
            objective="Review proof.",
            depends_on=["task-proof"],
            input_refs=["route-1", "task-proof"],
            task_id="task-referee",
        )
        proof = _contentful_proof_attempt()
        ledger.append(proof_task)
        ledger.append(referee_task)
        ledger.append(proof)
        ledger.append(
            TaskStatus(
                task_id="task-proof",
                status="completed",
                output_refs=[proof["artifact_id"]],
                status_id="task-status-proof-completed",
            ).artifact()
        )

        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            result = schedule_pending_task(
                ledger=ledger,
                ledger_path=ledger_path,
                out_dir=Path(tmp) / "controller",
                task_id="task-referee",
                task_status_id="task-status-referee-running",
            )
            persisted = ProofLedger.read_json(ledger_path)

        self.assertEqual(result["spawn_request"]["resolved_dependency_output_refs"], ["proof-1"])
        self.assertIn("proof-1", result["spawn_request"]["resolved_input_refs"])
        self.assertIn("proof-1", result["worker_instructions"])
        self.assertEqual(persisted.by_type("proof_attempt")[-1]["artifact_id"], "proof-1")
        self.assertEqual(
            summarize_ledger(persisted.to_dict())["task_statuses"],
            {"completed": 1, "running": 1},
        )

    def test_append_worker_output_accepts_contract_allowed_artifact(self):
        ledger = ProofLedger()
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
        )
        ledger.append(task)
        proof = _contentful_proof_attempt()
        proof["payload"]["proof_steps"] = [
            {
                "step_id": "step-1",
                "claim": "A bounded worker produced a non-empty proof step.",
                "justification": "Controller semantic validation requires contentful proof attempts.",
                "provenance_label": "original reasoning",
            }
        ]

        result = append_worker_output(
            ledger=ledger,
            task_id="task-proof",
            output_artifact=proof,
            task_status_id="task-status-proof-completed",
        )

        self.assertEqual(result["output_artifact"]["artifact_id"], "proof-1")
        summary = summarize_ledger(ledger.to_dict())
        self.assertEqual(summary["task_statuses"], {"completed": 1})

    def test_append_worker_outputs_accepts_multiple_contract_allowed_artifacts(self):
        ledger = ProofLedger()
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
            objective="Retrieve target evidence.",
            task_id="task-lkb",
        )
        ledger.append(task)
        evidence_1 = context_pack_evidence_ref(claim_id="claim-1", context_pack_id="pack-1").artifact().to_dict()
        evidence_1["artifact_id"] = "evidence-context-1"
        evidence_1["payload"]["evidence_id"] = "evidence-context-1"
        evidence_2 = context_pack_evidence_ref(claim_id="claim-1", context_pack_id="pack-2").artifact().to_dict()
        evidence_2["artifact_id"] = "evidence-context-2"
        evidence_2["payload"]["evidence_id"] = "evidence-context-2"

        result = append_worker_outputs(
            ledger=ledger,
            task_id="task-lkb",
            output_artifacts=[evidence_1, evidence_2],
            task_status_id="task-status-lkb-completed",
        )

        self.assertEqual(
            [artifact["artifact_id"] for artifact in result["output_artifacts"]],
            ["evidence-context-1", "evidence-context-2"],
        )
        self.assertEqual(
            result["task_status"]["payload"]["output_refs"],
            ["evidence-context-1", "evidence-context-2"],
        )
        summary = summarize_ledger(ledger.to_dict())
        self.assertEqual(summary["artifact_counts"]["evidence"], 2)
        self.assertEqual(summary["task_statuses"], {"completed": 1})

    def test_lkb_feedback_rejects_blocking_when_task_policy_is_asynchronous(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
            objective="Retrieve optional LKB context.",
            task_id="task-lkb",
        )
        task["payload"]["feedback_policy"] = {
            "blocking_allowed": False,
            "default_delivery": "asynchronous",
        }
        feedback = build_artifact_template(
            artifact_type="lkb_feedback_request",
            artifact_id="lkb-feedback-1",
        )
        feedback["payload"].update(
            {
                "reason": "No optional local context root was configured.",
                "severity": "blocking",
                "blocking": True,
                "blocks_task_ids": [],
                "blocks_route_ids": ["route-1"],
            }
        )

        with self.assertRaisesRegex(UniLabValidationError, "must be nonblocking"):
            validate_worker_output_for_task(
                task_artifact=task,
                output_artifact=feedback,
            )

    def test_append_scheduled_worker_outputs_validates_spawn_request_contract(self):
        ledger = ProofLedger()
        ledger.append(
            build_task_template(
                route_id="route-1",
                worker_type=WorkerType.PROOF_WORKER,
                objective="Prove target.",
                task_id="task-proof",
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            scheduled = schedule_pending_task(
                ledger=ledger,
                ledger_path=Path(tmp) / "ledger.json",
                out_dir=Path(tmp) / "controller",
                spawn_id="spawn-proof",
                task_status_id="task-status-proof-running",
            )
        proof = _contentful_proof_attempt()

        result = append_scheduled_worker_outputs(
            ledger=ledger,
            spawn_request=scheduled["spawn_request"],
            output_artifacts=[proof],
            task_status_id="task-status-proof-completed",
        )

        self.assertEqual(result["output_artifacts"][0]["artifact_id"], "proof-1")
        self.assertEqual(result["task_status"]["payload"]["output_refs"], ["proof-1"])

    def test_validate_spawn_request_rejects_tampered_skill_ref(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.REFEREE,
            objective="Adjudicate route.",
            task_id="task-referee",
        )
        request = schedule_pending_task(
            ledger=ProofLedger([task]),
            ledger_path=Path("/private/tmp/ledger.json"),
            out_dir=Path("/private/tmp/unilab-controller"),
            spawn_id="spawn-referee",
            task_status_id="task-status-referee-running",
        )["spawn_request"]
        request["skill_ref"] = ".agents/skills/unilab-proof-worker/SKILL.md"

        with self.assertRaises(UniLabValidationError):
            validate_spawn_request_for_task(task_artifact=task, spawn_request=request)

    def test_append_scheduled_worker_outputs_requires_running_task(self):
        ledger = ProofLedger()
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
        )
        ledger.append(task)
        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref="/private/tmp/ledger.json",
            expected_output_path="/private/tmp/proof.json",
            spawn_id="spawn-proof",
        )
        proof = build_artifact_template(
            artifact_type=ArtifactType.PROOF_ATTEMPT,
            route_id="route-1",
            target_claim_id="claim-1",
            artifact_id="proof-1",
        )

        with self.assertRaises(UniLabValidationError):
            append_scheduled_worker_outputs(
                ledger=ledger,
                spawn_request=request,
                output_artifacts=[proof],
                task_status_id="task-status-proof-completed",
            )

    def test_validate_worker_output_rejects_wrong_contract_output_type(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
        )
        verdict = build_artifact_template(
            artifact_type=ArtifactType.VERDICT,
            target_type="route",
            target_id="route-1",
            artifact_id="verdict-1",
        )

        with self.assertRaises(UniLabValidationError):
            validate_worker_output_for_task(task_artifact=task, output_artifact=verdict)

    def test_controller_schedule_cli_writes_spawn_and_running_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            out_dir = Path(tmp) / "controller"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.REFEREE,
                    objective="Adjudicate route.",
                    task_id="task-referee",
                )
            )
            ledger.write_json(ledger_path)
            argv = [
                "unilab_controller_schedule_next.py",
                "--ledger",
                str(ledger_path),
                "--out-dir",
                str(out_dir),
                "--task-id",
                "task-referee",
                "--spawn-id",
                "spawn-referee",
                "--task-status-id",
                "task-status-referee-running",
                "--json",
            ]
            with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
                rc = schedule_next_main()
            output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            result = json.loads(output)
            spawn_exists = Path(result["spawn_request_path"]).exists()
            instructions = Path(result["instructions_path"]).read_text(encoding="utf-8")
            loaded = ProofLedger.read_json(ledger_path)

        self.assertEqual(rc, 0)
        self.assertEqual(result["worker_type"], "referee")
        self.assertEqual(result["skill_ref"], ".agents/skills/unilab-referee/SKILL.md")
        self.assertTrue(spawn_exists)
        self.assertIn("Use skill: `.agents/skills/unilab-referee/SKILL.md`", instructions)
        self.assertIn("Execute this single assigned worker task only.", instructions)
        self.assertEqual(summarize_ledger(loaded.to_dict())["task_statuses"], {"running": 1})

    def test_controller_append_worker_output_cli_validates_and_appends(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            artifact_path = Path(tmp) / "objection.json"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.SKEPTIC_WORKER,
                    objective="Critique proof.",
                    task_id="task-skeptic",
                )
            )
            ledger.write_json(ledger_path)
            objection = Artifact(
                artifact_id="objection-1",
                artifact_type=ArtifactType.OBJECTION,
                created_by=ActorType.WORKER,
                payload={
                    "objection_id": "objection-1",
                    "target_type": "proof_attempt",
                    "target_id": "proof-1",
                    "author": "skeptic_worker",
                    "severity": "needs_review",
                    "summary": "Missing justification.",
                    "details": ["The proof attempt does not justify the cited step."],
                    "suggested_next_tasks": [],
                    "provenance_label": "conjectural",
                },
            ).to_dict()
            artifact_path.write_text(json.dumps(objection), encoding="utf-8")
            argv = [
                "unilab_controller_append_worker_output.py",
                "--ledger",
                str(ledger_path),
                "--task-id",
                "task-skeptic",
                "--artifact-json",
                str(artifact_path),
                "--task-status-id",
                "task-status-skeptic-completed",
                "--json",
            ]
            with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
                rc = append_worker_output_main()
            output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            result = json.loads(output)
            loaded = ProofLedger.read_json(ledger_path)

        self.assertEqual(rc, 0)
        self.assertEqual(result["output_artifact_type"], "objection")
        self.assertEqual(summarize_ledger(loaded.to_dict())["task_statuses"], {"completed": 1})

    def test_controller_append_worker_output_cli_accepts_batch_artifact_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            artifact_path = Path(tmp) / "evidence.json"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
                    objective="Retrieve evidence.",
                    task_id="task-lkb",
                )
            )
            ledger.write_json(ledger_path)
            evidence_1 = context_pack_evidence_ref(claim_id="claim-1", context_pack_id="pack-1").artifact().to_dict()
            evidence_1["artifact_id"] = "evidence-context-1"
            evidence_1["payload"]["evidence_id"] = "evidence-context-1"
            evidence_2 = context_pack_evidence_ref(claim_id="claim-1", context_pack_id="pack-2").artifact().to_dict()
            evidence_2["artifact_id"] = "evidence-context-2"
            evidence_2["payload"]["evidence_id"] = "evidence-context-2"
            artifact_path.write_text(json.dumps([evidence_1, evidence_2]), encoding="utf-8")

            argv = [
                "unilab_controller_append_worker_output.py",
                "--ledger",
                str(ledger_path),
                "--task-id",
                "task-lkb",
                "--artifact-json",
                str(artifact_path),
                "--task-status-id",
                "task-status-lkb-completed",
                "--json",
            ]
            with mock.patch("sys.argv", argv), mock.patch("sys.stdout") as stdout:
                rc = append_worker_output_main()
            output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            result = json.loads(output)
            loaded = ProofLedger.read_json(ledger_path)

        self.assertEqual(rc, 0)
        self.assertEqual(result["output_artifact_ids"], ["evidence-context-1", "evidence-context-2"])
        self.assertEqual(result["output_artifact_types"], ["evidence", "evidence"])
        summary = summarize_ledger(loaded.to_dict())
        self.assertEqual(summary["artifact_counts"]["evidence"], 2)
        self.assertEqual(summary["tasks"][0]["output_refs"], ["evidence-context-1", "evidence-context-2"])

    def test_controller_append_worker_output_cli_collects_from_spawn_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            out_dir = Path(tmp) / "controller"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.PROOF_WORKER,
                    objective="Prove target.",
                    task_id="task-proof",
                )
            )
            ledger.write_json(ledger_path)
            schedule_argv = [
                "unilab_controller_schedule_next.py",
                "--ledger",
                str(ledger_path),
                "--out-dir",
                str(out_dir),
                "--task-id",
                "task-proof",
                "--spawn-id",
                "spawn-proof",
                "--task-status-id",
                "task-status-proof-running",
                "--json",
            ]
            with mock.patch("sys.argv", schedule_argv), mock.patch("sys.stdout") as stdout:
                schedule_rc = schedule_next_main()
            schedule_output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            scheduled = json.loads(schedule_output)
            proof = _contentful_proof_attempt()
            Path(scheduled["expected_output_path"]).parent.mkdir(parents=True, exist_ok=True)
            Path(scheduled["expected_output_path"]).write_text(json.dumps(proof), encoding="utf-8")
            append_argv = [
                "unilab_controller_append_worker_output.py",
                "--ledger",
                str(ledger_path),
                "--spawn-request",
                scheduled["spawn_request_path"],
                "--task-status-id",
                "task-status-proof-completed",
                "--json",
            ]
            with mock.patch("sys.argv", append_argv), mock.patch("sys.stdout") as stdout:
                append_rc = append_worker_output_main()
            append_output = "".join(call.args[0] for call in stdout.write.call_args_list if call.args)
            result = json.loads(append_output)
            loaded = ProofLedger.read_json(ledger_path)

        self.assertEqual(schedule_rc, 0)
        self.assertEqual(append_rc, 0)
        self.assertEqual(result["artifact_json_path"], scheduled["expected_output_path"])
        self.assertEqual(result["spawn_request_path"], scheduled["spawn_request_path"])
        self.assertEqual(summarize_ledger(loaded.to_dict())["tasks"][0]["output_refs"], ["proof-1"])

    def test_build_worker_handoff_describes_one_bounded_running_task(self):
        ledger = ProofLedger()
        ledger.append(
            build_task_template(
                route_id="route-1",
                worker_type=WorkerType.REFEREE,
                objective="Adjudicate route.",
                task_id="task-referee",
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            scheduled = schedule_pending_task(
                ledger=ledger,
                ledger_path=Path(tmp) / "ledger.json",
                out_dir=Path(tmp) / "controller",
                spawn_id="spawn-referee",
                task_status_id="task-status-referee-running",
            )

        handoff = build_worker_handoff(
            ledger=ledger,
            spawn_request=scheduled["spawn_request"],
            spawn_request_path=scheduled["spawn_request_path"],
            instructions_path=scheduled["instructions_path"],
        )

        self.assertEqual(handoff["request_type"], "unilab_single_worker_handoff")
        self.assertEqual(handoff["task_id"], "task-referee")
        self.assertEqual(handoff["skill_ref"], ".agents/skills/unilab-referee/SKILL.md")
        self.assertTrue(handoff["bounded"])
        self.assertTrue(handoff["collects_with_controller"])

    def test_worker_handoff_cli_validates_package_without_collecting(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            out_dir = Path(tmp) / "controller"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.SKEPTIC_WORKER,
                    objective="Review proof attempt.",
                    task_id="task-skeptic",
                )
            )
            ledger.write_json(ledger_path)
            schedule_argv = [
                "unilab_controller_schedule_next.py",
                "--ledger",
                str(ledger_path),
                "--out-dir",
                str(out_dir),
                "--task-id",
                "task-skeptic",
                "--spawn-id",
                "spawn-skeptic",
                "--task-status-id",
                "task-status-skeptic-running",
                "--json",
            ]
            with mock.patch("sys.argv", schedule_argv), mock.patch("sys.stdout") as stdout:
                schedule_rc = schedule_next_main()
            scheduled = json.loads("".join(call.args[0] for call in stdout.write.call_args_list if call.args))
            handoff_argv = [
                "unilab_worker_handoff_once.py",
                "--ledger",
                str(ledger_path),
                "--spawn-request",
                scheduled["spawn_request_path"],
                "--json",
            ]
            with mock.patch("sys.argv", handoff_argv), mock.patch("sys.stdout") as stdout:
                handoff_rc = worker_handoff_main()
            handoff = json.loads("".join(call.args[0] for call in stdout.write.call_args_list if call.args))
            loaded = ProofLedger.read_json(ledger_path)

        self.assertEqual(schedule_rc, 0)
        self.assertEqual(handoff_rc, 0)
        self.assertEqual(handoff["request_type"], "unilab_single_worker_handoff")
        self.assertEqual(handoff["worker_type"], "skeptic_worker")
        self.assertEqual(handoff["skill_ref"], ".agents/skills/unilab-skeptic-worker/SKILL.md")
        self.assertFalse(handoff["collected"])
        self.assertFalse(handoff["expected_output_exists"])
        self.assertEqual(summarize_ledger(loaded.to_dict())["task_statuses"], {"running": 1})

    def test_worker_handoff_cli_collects_completed_expected_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            out_dir = Path(tmp) / "controller"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.PROOF_WORKER,
                    objective="Prove target.",
                    task_id="task-proof",
                )
            )
            ledger.write_json(ledger_path)
            schedule_argv = [
                "unilab_controller_schedule_next.py",
                "--ledger",
                str(ledger_path),
                "--out-dir",
                str(out_dir),
                "--task-id",
                "task-proof",
                "--spawn-id",
                "spawn-proof",
                "--task-status-id",
                "task-status-proof-running",
                "--json",
            ]
            with mock.patch("sys.argv", schedule_argv), mock.patch("sys.stdout") as stdout:
                schedule_rc = schedule_next_main()
            scheduled = json.loads("".join(call.args[0] for call in stdout.write.call_args_list if call.args))
            proof = _contentful_proof_attempt()
            Path(scheduled["expected_output_path"]).parent.mkdir(parents=True, exist_ok=True)
            Path(scheduled["expected_output_path"]).write_text(json.dumps(proof), encoding="utf-8")
            handoff_argv = [
                "unilab_worker_handoff_once.py",
                "--ledger",
                str(ledger_path),
                "--spawn-request",
                scheduled["spawn_request_path"],
                "--task-status-id",
                "task-status-proof-completed",
                "--collect",
                "--json",
            ]
            with mock.patch("sys.argv", handoff_argv), mock.patch("sys.stdout") as stdout:
                handoff_rc = worker_handoff_main()
            handoff = json.loads("".join(call.args[0] for call in stdout.write.call_args_list if call.args))
            loaded = ProofLedger.read_json(ledger_path)

        self.assertEqual(schedule_rc, 0)
        self.assertEqual(handoff_rc, 0)
        self.assertTrue(handoff["collected"])
        self.assertEqual(handoff["output_artifact_ids"], ["proof-1"])
        self.assertEqual(summarize_ledger(loaded.to_dict())["tasks"][0]["status"], "completed")

    def test_controller_step_schedules_then_collects_ready_worker_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            out_dir = Path(tmp) / "controller"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.PROOF_WORKER,
                    objective="Prove target.",
                    task_id="task-proof",
                )
            )
            ledger.write_json(ledger_path)
            schedule_argv = [
                "unilab_controller_step.py",
                "--ledger",
                str(ledger_path),
                "--out-dir",
                str(out_dir),
                "--task-id",
                "task-proof",
                "--spawn-id",
                "spawn-proof",
                "--task-status-id",
                "task-status-proof-running",
                "--json",
            ]
            with mock.patch("sys.argv", schedule_argv), mock.patch("sys.stdout") as stdout:
                schedule_rc = controller_step_main()
            scheduled = json.loads("".join(call.args[0] for call in stdout.write.call_args_list if call.args))
            proof = _contentful_proof_attempt()
            Path(scheduled["expected_output_path"]).parent.mkdir(parents=True, exist_ok=True)
            Path(scheduled["expected_output_path"]).write_text(json.dumps(proof), encoding="utf-8")
            collect_argv = [
                "unilab_controller_step.py",
                "--ledger",
                str(ledger_path),
                "--out-dir",
                str(out_dir),
                "--task-status-id",
                "task-status-proof-completed",
                "--json",
            ]
            with mock.patch("sys.argv", collect_argv), mock.patch("sys.stdout") as stdout:
                collect_rc = controller_step_main()
            collected = json.loads("".join(call.args[0] for call in stdout.write.call_args_list if call.args))
            handoff_exists = Path(scheduled["handoff_path"]).exists()
            loaded = ProofLedger.read_json(ledger_path)

        self.assertEqual(schedule_rc, 0)
        self.assertEqual(scheduled["action"], "scheduled")
        self.assertTrue(handoff_exists)
        self.assertEqual(collect_rc, 0)
        self.assertEqual(collected["action"], "collected")
        self.assertEqual(collected["output_artifact_ids"], ["proof-1"])
        self.assertEqual(summarize_ledger(loaded.to_dict())["tasks"][0]["status"], "completed")

    def test_literature_candidate_review_rejects_source_payload_keys(self):
        ledger = ProofLedger()
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.LITERATURE_SEARCH_WORKER,
            objective="Review sanitized candidate metadata.",
            task_id="task-literature-review",
        )
        task["payload"]["literature_review_scope"] = {
            "metadata_only": True,
            "source_payload_included": False,
            "candidate_review_refs": [{"candidate_id": "candidate-1", "title": "Alpha Beta"}],
        }
        ledger.append(task)
        objection = build_artifact_template(
            artifact_type=ArtifactType.OBJECTION,
            route_id="route-1",
            target_type="literature_search",
            target_id="literature-search-1",
            author="literature_search_worker",
            artifact_id="objection-literature-review",
        )
        objection["payload"].update(
            {
                "summary": "Invalid review includes forbidden source payload key.",
                "details": ["Regression test."],
                "literature_candidate_review": {
                    "metadata_only": True,
                    "source_payload_included": False,
                    "candidate_outcomes": [
                        {
                            "candidate_id": "candidate-1",
                            "review_label": "variant",
                            "abstract": "forbidden source payload",
                        }
                    ],
                },
            }
        )

        with self.assertRaisesRegex(UniLabValidationError, "not metadata-only"):
            append_worker_output(ledger=ledger, task_id="task-literature-review", output_artifact=objection)


def _contentful_proof_attempt() -> dict:
    proof = build_artifact_template(
        artifact_type=ArtifactType.PROOF_ATTEMPT,
        route_id="route-1",
        target_claim_id="claim-1",
        artifact_id="proof-1",
    )
    proof["payload"]["proof_steps"] = [
        {
            "step_id": "step-1",
            "claim": "A bounded worker produced a non-empty proof step.",
            "justification": "Controller semantic validation requires contentful proof attempts.",
            "evidence_refs": [],
            "provenance_label": "original reasoning",
        }
    ]
    return proof


if __name__ == "__main__":
    unittest.main()
