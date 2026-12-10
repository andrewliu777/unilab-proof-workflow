"""Regression checks for the portable demo and custom KB boundary."""

import json
from pathlib import Path
import tempfile
import unittest

from ap3.dereference import find_source_text_path
from examples.axiom_t.run import EXAMPLE, run
from unilab.validation import UniLabValidationError, validate_file_id


class PublicCampaignTests(unittest.TestCase):
    def test_worker_ids_are_single_path_components(self):
        validate_file_id('referee.review-v2', 'artifact_id')
        validate_file_id('source:card-01', 'artifact_id')
        for value in ('reports/review', 'reports\\review', '.', '', None):
            with self.subTest(value=value), self.assertRaises(UniLabValidationError):
                validate_file_id(value, 'artifact_id')

    def test_record_matches_real_offline_run(self):
        expected = json.loads((EXAMPLE / 'record.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as work:
            record = run(Path(work))
            reports = (Path(work) / 'round-reports').glob('round-*.md')
            self.assertEqual(len(list(reports)), 2)
        self.assertEqual(record, expected)

    def test_source_key_must_match_exactly_and_unambiguously(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            sources = root / 'references' / 'tex-source'
            first = sources / 'general-logic' / 'modal-logic' / 'cleaned' / 'body.txt'
            first.parent.mkdir(parents=True)
            first.write_text('First definition.\n', encoding='utf-8')
            self.assertIsNone(find_source_text_path(root, source_key='logic'))
            self.assertEqual(find_source_text_path(root, source_key='modal-logic'), first.resolve())
            other = sources / 'algebraic-logic' / 'modal-logic' / 'cleaned' / 'body.txt'
            other.parent.mkdir(parents=True)
            other.write_text('Second definition.\n', encoding='utf-8')
            self.assertIsNone(find_source_text_path(root, source_key='modal-logic'))

    def test_metadata_cannot_redirect_source_reads_outside_chosen_root(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work) / 'kb'
            root.mkdir()
            outside = Path(work) / 'elsewhere'
            index = outside / 'index' / 'sources.json'
            index.parent.mkdir(parents=True)
            index.write_text('{}', encoding='utf-8')
            body = outside / 'cleaned' / 'body.txt'
            body.parent.mkdir()
            body.write_text('Unrelated text.', encoding='utf-8')
            metadata = {'extraction': {'source_index': str(index)}}
            self.assertIsNone(find_source_text_path(root, source_key='primer', card_metadata=metadata))
