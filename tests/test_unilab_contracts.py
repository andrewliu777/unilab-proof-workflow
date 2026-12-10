import unittest

from pathlib import Path

from unilab.contracts import (
    STRATEGY_AGENT,
    WORKER_SKILL_REFS,
    all_role_contracts,
    build_spawn_contract_payload,
    get_role_contract,
)
from unilab.templates import WorkerType


class UniLabContractTests(unittest.TestCase):
    def test_all_worker_contracts_cover_expected_boundaries(self):
        role_ids = {contract.role_id for contract in all_role_contracts()}

        self.assertIn(STRATEGY_AGENT, role_ids)
        self.assertEqual({str(worker) for worker in WorkerType}.issubset(role_ids), True)

    def test_lkb_worker_contract_defines_interface_boundary(self):
        contract = get_role_contract(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER)
        payload = contract.to_dict()

        self.assertEqual(payload["actor"], "worker")
        self.assertIn("evidence", payload["allowed_output_artifact_types"])
        self.assertIn("lkb_feedback_request", payload["allowed_output_artifact_types"])
        self.assertFalse(payload["spawn_payload"]["external_api_calls"])
        self.assertFalse(payload["spawn_payload"]["source_payload_allowed"])
        self.assertTrue(any("context_pack" in rule for rule in payload["provenance_rules"]))

    def test_referee_contract_defines_verdict_and_label_rules(self):
        contract = get_role_contract(WorkerType.REFEREE)
        payload = contract.to_dict()

        self.assertEqual(payload["actor"], "referee")
        self.assertEqual(payload["allowed_output_artifact_types"], ["verdict"])
        self.assertIn("proved", payload["spawn_payload"]["verdict_statuses"])
        self.assertTrue(any("final_label" in rule for rule in payload["provenance_rules"]))

    def test_literature_search_contract_is_metadata_research_only(self):
        contract = get_role_contract(WorkerType.LITERATURE_SEARCH_WORKER)
        payload = contract.to_dict()

        self.assertEqual(payload["actor"], "worker")
        self.assertEqual(payload["allowed_output_artifact_types"], ["literature_search", "evidence", "objection"])
        self.assertEqual(
            payload["spawn_payload"]["backend_policy"],
            "intelligence_first_reading_leads; metadata_search_only_when_explicitly_enabled",
        )
        self.assertFalse(payload["spawn_payload"]["download_pdfs"])
        self.assertIn("allowed_for_later_intelligent_workers", payload["spawn_payload"]["read_full_text"])
        self.assertFalse(payload["spawn_payload"]["source_payload_allowed"])
        self.assertFalse(payload["spawn_payload"]["may_issue_verdict"])
        self.assertIn("objection", payload["failure_outputs"])
        self.assertTrue(any("reading_leads" in rule for rule in payload["provenance_rules"]))
        self.assertTrue(any("never mark literature_search LKB-supported" in rule for rule in payload["provenance_rules"]))

    def test_strategy_and_proof_contracts_are_available(self):
        strategy = get_role_contract(STRATEGY_AGENT).to_dict()
        proof = get_role_contract(WorkerType.PROOF_WORKER).to_dict()

        self.assertEqual(strategy["actor"], "strategy")
        self.assertIn("route", strategy["allowed_output_artifact_types"])
        self.assertIn("task_graph", strategy["allowed_output_artifact_types"])
        self.assertIn("proof_attempt", proof["allowed_output_artifact_types"])
        self.assertIn("lkb_feedback_request", proof["blocking_outputs"])

    def test_spawn_contract_payload_is_structured_for_subagent(self):
        payload = build_spawn_contract_payload(WorkerType.LKB_RETRIEVAL_DEREFERENCE_WORKER)

        self.assertEqual(payload["role_id"], "lkb_retrieval_dereference_worker")
        self.assertIn("ledger_read_scope", payload)
        self.assertIn("failure_outputs", payload)
        self.assertIn("blocking_outputs", payload)
        self.assertEqual(payload["skill_ref"], ".agents/skills/unilab-lkb-worker/SKILL.md")
        self.assertIn("spawn_payload", payload)

    def test_all_worker_contracts_have_repo_local_unilab_skill_refs(self):
        repo_root = Path(__file__).resolve().parents[1]

        self.assertEqual(set(WORKER_SKILL_REFS), set(WorkerType))
        for worker in WorkerType:
            contract = get_role_contract(worker).to_dict()
            skill_ref = contract["skill_ref"]
            self.assertEqual(skill_ref, WORKER_SKILL_REFS[worker])
            self.assertTrue(skill_ref.startswith(".agents/skills/unilab-"))
            self.assertTrue(skill_ref.endswith("/SKILL.md"))
            self.assertTrue((repo_root / skill_ref).exists(), skill_ref)
            self.assertTrue((repo_root / Path(skill_ref).parent / "agents/openai.yaml").exists(), skill_ref)

    def test_unilab_worker_skills_are_complete_and_guarded(self):
        repo_root = Path(__file__).resolve().parents[1]

        for worker, skill_ref in WORKER_SKILL_REFS.items():
            content = (repo_root / skill_ref).read_text(encoding="utf-8")
            self.assertIn(f"name: {Path(skill_ref).parent.name}", content)
            self.assertNotIn("TODO", content)
            self.assertIn("First Output Rule", content)
            self.assertIn("expected_output_path", content)
            self.assertIn("Do not mutate the ledger directly", content)
            if worker == WorkerType.LITERATURE_SEARCH_WORKER:
                self.assertIn("Do not ingest, promote, parse PDFs, OCR, or use external APIs unless", content)
            else:
                self.assertIn("Do not ingest, promote, parse PDFs, OCR, or use external APIs", content)
            if worker == WorkerType.REFEREE:
                self.assertIn("Do not schedule workers", content)
            else:
                self.assertIn("Do not schedule other workers", content)

    def test_campaign_host_skill_uses_supervisor_plan(self):
        repo_root = Path(__file__).resolve().parents[1]
        content = (repo_root / ".agents/skills/unilab-run-campaign/SKILL.md").read_text(encoding="utf-8")

        self.assertIn("host_supervisor_plan", content)
        self.assertIn("first_output_timeout_seconds", content)
        self.assertIn("interrupt_message", content)
        self.assertIn("replacement_message", content)
        self.assertIn("collect_command", content)
        self.assertIn("schema_repair_on_spawned_collect", content)
        self.assertIn("draft_first", content)
        self.assertIn("best-effort smoke/runtime path", content)
        self.assertNotIn("Prefer `--autonomous-host`", content)

    def test_proof_and_referee_skills_prefer_real_content_over_fallback(self):
        repo_root = Path(__file__).resolve().parents[1]
        proof = (repo_root / ".agents/skills/unilab-proof-worker/SKILL.md").read_text(encoding="utf-8")
        referee = (repo_root / ".agents/skills/unilab-referee/SKILL.md").read_text(encoding="utf-8")

        self.assertIn("Minimum Real Proof Attempt", proof)
        self.assertIn("real `proof_attempt` first", proof)
        self.assertIn("proof_steps", proof)
        self.assertIn("required_lemmas", proof)
        self.assertIn("Fallback is allowed only", proof)

        self.assertIn("Minimum Real Referee Critique", referee)
        self.assertIn("real verdict", referee)
        self.assertIn("blocking_issues", referee)
        self.assertIn("needs_more_evidence", referee)
        self.assertIn("Use a provided direct fallback only", referee)


if __name__ == "__main__":
    unittest.main()
