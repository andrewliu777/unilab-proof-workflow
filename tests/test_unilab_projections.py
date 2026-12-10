import unittest

from unilab.ledger import ProofLedger
from unilab.projections import ProjectionBuilder
from unilab.schema import ActorType, Artifact, ArtifactType, Route, Task, TaskGraph, TaskStatus


class UniLabProjectionTests(unittest.TestCase):
    def test_empty_ledger_projection_is_stable(self):
        bundle = ProjectionBuilder().build(ProofLedger().to_dict())

        self.assertEqual(bundle.status["total_artifacts"], 0)
        self.assertEqual(bundle.status["artifact_counts"], {})
        self.assertEqual(bundle.tasks, [])
        self.assertEqual(bundle.routes, [])
        self.assertEqual(bundle.task_graphs, [])
        self.assertEqual(bundle.feedback, [])
        self.assertEqual(bundle.literature, [])
        self.assertEqual(bundle.task_queue, [])

    def test_batch_projection_is_deterministic_for_same_artifact_order(self):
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
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove the target.",
                owner="proof-worker",
                assigned_worker_type="proof",
                task_id="task-1",
            ).artifact()
        )
        ledger_data = ledger.to_dict()

        first = ProjectionBuilder().build(ledger_data)
        second = ProjectionBuilder().build(ledger_data)

        self.assertEqual(first, second)

    def test_task_queue_uses_latest_task_status(self):
        ledger = ProofLedger()
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove the target.",
                owner="proof-worker",
                assigned_worker_type="proof",
                task_id="task-1",
            ).artifact()
        )
        ledger.append(
            TaskStatus(
                task_id="task-1",
                status="running",
                output_refs=["spawn-1"],
                status_id="task-status-1",
            ).artifact()
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(bundle.task_queue, [])

    def test_task_queue_blocks_until_dependencies_complete(self):
        ledger = ProofLedger()
        ledger.append(
            Task(
                route_id="route-1",
                kind="lkb",
                objective="Retrieve evidence.",
                owner="lkb-worker",
                assigned_worker_type="lkb_retrieval_dereference_worker",
                task_graph_id="task-graph-1",
                task_id="task-lkb",
            ).artifact()
        )
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove after retrieval.",
                owner="proof-worker",
                assigned_worker_type="proof_worker",
                task_graph_id="task-graph-1",
                depends_on=["task-lkb"],
                task_id="task-proof",
            ).artifact()
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], ["task-lkb"])
        proof_projection = next(task for task in bundle.tasks if task["task_id"] == "task-proof")
        self.assertEqual(proof_projection["depends_on"], ["task-lkb"])
        self.assertEqual(proof_projection["task_graph_id"], "task-graph-1")

    def test_task_graph_projection_summarizes_graph_artifacts(self):
        ledger = ProofLedger()
        ledger.append(
            TaskGraph(
                proposition_id="prop-1",
                route_id="route-1",
                nodes=[{"task_id": "task-lkb"}, {"task_id": "task-proof"}],
                edges=[{"from": "task-lkb", "to": "task-proof"}],
                stop_conditions=["route_refuted"],
                task_graph_id="task-graph-1",
            ).artifact()
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(bundle.task_graphs[0]["task_graph_id"], "task-graph-1")
        self.assertEqual(bundle.task_graphs[0]["node_count"], 2)
        self.assertEqual(bundle.task_graphs[0]["edge_count"], 1)
        self.assertEqual(bundle.task_graphs[0]["stop_conditions"], ["route_refuted"])

    def test_task_queue_unblocks_completed_dependencies(self):
        ledger = ProofLedger()
        ledger.append(
            Task(
                route_id="route-1",
                kind="lkb",
                objective="Retrieve evidence.",
                owner="lkb-worker",
                assigned_worker_type="lkb_retrieval_dereference_worker",
                task_graph_id="task-graph-1",
                task_id="task-lkb",
            ).artifact()
        )
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove after retrieval.",
                owner="proof-worker",
                assigned_worker_type="proof_worker",
                task_graph_id="task-graph-1",
                depends_on=["task-lkb"],
                task_id="task-proof",
            ).artifact()
        )
        ledger.append(
            TaskStatus(
                task_id="task-lkb",
                status="completed",
                output_refs=["evidence-1"],
                status_id="task-status-lkb",
            ).artifact()
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], ["task-proof"])

    def test_task_queue_blocks_missing_dependency(self):
        ledger = ProofLedger()
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove after missing dependency.",
                owner="proof-worker",
                assigned_worker_type="proof_worker",
                depends_on=["task-missing"],
                task_id="task-proof",
            ).artifact()
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(bundle.task_queue, [])

    def test_nonblocking_lkb_feedback_does_not_block_task_queue_or_route_status(self):
        ledger = ProofLedger()
        ledger.append(
            Route(
                proposition_id="prop-1",
                kind="proof",
                title="Route with async feedback",
                rationale="Feedback should remain asynchronous.",
                route_id="route-1",
            ).artifact()
        )
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove while feedback is open.",
                owner="proof-worker",
                assigned_worker_type="proof_worker",
                task_id="task-proof",
            ).artifact()
        )
        ledger.append(
            _feedback(
                feedback_id="feedback-1",
                route_id="route-1",
                severity="high",
                blocking=False,
            )
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual([task["payload"]["task_id"] for task in bundle.task_queue], ["task-proof"])
        self.assertEqual(bundle.routes[0]["status"], "proposed")
        self.assertEqual(bundle.feedback[0]["blocking"], False)
        self.assertEqual(bundle.status["feedback_counts"], {"nonblocking": 1})

    def test_blocking_lkb_feedback_blocks_target_task_queue(self):
        ledger = ProofLedger()
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove after blocking feedback is resolved.",
                owner="proof-worker",
                assigned_worker_type="proof_worker",
                task_id="task-proof",
            ).artifact()
        )
        ledger.append(
            _feedback(
                feedback_id="feedback-1",
                task_id="task-proof",
                severity="blocking",
            )
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(bundle.task_queue, [])
        self.assertEqual(bundle.feedback[0]["blocks_task_ids"], ["task-proof"])
        self.assertEqual(bundle.status["feedback_counts"], {"blocking": 1})

    def test_blocking_lkb_feedback_blocks_tasks_on_target_route(self):
        ledger = ProofLedger()
        ledger.append(
            Task(
                route_id="route-1",
                kind="proof_attempt",
                objective="Prove after route feedback is resolved.",
                owner="proof-worker",
                assigned_worker_type="proof_worker",
                task_id="task-proof",
            ).artifact()
        )
        ledger.append(
            _feedback(
                feedback_id="feedback-1",
                route_id="route-1",
                blocking=True,
            )
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        self.assertEqual(bundle.task_queue, [])
        self.assertEqual(bundle.feedback[0]["blocks_route_ids"], ["route-1"])
        self.assertEqual(bundle.status["feedback_counts"], {"blocking": 1})

    def test_literature_projection_exposes_strategy_signals(self):
        ledger = ProofLedger()
        ledger.append(
            Artifact(
                artifact_id="literature-search-1",
                artifact_type=ArtifactType.LITERATURE_SEARCH,
                created_by=ActorType.WORKER,
                payload={
                    "search_id": "literature-search-1",
                    "route_id": "route-1",
                    "target_claim_id": "claim-1",
                    "metadata_only": True,
                    "source_payload_included": False,
                    "external_api_used": True,
                    "backend": "arxiv_metadata",
                    "query_plan": ["Search theorem variants."],
                    "query_variants": ["alpha beta variants"],
                    "candidate_papers": [
                        {
                            "candidate_id": "candidate-1",
                            "title": "Candidate",
                            "why_relevant": "metadata-level match",
                            "relevance_score": 8,
                            "matched_terms": ["alpha", "beta"],
                            "query_source": "alpha beta",
                        }
                    ],
                    "citation_neighbors": [{"title": "Neighbor"}],
                    "reading_leads": [
                        {
                            "lead_id": "lead-candidate-1",
                            "title_or_query": "Candidate",
                            "priority": "high",
                            "possible_use": "proof_idea",
                        }
                    ],
                    "proof_strategy_leads": [{"lead_type": "neighboring_proof_strategy"}],
                    "possible_variants": [{"variant_type": "hypothesis_change"}],
                    "possible_counterexample_leads": [{"lead_type": "missing_hypothesis"}],
                    "novelty_risk": "high",
                    "source_support_label": "externally sourced",
                },
            )
        )

        bundle = ProjectionBuilder().build(ledger.to_dict())

        literature = bundle.literature[0]
        self.assertEqual(literature["candidate_count"], 1)
        self.assertEqual(literature["citation_neighbor_count"], 1)
        self.assertEqual(literature["reading_lead_count"], 1)
        self.assertEqual(literature["proof_strategy_lead_count"], 1)
        self.assertEqual(literature["high_priority_reading_lead_count"], 1)
        self.assertEqual(literature["top_reading_lead_ids"], ["lead-candidate-1"])
        self.assertEqual(literature["possible_variant_count"], 1)
        self.assertEqual(literature["possible_counterexample_lead_count"], 1)
        self.assertEqual(literature["max_relevance_score"], 8)
        self.assertEqual(literature["high_relevance_candidate_count"], 1)
        self.assertEqual(literature["quality_decision"], "review_high_relevance_candidates")
        self.assertEqual(literature["top_candidate_ids"], ["candidate-1"])
        self.assertEqual(literature["novelty_risk"], "high")
        self.assertEqual(
            literature["recommended_task_types"],
            [
                "counterexample_worker",
                "definition_assumption_auditor",
                "human_novelty_review",
                "literature_candidate_review",
                "proof_worker",
                "skeptic_worker",
            ],
        )
        self.assertEqual(bundle.status["literature_counts"], {"high": 1})


def _feedback(
    *,
    feedback_id: str,
    route_id: str | None = None,
    task_id: str | None = None,
    severity: str = "medium",
    blocking: bool | None = None,
) -> Artifact:
    payload = {
        "feedback_id": feedback_id,
        "request_type": "metadata_review",
        "source_key": "synthetic-source",
        "source_qualified_item_id": "synthetic-source:card-00001",
        "reason": "Synthetic metadata-only feedback for projection tests.",
        "metadata_only": True,
        "severity": severity,
    }
    if blocking is not None:
        payload["blocking"] = blocking
    if route_id:
        payload["route_id"] = route_id
    if task_id:
        payload["task_id"] = task_id
    return Artifact(
        artifact_id=feedback_id,
        artifact_type=ArtifactType.LKB_FEEDBACK_REQUEST,
        created_by=ActorType.WORKER,
        payload=payload,
    )


if __name__ == "__main__":
    unittest.main()
