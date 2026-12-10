import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.unilab_make_spawn_request import main as spawn_request_main
from unilab.ledger import ProofLedger
from unilab.schema import ArtifactType, TaskStatus
from unilab.templates import WorkerType, build_task_template
from unilab.validation import UniLabValidationError
from unilab.workers import (
    build_spawn_agent_prompt,
    build_worker_spawn_request,
    build_worker_task_instructions,
    find_task_artifact,
    pending_task_artifacts,
)


class UniLabWorkerTests(unittest.TestCase):
    def test_pending_task_artifacts_selects_only_pending_tasks(self):
        ledger = ProofLedger()
        pending = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-pending",
        )
        completed = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.SKEPTIC_WORKER,
            objective="Critique target.",
            task_id="task-completed",
        )
        completed["payload"]["status"] = "completed"
        ledger.append(pending)
        ledger.append(completed)

        tasks = pending_task_artifacts(ledger.to_dict())

        self.assertEqual([task["artifact_id"] for task in tasks], ["task-pending"])

    def test_build_worker_spawn_request_uses_unilab_worker_type(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
        )
        task["payload"]["research_memory_digest"] = {
            "projection_type": "compact_research_memory",
            "recurring_blockers": [{"text": "generic gap", "count": 2}],
        }
        task["payload"]["quality_expectations"] = {"address_prior_blockers": True}

        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref="runs/unilab/ledger.json",
            expected_output_path="runs/unilab/worker-output/proof.json",
            spawn_id="spawn-proof",
        )

        self.assertEqual(request["request_type"], "codex_subagent_spawn_request")
        self.assertEqual(request["architecture"], "UniLab")
        self.assertEqual(request["worker_type"], "proof_worker")
        self.assertEqual(request["skill_ref"], ".agents/skills/unilab-proof-worker/SKILL.md")
        self.assertEqual(request["expected_output_artifact_types"], ["proof_attempt", "evidence"])
        self.assertEqual(request["preferred_output_delivery"], "agent_response_json")
        self.assertIn("shared_file_json", request["supported_output_delivery"])
        self.assertEqual(request["role_contract"]["role_id"], "proof_worker")
        self.assertEqual(request["role_contract"]["skill_ref"], ".agents/skills/unilab-proof-worker/SKILL.md")
        self.assertIn("ledger_read_scope", request["role_contract"])
        self.assertIn("failure_outputs", request["role_contract"])
        self.assertTrue(request["fallback_output_artifacts"])
        self.assertTrue(request["fallback_output_templates"])
        self.assertIn("proof_attempt", {item["artifact_type"] for item in request["fallback_output_artifacts"]})
        self.assertFalse(any(item["artifact_id"].startswith("template-") for item in request["fallback_output_artifacts"]))
        self.assertTrue(any("First Output Rule" in item for item in request["instructions"]))
        self.assertIn("Do not perform repo-wide exploration", " ".join(request["instructions"]))
        self.assertIn("mutate_lkb", request["forbidden_actions"])
        self.assertEqual(request["research_memory_digest"]["projection_type"], "compact_research_memory")
        self.assertTrue(request["quality_expectations"]["address_prior_blockers"])
        self.assertNotIn("ap3-prover", json.dumps(request))

    def test_build_worker_task_instructions_are_single_task_and_skill_backed(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
        )
        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref="runs/unilab/ledger.json",
            expected_output_path="runs/unilab/worker-output/proof.json",
            spawn_id="spawn-proof",
        )

        instructions = build_worker_task_instructions(request)

        self.assertIn("Use skill: `.agents/skills/unilab-proof-worker/SKILL.md`", instructions)
        self.assertIn("Execute this single assigned worker task only.", instructions)
        self.assertIn("Do not schedule other workers or continue the proof loop.", instructions)
        self.assertIn("The Controller validates and appends returned artifacts.", instructions)
        self.assertIn("Draft-First Output Rule", instructions)
        self.assertIn("partial or blocked proof_attempt", instructions)
        self.assertNotIn("When blocked or unsure, write one fallback_output_artifacts item directly", instructions)
        self.assertIn("Host Fallback Boundary", instructions)
        self.assertIn("fallback_output_artifacts", instructions)
        self.assertIn("Do not copy `fallback_output_artifacts`", instructions)
        self.assertIn("Never copy private paths", instructions)
        self.assertIn("read the adjacent `spawn_request.json`", instructions)
        self.assertIn("Do not perform repo-wide exploration", instructions)
        self.assertIn("Research memory digest", instructions)

    def test_build_spawn_agent_prompt_keeps_lkb_fallback_host_only(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
            objective="Retrieve LKB evidence.",
            task_id="task-lkb",
            input_refs=["prop-1", "route-1"],
        )
        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref="runs/unilab/ledger.json",
            expected_output_path="runs/unilab/worker-output/lkb.json",
            spawn_id="spawn-lkb",
        )
        request["private_worker_context"] = {
            "context_pack_path": "/Users/example/Academia/logic-knowledge-base/context-pack.jsonl",
            "metadata_only": True,
            "local_private": True,
        }

        prompt = build_spawn_agent_prompt(request)

        self.assertIn("Expected output path: runs/unilab/worker-output/lkb.json", prompt)
        self.assertIn("Ledger ref: runs/unilab/ledger.json", prompt)
        self.assertIn("Task artifact ref:", prompt)
        self.assertIn("Preferred delivery: return the artifact JSON as the entire final response.", prompt)
        self.assertIn("Draft-First Output Rule", prompt)
        self.assertIn("LKB Worker content requirement", prompt)
        self.assertIn("Private worker context:", prompt)
        self.assertIn("Never copy private paths", prompt)
        self.assertIn("context-pack.jsonl", prompt)
        self.assertIn("spawn_request.private_worker_context.context_pack_path", prompt)
        self.assertIn("Host-only fallback policy", prompt)
        self.assertNotIn("fallback-task-lkb-lkb_feedback_request", prompt)
        self.assertIn("Do not perform repo-wide exploration", prompt)

    def test_proof_spawn_prompt_requires_real_structured_attempt(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
            input_refs=["prop-1", "route-1"],
        )
        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref="runs/unilab/ledger.json",
            expected_output_path="runs/unilab/worker-output/proof.json",
            spawn_id="spawn-proof",
        )

        prompt = build_spawn_agent_prompt(request)
        fallback = request["fallback_output_artifacts"]
        proof_fallback = next(item for item in fallback if item["artifact_type"] == "proof_attempt")

        self.assertIn("Proof Worker content requirement", prompt)
        self.assertIn("Draft-First Output Rule", prompt)
        self.assertIn("refine the same artifact before returning it", prompt)
        self.assertIn("Prefer a real `proof_attempt` over fallback", prompt)
        self.assertIn("required_lemmas", prompt)
        self.assertIn("If status is `complete`, failure_diagnostics must be empty", prompt)
        self.assertNotIn("If you cannot complete a successful artifact in your first bounded pass", prompt)
        self.assertNotIn("If a successful output is not immediately available", prompt)
        self.assertIn("Mathematical uncertainty is not a fallback condition", prompt)
        self.assertIn("Host-only fallback policy", prompt)
        self.assertNotIn("fallback-task-proof-proof_attempt", prompt)
        self.assertNotIn("Fill this", json.dumps(fallback))
        self.assertGreaterEqual(len(proof_fallback["payload"]["proof_steps"]), 1)
        self.assertIn("route_specific_proof_obligations_unresolved", proof_fallback["payload"]["required_lemmas"])

    def test_referee_spawn_prompt_requires_real_structured_critique(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.REFEREE,
            objective="Review target.",
            task_id="task-referee",
            input_refs=["prop-1", "route-1"],
        )
        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref="runs/unilab/ledger.json",
            expected_output_path="runs/unilab/worker-output/referee.json",
            spawn_id="spawn-referee",
        )

        prompt = build_spawn_agent_prompt(request)
        fallback = request["fallback_output_artifacts"]
        verdict_fallback = next(item for item in fallback if item["artifact_type"] == "verdict")

        self.assertIn("Referee content requirement", prompt)
        self.assertIn("Draft-First Output Rule", prompt)
        self.assertIn("refine the same artifact before returning it", prompt)
        self.assertIn("Prefer a real `verdict` over fallback", prompt)
        self.assertIn("blocking_issues", prompt)
        self.assertNotIn("If you cannot complete a successful artifact in your first bounded pass", prompt)
        self.assertNotIn("If a successful output is not immediately available", prompt)
        self.assertIn("Mathematical uncertainty is not a fallback condition", prompt)
        self.assertIn("Host-only fallback policy", prompt)
        self.assertNotIn("fallback-task-referee-verdict", prompt)
        self.assertNotIn("Fill this", json.dumps(fallback))
        self.assertIn("referee_review", verdict_fallback["payload"]["required_next_tasks"])
        self.assertIn("proof_worker_revision", verdict_fallback["payload"]["required_next_tasks"])

    def test_lkb_spawn_request_includes_metadata_safe_feedback_template(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER,
            objective="Retrieve LKB evidence.",
            task_id="task-lkb",
            input_refs=["prop-1", "route-1"],
        )
        request = build_worker_spawn_request(
            task_artifact=task,
            ledger_ref="runs/unilab/ledger.json",
            expected_output_path="runs/unilab/worker-output/lkb.json",
            spawn_id="spawn-lkb",
        )

        artifacts = request["fallback_output_artifacts"]
        feedback = next(item for item in artifacts if item["artifact_type"] == "lkb_feedback_request")
        serialized = json.dumps(feedback).lower()

        self.assertEqual(feedback["artifact_id"], "fallback-task-lkb-lkb_feedback_request")
        self.assertTrue(feedback["payload"]["metadata_only"])
        self.assertFalse(feedback["payload"]["blocking"])
        self.assertNotIn("worker_execution_mode", feedback["payload"])
        self.assertNotIn("source_excerpt", serialized)
        self.assertNotIn("proof_text", serialized)

    def test_build_worker_spawn_request_rejects_completed_task(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.SKEPTIC_WORKER,
            objective="Critique target.",
            task_id="task-skeptic",
        )
        task["payload"]["status"] = "completed"

        with self.assertRaises(UniLabValidationError):
            build_worker_spawn_request(
                task_artifact=task,
                ledger_ref="runs/unilab/ledger.json",
                expected_output_path="runs/unilab/worker-output/objection.json",
            )

    def test_build_worker_spawn_request_rejects_mismatched_expected_outputs(self):
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
        )
        task["payload"]["expected_outputs"] = ["verdict"]

        with self.assertRaises(UniLabValidationError):
            build_worker_spawn_request(
                task_artifact=task,
                ledger_ref="runs/unilab/ledger.json",
                expected_output_path="runs/unilab/worker-output/proof.json",
            )

    def test_find_task_artifact_defaults_to_first_pending_task(self):
        ledger = ProofLedger()
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.REFEREE,
            objective="Adjudicate route.",
            task_id="task-referee",
        )
        ledger.append(task)

        found = find_task_artifact(ledger.to_dict())

        self.assertEqual(found["payload"]["assigned_worker_type"], "referee")

    def test_pending_task_artifacts_uses_task_status_projection(self):
        ledger = ProofLedger()
        task = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove target.",
            task_id="task-proof",
        )
        ledger.append(task)
        ledger.append(
            TaskStatus(
                task_id="task-proof",
                status="completed",
                output_refs=["proof-1"],
                status_id="task-status-proof",
            ).artifact()
        )

        self.assertEqual(pending_task_artifacts(ledger.to_dict()), [])

    def test_spawn_request_cli_writes_request_for_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            output_path = Path(tmp) / "spawn_request.json"
            ledger = ProofLedger()
            ledger.append(
                build_task_template(
                    route_id="route-1",
                    worker_type=WorkerType.COUNTEREXAMPLE_WORKER,
                    objective="Search for a counterexample.",
                    task_id="task-counterexample",
                )
            )
            ledger.write_json(ledger_path)

            argv = [
                "unilab_make_spawn_request.py",
                "--ledger",
                str(ledger_path),
                "--task-id",
                "task-counterexample",
                "--expected-output-path",
                str(Path(tmp) / "counterexample.json"),
                "--spawn-id",
                "spawn-counterexample",
                "--out",
                str(output_path),
            ]
            with mock.patch("sys.argv", argv):
                spawn_request_main()
            request = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(request["spawn_id"], "spawn-counterexample")
        self.assertEqual(request["worker_type"], "counterexample_worker")
        self.assertEqual(request["skill_ref"], ".agents/skills/unilab-counterexample-worker/SKILL.md")
        self.assertEqual(request["task_artifact"]["artifact_type"], str(ArtifactType.TASK))


if __name__ == "__main__":
    unittest.main()
