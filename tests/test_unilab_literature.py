import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote_plus
from urllib.request import Request

from unilab.literature import (
    LiteratureSearchResult,
    build_literature_search_artifact,
    build_query_variants,
    load_literature_secrets,
    rank_literature_candidates,
    search_literature_metadata,
)
from unilab.validation import validate_artifact


class UniLabLiteratureTests(unittest.TestCase):
    def test_arxiv_metadata_search_strips_summary_text(self):
        result = search_literature_metadata(
            backend="arxiv",
            query_variants=["alpha beta counterexample"],
            max_results=2,
            opener=_fake_opener(_ARXIV_RESPONSE),
        )
        artifact = build_literature_search_artifact(
            search_id="literature-search-test",
            route_id="route-1",
            target_claim_id="prop-1",
            result=result,
            worker_execution_mode="local_fallback",
        )

        validate_artifact(artifact)
        serialized = json.dumps(artifact["payload"]).lower()
        self.assertEqual(result.backend, "arxiv")
        self.assertEqual(len(result.candidate_papers), 1)
        self.assertEqual(artifact["payload"]["candidate_papers"][0]["paper_id"], "2401.00001v1")
        self.assertEqual(artifact["payload"]["reading_leads"][0]["candidate_id"], artifact["payload"]["candidate_papers"][0]["candidate_id"])
        self.assertIn("reading_instructions", artifact["payload"]["reading_leads"][0])
        self.assertTrue(artifact["payload"]["external_api_used"])
        self.assertNotIn("abstract", serialized)
        self.assertNotIn("summary text", serialized)

    def test_openalex_metadata_search_strips_inverted_abstract_payload(self):
        result = search_literature_metadata(
            backend="openalex",
            query_variants=["alpha beta"],
            max_results=2,
            opener=_fake_opener(json.dumps(_OPENALEX_RESPONSE).encode("utf-8")),
        )
        artifact = build_literature_search_artifact(
            search_id="literature-search-openalex",
            route_id="route-1",
            target_claim_id="prop-1",
            result=result,
            worker_execution_mode="local_fallback",
        )

        validate_artifact(artifact)
        serialized = json.dumps(artifact["payload"]).lower()
        self.assertEqual(result.backend, "openalex")
        self.assertEqual(artifact["payload"]["candidate_papers"][0]["paper_id"], "W123")
        self.assertEqual(artifact["payload"]["proof_strategy_leads"][0]["lead_type"], "candidate_neighbor_strategy")
        self.assertNotIn("abstract", serialized)
        self.assertNotIn("forbidden", serialized)

    def test_openalex_metadata_search_handles_null_source(self):
        response = {
            "results": [
                {
                    "id": "https://openalex.org/W999",
                    "display_name": "Alpha beta without source metadata",
                    "publication_year": 2024,
                    "authorships": [],
                    "primary_location": {"source": None},
                }
            ]
        }

        result = search_literature_metadata(
            backend="openalex",
            query_variants=["alpha beta"],
            max_results=1,
            opener=_fake_opener(json.dumps(response).encode("utf-8")),
        )

        self.assertEqual(result.candidate_papers[0]["source"], "OpenAlex")

    def test_backend_error_artifact_remains_metadata_only_and_retryable(self):
        artifact = build_literature_search_artifact(
            search_id="literature-search-error",
            route_id="route-1",
            target_claim_id="prop-1",
            result=LiteratureSearchResult(
                backend="arxiv",
                query_variants=["query"],
                backend_error="arxiv metadata query failed: timed out",
            ),
            worker_execution_mode="local_fallback",
        )

        validate_artifact(artifact)
        self.assertFalse(artifact["payload"]["external_api_used"])
        self.assertEqual(artifact["payload"]["novelty_risk"], "unknown_backend_error")
        self.assertEqual(artifact["payload"]["candidate_papers"], [])

    def test_query_variants_and_secret_loading_are_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".secrets"
            path.write_text("ARXIV_API_KEY=fake\nOPENALEX_EMAIL=owner@example.test\n", encoding="utf-8")

            variants = build_query_variants("A alpha beta theorem", ["gamma delta", "alpha"], max_variants=4)
            secrets = load_literature_secrets(path)

        self.assertEqual(len(variants), 4)
        self.assertIn("ARXIV_API_KEY", secrets)
        self.assertIn("OPENALEX_EMAIL", secrets)

    def test_query_variants_strip_numbered_result_labels(self):
        variants = build_query_variants(
            "Corollary 25.14 — Alpha Beta",
            ["gamma delta", "epsilon"],
            max_variants=5,
        )

        self.assertEqual(variants[0], "Alpha Beta")
        self.assertIn("Alpha Beta gamma delta epsilon", variants)
        self.assertNotEqual(variants[0], "Corollary 25.14 — Alpha Beta")

    def test_query_variants_include_phrase_and_acronym_forms(self):
        variants = build_query_variants(
            "Long hypothesis implies target conclusion",
            ["Long hypothesis", "target conclusion", "ambient objects"],
            max_variants=10,
        )

        self.assertIn('"Long hypothesis" "target conclusion" "ambient objects"', variants)
        self.assertIn("LH TC AO", variants)
        self.assertIn("LH implies TC", variants)

    def test_arxiv_search_uses_phrase_conjunction_for_quoted_queries(self):
        seen_urls: list[str] = []

        def opener(request: Request, timeout: int):
            seen_urls.append(unquote_plus(request.full_url))
            return _FakeResponse(_ARXIV_RESPONSE)

        search_literature_metadata(
            backend="arxiv",
            query_variants=['"Long hypothesis" "target conclusion"'],
            max_results=1,
            opener=opener,
        )

        self.assertIn('search_query=all:"Long hypothesis" AND all:"target conclusion"', seen_urls[0])

    def test_candidate_ranking_prefers_title_overlap(self):
        candidates = rank_literature_candidates(
            [
                {
                    "candidate_id": "weak",
                    "title": "Unrelated Omega Zeta",
                    "source": "Generic Source",
                    "paper_id": "W1",
                    "url": "https://doi.org/10.1/weak",
                },
                {
                    "candidate_id": "strong",
                    "title": "Alpha Beta Gamma Delta",
                    "source": "Generic Source",
                    "paper_id": "W2",
                    "url": "https://doi.org/10.1/strong",
                },
            ],
            query_variants=["Alpha Beta Gamma Delta"],
            max_results=2,
        )

        self.assertEqual(candidates[0]["candidate_id"], "strong")
        self.assertGreater(candidates[0]["relevance_score"], candidates[1]["relevance_score"])
        self.assertEqual(candidates[0]["matched_terms"], ["alpha", "beta", "delta", "gamma"])

    def test_candidate_ranking_prefers_contiguous_query_phrase(self):
        candidates = rank_literature_candidates(
            [
                {
                    "candidate_id": "scattered",
                    "title": "Alpha Omega Beta",
                    "source": "Generic Source",
                    "paper_id": "W1",
                    "url": "https://doi.org/10.1/scattered",
                },
                {
                    "candidate_id": "contiguous",
                    "title": "Alpha Beta",
                    "source": "Generic Source",
                    "paper_id": "W2",
                    "url": "https://doi.org/10.1/contiguous",
                },
            ],
            query_variants=[
                "Alpha Beta",
                "Alpha Beta Gamma",
            ],
            max_results=2,
        )

        self.assertEqual(candidates[0]["candidate_id"], "contiguous")


def _fake_opener(body: bytes):
    def opener(request: Request, timeout: int):
        if not request.full_url.startswith("https://"):
            raise AssertionError(request.full_url)
        if timeout < 1:
            raise AssertionError(timeout)
        return _FakeResponse(body)

    return opener


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self) -> bytes:
        return self.body


_ARXIV_RESPONSE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>https://arxiv.org/abs/2401.00001v1</id>
    <published>2024-01-01T00:00:00Z</published>
    <title>Counterexamples to an alpha beta variant</title>
    <summary>Forbidden summary text that must never enter UniLab artifacts.</summary>
    <author><name>A. Author</name></author>
    <arxiv:doi>10.0000/example</arxiv:doi>
  </entry>
</feed>
"""


_OPENALEX_RESPONSE = {
    "results": [
        {
            "id": "https://openalex.org/W123",
            "display_name": "A metadata title for alpha beta",
            "publication_year": 2023,
            "doi": "https://doi.org/10.0000/example",
            "abstract_inverted_index": {"Forbidden": [0], "abstract": [1]},
            "authorships": [{"author": {"display_name": "B. Author"}}],
            "primary_location": {"source": {"display_name": "Example Journal"}},
        }
    ]
}


if __name__ == "__main__":
    unittest.main()
