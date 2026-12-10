import json
import tempfile
import unittest
from pathlib import Path

from unilab.lkb import (
    build_context_packet_from_lkb_pack,
    evidence_refs_from_context_pack_metadata,
    evidence_refs_from_expansion,
)
from unilab.schema import EvidenceKind


class UniLabLKBAdapterTests(unittest.TestCase):
    def test_build_context_packet_reuses_legacy_retrieval_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "context-pack.json"
            path.write_text(
                json.dumps(
                    {
                        "primary_cards": [
                            {
                                "item_id": "source-a:card-00001",
                                "card_type": "theorem",
                                "source_key": "source-a",
                                "generated_title": "Theorem Alpha",
                                "statement_range": {"line_start": 1, "line_end": 2},
                                "retrieval": {"final_tier": "primary_cards"},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            packet = build_context_packet_from_lkb_pack(
                proof_run_like=self.proof_run_like(),
                subgoal_id="claim-1",
                context_pack_path=path,
            )

        self.assertEqual(packet["core_items"][0]["item_id"], "source-a:card-00001")
        self.assertEqual(packet["core_items"][0]["statement_pointer"], "source-a:lines 1-2")

    def test_evidence_refs_from_metadata_only_expansion_omit_source_payload(self):
        expansion = {
            "packet_id": "packet-1",
            "expanded_items": [
                {
                    "item_id": "source-a:card-00001",
                    "statement_pointer": "source-a:lines 1-2",
                    "proof_pointer": "source-a:lines 3-4",
                    "statement_excerpt": None,
                    "proof_excerpt": None,
                }
            ],
        }

        refs = evidence_refs_from_expansion(claim_id="claim-1", expansion=expansion)

        self.assertEqual([ref.kind for ref in refs], [EvidenceKind.CONTEXT_PACK])
        self.assertFalse(any(ref.dereferenced for ref in refs))
        self.assertTrue(all(ref.source_payload_included is False for ref in refs))

    def test_evidence_refs_from_context_pack_metadata_rank_generic_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "context-pack.json"
            path.write_text(
                json.dumps(
                    {
                        "primary_cards": [
                            {
                                "item_id": "source-a:card-00001",
                                "card_type": "theorem",
                                "source_key": "source-a",
                                "generated_title": "Compactness theorem for filtered structures",
                                "statement_summary": "A compactness result for filtered structures.",
                                "keywords": ["compactness", "filtered structures"],
                                "statement_range": {"line_start": 1, "line_end": 2},
                                "proof": {"proof_range": {"line_start": 3, "line_end": 5}},
                                "retrieval": {"final_tier": "primary_cards"},
                            },
                            {
                                "item_id": "source-a:card-00002",
                                "card_type": "definition",
                                "source_key": "source-a",
                                "generated_title": "Unrelated definition",
                                "statement_range": {"line_start": 8, "line_end": 9},
                                "retrieval": {"final_tier": "primary_cards"},
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )

            source = Path(tmp) / "references/tex-source/general-logic/source-a/cleaned/body.tex"
            source.parent.mkdir(parents=True)
            source.write_text("Test statement.\nTest statement ends.\nTest proof.\nTest step.\nTest proof ends.\n",
                              encoding="utf-8")
            refs = evidence_refs_from_context_pack_metadata(
                claim_id="claim-compactness",
                query="prove compactness for filtered structures",
                context_pack_path=path,
                evidence_id_prefix="evidence-test",
            )

        self.assertEqual(refs[0].source_qualified_item_id, "source-a:card-00001")
        self.assertEqual({ref.kind for ref in refs[:2]}, {EvidenceKind.LKB_STATEMENT, EvidenceKind.LKB_PROOF})
        self.assertTrue(all(ref.source_payload_included is False for ref in refs))

    def test_out_of_range_proof_does_not_inherit_statement_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pack = root / "context-pack.json"
            pack.write_text(json.dumps({"primary_cards": [{
                "item_id": "sample:lemma", "source_key": "sample", "card_type": "lemma",
                "title": "Identity lemma", "statement_pointer": "sample:lines 1-1",
                "proof_pointer": "sample:lines 2-3",
            }]}), encoding="utf-8")
            source = root / "references/tex-source/general-logic/sample/cleaned/body.tex"
            source.parent.mkdir(parents=True)
            source.write_text("A synthetic statement.\nA partial proof.\n", encoding="utf-8")
            refs = evidence_refs_from_context_pack_metadata(
                claim_id="claim-test", query="identity lemma", context_pack_path=pack,
                evidence_id_prefix="evidence-test",
            )

        self.assertEqual([ref.kind for ref in refs], [EvidenceKind.LKB_STATEMENT])

    @staticmethod
    def proof_run_like():
        return {
            "run_id": "unilab-test-run",
            "subgoals": [
                {
                    "subgoal_id": "claim-1",
                    "statement": "alpha theorem",
                    "retrieval_intent": {
                        "intent_id": "intent-1",
                        "subgoal_id": "claim-1",
                        "query": "alpha theorem",
                        "desired_dependency_roles": [],
                        "required_item_types": ["theorem"],
                        "context_budget": {},
                        "open_questions": [],
                    },
                    "context_budget": {
                        "max_core_items": 1,
                        "max_aux_items": 0,
                        "max_context_items": 0,
                        "include_weak_candidates": False,
                    },
                }
            ]
        }


if __name__ == "__main__":
    unittest.main()
