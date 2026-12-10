import json
import shutil
import tempfile
import unittest
from pathlib import Path

from unilab.starter import (
    default_campaign_out_dir,
    render_campaign_view,
    render_next_action,
    start_campaign_from_lkb_root,
    start_campaign_from_text,
)


class UniLabStarterTests(unittest.TestCase):
    def test_starter_runs_text_campaign_and_renders_campaign_owned_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "starter-text-run"
            view = start_campaign_from_text(
                text="For every object satisfying the listed assumptions, the target relation is preserved.",
                title="Synthetic preservation proposition",
                proposition_id="prop-starter-text",
                domain="synthetic algebra",
                assumptions=["object satisfies the route hypotheses"],
                keywords=["preservation", "relation"],
                out_dir=out_dir,
                overwrite=True,
            )
            rendered = render_campaign_view(view)
            next_action = render_next_action(view)

        self.assertEqual(view.outcome, "needs_human_decision")
        self.assertEqual(view.target_id, "prop-starter-text")
        self.assertFalse((out_dir.parent / f"{out_dir.name}-inputs" / "proposition.json").exists())
        self.assertIn("Outcome: needs_human_decision", rendered)
        self.assertIn("Next worker:", rendered)
        self.assertIn("Safe to continue:", rendered)
        self.assertIn("Report:", rendered)
        self.assertIn("Next worker:", next_action)

    def test_starter_runs_lkb_campaign_with_worker_research_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lkb"
            _write_context_pack(root)
            out_dir = Path(tmp) / "starter-lkb-run"

            view = start_campaign_from_lkb_root(
                lkb_root=root,
                out_dir=out_dir,
                enable_literature_search=True,
                overwrite=True,
                max_rounds=4,
                max_tasks=20,
            )
            rendered = render_campaign_view(view)

        self.assertEqual(view.outcome, "needs_human_decision")
        self.assertGreaterEqual(view.lkb_supported_ref_count, 2)
        self.assertEqual(view.proof_status, "partial")
        self.assertIn("proof_worker", view.worker_roles_used)
        self.assertIn("referee", view.worker_roles_used)
        self.assertIn("Evidence refs:", rendered)
        self.assertIn("Next action:", rendered)

    def test_starter_can_choose_private_default_output_dir(self):
        out_dir = default_campaign_out_dir("Synthetic default output proposition")
        try:
            view = start_campaign_from_text(
                text="Every compact synthetic object has a finite diagnostic cover.",
                title="Synthetic default output proposition",
                proposition_id="prop-starter-default-out",
                out_dir=out_dir,
                overwrite=True,
                max_rounds=1,
                max_tasks=8,
            )
            report_exists = Path(view.report_path).exists()
        finally:
            if out_dir.exists():
                shutil.rmtree(out_dir)

        self.assertTrue(out_dir.name.startswith("unilab-synthetic-default-output-proposition-"))
        self.assertTrue(report_exists)
        self.assertEqual(view.target_id, "prop-starter-default-out")


def _write_context_pack(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    source = root / "references/tex-source/general-logic/source-a/cleaned/body.tex"
    source.parent.mkdir(parents=True)
    source.write_text("Adding zero to an integer leaves it unchanged.\n"
                      "Zero is the additive identity.\nThe claim follows from that identity.\n", encoding="utf-8")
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
                        "display_title": "Proposition - A modest algebra identity",
                        "generated_title": "Proposition - A modest algebra identity",
                        "proof_available": True,
                        "proof_pointer": {"proof_range": {"line_start": 2, "line_end": 3}},
                        "statement_pointer": {"statement_range": {"line_start": 1, "line_end": 1}},
                        "statement_line_count": 1,
                        "needs_range_review": False,
                        "keywords": ["algebra", "identity"],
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


if __name__ == "__main__":
    unittest.main()
