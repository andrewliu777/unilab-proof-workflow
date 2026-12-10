import unittest

from unilab.ledger import ProofLedger
from unilab.projections import ProjectionBuilder
from unilab.strategy import (
    build_referee_directed_route,
    canonical_referee_actions,
    plan_campaign_assumption_review_task_graph,
    plan_campaign_more_evidence_task_graph,
    plan_campaign_required_lemma_task_graph,
    plan_campaign_referee_response_task_graph,
    plan_campaign_revision_task_graph,
    plan_direct_proof_task_graph,
    plan_literature_candidate_review_response_task_graph,
    plan_literature_signal_task_graph,
    plan_lkb_then_proof_task_graph,
)


class UniLabStrategyTests(unittest.TestCase):
    def test_canonical_referee_actions_normalizes_legacy_role_names(self):
        actions = canonical_referee_actions(
            {
                "status": "inconclusive",
                "required_next_tasks": [
                    "definition_assumption_auditor",
                    "counterexample_worker",
                    "proof_worker_revision",
                    "final_referee_review",
                ],
            }
        )

        self.assertEqual(
            actions,
            ["definition_assumption_audit", "counterexample_search", "proof_revision"],
        )

    def test_referee_response_plan_compiles_requested_workers_and_dependencies(self):
        plan = plan_campaign_referee_response_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-followup",
            prior_verdict_id="verdict-1",
            verdict_payload={
                "status": "needs_assumption_change",
                "required_next_tasks": [
                    "definition_assumption_audit",
                    "counterexample_search",
                    "proof_revision",
                    "skeptic_review",
                ],
            },
            sequence=1,
            latest_artifact_refs=["proof-1", "objection-1"],
        )

        self.assertEqual(
            _task_ids(plan),
            [
                "task-campaign-followup-1-definition-audit",
                "task-campaign-followup-1-counterexample",
                "task-campaign-followup-1-proof",
                "task-campaign-followup-1-skeptic",
                "task-campaign-followup-1-referee",
            ],
        )
        proof = plan.tasks[2]["payload"]
        skeptic = plan.tasks[3]["payload"]
        referee = plan.tasks[4]["payload"]
        self.assertEqual(
            proof["depends_on"],
            [
                "task-campaign-followup-1-definition-audit",
                "task-campaign-followup-1-counterexample",
            ],
        )
        self.assertEqual(skeptic["depends_on"], ["task-campaign-followup-1-proof"])
        self.assertEqual(
            referee["depends_on"],
            [
                "task-campaign-followup-1-definition-audit",
                "task-campaign-followup-1-counterexample",
                "task-campaign-followup-1-proof",
                "task-campaign-followup-1-skeptic",
            ],
        )
        self.assertEqual(
            plan.task_graph["payload"]["strategy_actions"],
            [
                "definition_assumption_audit",
                "counterexample_search",
                "proof_revision",
                "skeptic_review",
            ],
        )

    def test_referee_directed_route_preserves_target_and_prior_route_dependency(self):
        route = build_referee_directed_route(
            proposition_id="prop-1",
            prior_route_id="route-1",
            route_id="route-2",
            verdict_payload={
                "rationale": "The direct route is inconclusive.",
                "blocking_issues": ["A key implication is unsupported."],
            },
        )

        self.assertEqual(route["artifact_id"], "route-2")
        self.assertEqual(route["payload"]["target_claim_ids"], ["prop-1"])
        self.assertEqual(route["payload"]["dependencies"], ["route-1"])
        self.assertIn("key implication", route["payload"]["rationale"])

    def test_direct_plan_returns_task_graph_proof_task_and_referee_task(self):
        plan = plan_direct_proof_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-direct",
            proof_task_id="task-proof",
            referee_task_id="task-referee",
            proof_objective="Prove directly.",
        )

        ledger = ProofLedger()
        ledger.append(plan.task_graph)
        for task in plan.tasks:
            ledger.append(task)
        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(plan.task_graph["artifact_type"], "task_graph")
        self.assertEqual(plan.tasks[0]["payload"]["task_graph_id"], "task-graph-direct")
        self.assertEqual(plan.tasks[1]["payload"]["assigned_worker_type"], "referee")
        self.assertEqual(plan.tasks[1]["payload"]["depends_on"], ["task-proof"])
        self.assertEqual(
            plan.task_graph["payload"]["edges"],
            [{"from": "task-proof", "to": "task-referee", "kind": "verdict_dependency"}],
        )
        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], ["task-proof"])

    def test_lkb_then_proof_plan_blocks_proof_and_referee_by_dependencies(self):
        plan = plan_lkb_then_proof_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-lkb",
            lkb_task_id="task-lkb",
            proof_task_id="task-proof",
            referee_task_id="task-referee",
            lkb_objective="Retrieve evidence.",
            proof_objective="Prove with evidence.",
        )

        ledger = ProofLedger()
        ledger.append(plan.task_graph)
        for task in plan.tasks:
            ledger.append(task)
        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(
            plan.task_graph["payload"]["edges"],
            [
                {"from": "task-lkb", "to": "task-proof", "kind": "evidence_dependency"},
                {"from": "task-proof", "to": "task-referee", "kind": "verdict_dependency"},
            ],
        )
        self.assertEqual(plan.tasks[1]["payload"]["depends_on"], ["task-lkb"])
        self.assertEqual(plan.tasks[2]["payload"]["depends_on"], ["task-proof"])
        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], ["task-lkb"])

    def test_campaign_revision_plan_returns_proof_revision_then_final_referee(self):
        plan = plan_campaign_revision_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-campaign-revision",
        )

        ledger = ProofLedger()
        ledger.append(plan.task_graph)
        for task in plan.tasks:
            ledger.append(task)
        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(
            _task_ids(plan),
            ["task-campaign-proof-revision", "task-campaign-referee-final"],
        )
        self.assertEqual(plan.tasks[0]["payload"]["assigned_worker_type"], "proof_worker")
        self.assertEqual(plan.tasks[1]["payload"]["assigned_worker_type"], "referee")
        self.assertEqual(plan.tasks[1]["payload"]["depends_on"], ["task-campaign-proof-revision"])
        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], ["task-campaign-proof-revision"])

    def test_campaign_more_evidence_plan_returns_lkb_then_referee(self):
        plan = plan_campaign_more_evidence_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-campaign-more-evidence",
        )

        self.assertEqual(
            _task_ids(plan),
            ["task-campaign-lkb-more-evidence", "task-campaign-referee-more-evidence"],
        )
        self.assertEqual(plan.tasks[0]["payload"]["assigned_worker_type"], "lkb_retrieval_dereference_worker")
        self.assertEqual(plan.tasks[1]["payload"]["depends_on"], ["task-campaign-lkb-more-evidence"])

    def test_campaign_required_lemma_plan_returns_lkb_proof_then_referee(self):
        lemma_targets = [
            {
                "target_type": "required_lemma",
                "lemma_id": "lemma-closure",
                "statement": "If the hypothesis holds, the closure lemma follows.",
                "query": "If the hypothesis holds, the closure lemma follows.",
                "source_proof_attempt_ref": "proof-1",
                "metadata_only": True,
            }
        ]
        plan = plan_campaign_required_lemma_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-campaign-required-lemmas",
            proof_artifact_id="proof-1",
            lemma_targets=lemma_targets,
        )

        self.assertEqual(
            _task_ids(plan),
            [
                "task-campaign-lkb-required-lemmas",
                "task-campaign-proof-required-lemmas",
                "task-campaign-referee-required-lemmas",
            ],
        )
        self.assertEqual(plan.tasks[0]["payload"]["retrieval_targets"], lemma_targets)
        self.assertEqual(plan.tasks[1]["payload"]["depends_on"], ["task-campaign-lkb-required-lemmas"])
        self.assertEqual(plan.tasks[2]["payload"]["depends_on"], ["task-campaign-proof-required-lemmas"])
        self.assertEqual(plan.task_graph["payload"]["strategy_source_proof_id"], "proof-1")

    def test_campaign_assumption_review_plan_returns_audit_then_referee(self):
        plan = plan_campaign_assumption_review_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-campaign-assumption-review",
        )

        self.assertEqual(
            _task_ids(plan),
            ["task-campaign-assumption-review", "task-campaign-referee-assumption-review"],
        )
        self.assertEqual(plan.tasks[0]["payload"]["assigned_worker_type"], "definition_assumption_auditor")
        self.assertEqual(plan.tasks[1]["payload"]["assigned_worker_type"], "referee")
        self.assertEqual(plan.tasks[1]["payload"]["depends_on"], ["task-campaign-assumption-review"])

    def test_literature_signal_plan_maps_projection_to_followup_tasks(self):
        plan = plan_literature_signal_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-literature-response",
            literature_projection=[
                {
                    "artifact_id": "literature-search-1",
                    "recommended_task_types": [
                        "literature_candidate_review",
                        "definition_assumption_auditor",
                        "counterexample_worker",
                        "human_novelty_review",
                    ],
                    "quality_decision": "review_high_relevance_candidates",
                    "max_relevance_score": 9,
                    "top_candidate_ids": ["candidate-1"],
                    "candidate_review_refs": [
                        {
                            "candidate_id": "candidate-1",
                            "title": "Alpha Beta",
                            "source": "Synthetic Metadata Index",
                            "paper_id": "W1",
                            "url": "https://example.invalid/W1",
                            "doi": "",
                            "query_source": "alpha beta",
                            "relevance_score": 9,
                            "matched_terms": ["alpha", "beta"],
                            "support_status": "externally sourced",
                        }
                    ],
                }
            ],
        )

        ledger = ProofLedger()
        ledger.append(plan.task_graph)
        for task in plan.tasks:
            ledger.append(task)
        bundle = ProjectionBuilder().build(ledger.to_dict())
        task_ids = [task["payload"]["task_id"] for task in plan.tasks]

        self.assertEqual(plan.task_graph["artifact_type"], "task_graph")
        self.assertEqual(
            task_ids,
            [
                "task-campaign-literature-candidate-review",
            ],
        )
        self.assertEqual(plan.tasks[0]["payload"]["input_refs"], ["prop-1", "route-1", "literature-search-1"])
        self.assertEqual(plan.tasks[0]["payload"]["assigned_worker_type"], "literature_search_worker")
        self.assertTrue(plan.tasks[0]["payload"]["literature_review_scope"]["metadata_only"])
        self.assertEqual(
            plan.tasks[0]["payload"]["literature_review_scope"]["candidate_review_refs"][0]["candidate_id"],
            "candidate-1",
        )
        self.assertEqual(plan.tasks[0]["payload"]["depends_on"], ["task-campaign-literature-search"])
        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], [])

    def test_literature_candidate_review_plan_routes_variant_to_definition_audit(self):
        plan = plan_literature_candidate_review_response_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-literature-review-response",
            review_artifacts=[_literature_review_artifact("variant")],
        )

        self.assertEqual(_task_ids(plan), ["task-campaign-literature-reviewed-variant-audit"])
        self.assertEqual(plan.tasks[0]["payload"]["assigned_worker_type"], "definition_assumption_auditor")
        self.assertEqual(plan.tasks[0]["payload"]["input_refs"], ["prop-1", "route-1", "objection-review-1"])

    def test_literature_candidate_review_plan_routes_same_claim_to_audit_and_skeptic(self):
        plan = plan_literature_candidate_review_response_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-literature-review-response",
            review_artifacts=[_literature_review_artifact("same_claim")],
        )

        self.assertEqual(
            _task_ids(plan),
            [
                "task-campaign-literature-reviewed-variant-audit",
                "task-campaign-literature-reviewed-novelty",
            ],
        )
        self.assertEqual(plan.tasks[1]["payload"]["assigned_worker_type"], "skeptic_worker")

    def test_literature_candidate_review_plan_routes_counterexample_lead(self):
        plan = plan_literature_candidate_review_response_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-literature-review-response",
            review_artifacts=[_literature_review_artifact("counterexample_lead")],
        )

        self.assertEqual(_task_ids(plan), ["task-campaign-literature-reviewed-counterexample"])
        self.assertEqual(plan.tasks[0]["payload"]["assigned_worker_type"], "counterexample_worker")

    def test_literature_candidate_review_plan_routes_noise_to_followup_search(self):
        plan = plan_literature_candidate_review_response_task_graph(
            proposition_id="prop-1",
            route_id="route-1",
            task_graph_id="task-graph-literature-review-response",
            review_artifacts=[_literature_review_artifact("noise")],
        )

        self.assertEqual(_task_ids(plan), ["task-campaign-literature-reviewed-followup"])
        self.assertEqual(plan.tasks[0]["payload"]["assigned_worker_type"], "literature_search_worker")


def _task_ids(plan):
    return [task["payload"]["task_id"] for task in plan.tasks]


def _literature_review_artifact(review_label: str) -> dict:
    return {
        "artifact_id": "objection-review-1",
        "artifact_type": "objection",
        "payload": {
            "literature_candidate_review": {
                "metadata_only": True,
                "source_payload_included": False,
                "candidate_outcomes": [
                    {
                        "candidate_id": "candidate-1",
                        "review_label": review_label,
                        "rationale": "Metadata indicates a generic follow-up class.",
                    }
                ],
            }
        },
    }


if __name__ == "__main__":
    unittest.main()
