import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.unilab_make_artifact_template import main as artifact_template_main
from scripts.unilab_make_task_template import main as task_template_main
from unilab.ledger import ProofLedger
from unilab.schema import ArtifactType
from unilab.templates import WorkerType, build_artifact_template, build_task_template


class UniLabTemplateTests(unittest.TestCase):
    def test_build_task_template_sets_worker_outputs(self):
        artifact = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove the target claim.",
            task_id="task-proof",
        )

        self.assertEqual(artifact["artifact_type"], "task")
        self.assertEqual(artifact["created_by"], "controller")
        self.assertEqual(artifact["payload"]["assigned_worker_type"], "proof_worker")
        self.assertEqual(artifact["payload"]["expected_outputs"], ["proof_attempt", "evidence"])
        ProofLedger().append(artifact)

    def test_build_task_template_sets_graph_dependencies(self):
        artifact = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.PROOF_WORKER,
            objective="Prove after retrieval.",
            task_graph_id="task-graph-1",
            depends_on=["task-lkb"],
            task_id="task-proof",
        )

        self.assertEqual(artifact["payload"]["task_graph_id"], "task-graph-1")
        self.assertEqual(artifact["payload"]["depends_on"], ["task-lkb"])
        ProofLedger().append(artifact)

    def test_definition_auditor_task_expects_objection_only(self):
        artifact = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.DEFINITION_ASSUMPTION_AUDITOR,
            objective="Check definitions and assumptions.",
            task_id="task-audit",
        )

        self.assertEqual(
            artifact["payload"]["expected_outputs"],
            ["objection"],
        )

    def test_literature_search_task_expects_metadata_research_artifacts(self):
        artifact = build_task_template(
            route_id="route-1",
            worker_type=WorkerType.LITERATURE_SEARCH_WORKER,
            objective="Search for theorem variants.",
            task_id="task-literature-search",
        )

        self.assertEqual(artifact["payload"]["assigned_worker_type"], "literature_search_worker")
        self.assertEqual(artifact["payload"]["expected_outputs"], ["literature_search", "evidence", "objection"])
        ProofLedger().append(artifact)

    def test_artifact_templates_respect_role_boundaries(self):
        proof = build_artifact_template(
            artifact_type=ArtifactType.PROOF_ATTEMPT,
            route_id="route-1",
            target_claim_id="claim-1",
            artifact_id="proof-1",
        )
        objection = build_artifact_template(
            artifact_type=ArtifactType.OBJECTION,
            target_type="proof_attempt",
            target_id="proof-1",
            artifact_id="objection-1",
        )
        verdict = build_artifact_template(
            artifact_type=ArtifactType.VERDICT,
            target_type="proof_attempt",
            target_id="proof-1",
            author="referee-1",
            artifact_id="verdict-1",
        )

        ledger = ProofLedger()
        ledger.append(proof)
        ledger.append(objection)
        ledger.append(verdict)

        self.assertEqual(proof["created_by"], "worker")
        self.assertEqual(proof["payload"]["proof_attempt_id"], "proof-1")
        self.assertEqual(objection["created_by"], "worker")
        self.assertEqual(verdict["created_by"], "referee")

    def test_assumption_modification_template_is_strategy_owned(self):
        artifact = build_artifact_template(
            artifact_type=ArtifactType.ASSUMPTION_MODIFICATION,
            target_claim_id="claim-1",
            artifact_id="assumption-1",
        )

        self.assertEqual(artifact["created_by"], "strategy")
        self.assertEqual(artifact["payload"]["target_claim_id"], "claim-1")
        ProofLedger().append(artifact)

    def test_task_graph_template_is_strategy_owned(self):
        artifact = build_artifact_template(
            artifact_type=ArtifactType.TASK_GRAPH,
            proposition_id="prop-1",
            route_id="route-1",
            artifact_id="task-graph-1",
        )

        self.assertEqual(artifact["artifact_type"], "task_graph")
        self.assertEqual(artifact["created_by"], "strategy")
        self.assertEqual(artifact["payload"]["task_graph_id"], "task-graph-1")
        ProofLedger().append(artifact)

    def test_lkb_feedback_template_is_metadata_only(self):
        artifact = build_artifact_template(
            artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
            artifact_id="lkb-feedback-1",
        )

        self.assertTrue(artifact["payload"]["metadata_only"])
        self.assertNotIn("source_excerpt", artifact["payload"])
        ProofLedger().append(artifact)

    def test_literature_search_template_is_metadata_only(self):
        artifact = build_artifact_template(
            artifact_type=ArtifactType.LITERATURE_SEARCH,
            route_id="route-1",
            target_claim_id="claim-1",
            artifact_id="literature-search-1",
        )

        self.assertEqual(artifact["created_by"], "worker")
        self.assertTrue(artifact["payload"]["metadata_only"])
        self.assertFalse(artifact["payload"]["source_payload_included"])
        self.assertEqual(artifact["payload"]["source_support_label"], "unverified")
        ProofLedger().append(artifact)

    def test_task_template_cli_writes_valid_task_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "task.json"
            argv = [
                "unilab_make_task_template.py",
                "--route-id",
                "route-1",
                "--worker-type",
                "skeptic_worker",
                "--objective",
                "Look for hidden assumptions.",
                "--task-id",
                "task-skeptic",
                "--task-graph-id",
                "task-graph-1",
                "--depends-on",
                "task-audit",
                "--out",
                str(output),
            ]
            with mock.patch("sys.argv", argv):
                task_template_main()
            artifact = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(artifact["payload"]["expected_outputs"], ["objection"])
        self.assertEqual(artifact["payload"]["task_graph_id"], "task-graph-1")
        self.assertEqual(artifact["payload"]["depends_on"], ["task-audit"])
        ProofLedger().append(artifact)

    def test_artifact_template_cli_writes_valid_verdict_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "verdict.json"
            argv = [
                "unilab_make_artifact_template.py",
                "--artifact-type",
                "verdict",
                "--target-type",
                "route",
                "--target-id",
                "route-1",
                "--author",
                "referee-1",
                "--artifact-id",
                "verdict-1",
                "--out",
                str(output),
            ]
            with mock.patch("sys.argv", argv):
                artifact_template_main()
            artifact = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(artifact["created_by"], "referee")
        self.assertEqual(artifact["payload"]["target_id"], "route-1")
        ProofLedger().append(artifact)


if __name__ == "__main__":
    unittest.main()
