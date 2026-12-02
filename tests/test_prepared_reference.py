"""Fresh execution provenance must not change the pinned scientific oracle."""

import hashlib
import json
import unittest

from tests.integration.prediction_parity.prepared_reference import reference_preparation


class PreparedReferenceTests(unittest.TestCase):
    def setUp(self):
        self.historical = {
            'execution': {'image': 'historical-image'},
            'record_id': '123',
            'sources': {'archive': 'verified-archive'},
            'selection': {'count_per_element': 2},
            'elements': {'H': {'sha256': 'a' * 64}, 'C': {'sha256': 'b' * 64}},
        }
        encoded = self.encode(self.historical)
        self.reference = {
            'preparation_execution': self.historical['execution'],
            'evidence_identities': {'prepared_receipt': {
                'size': len(encoded), 'sha256': hashlib.sha256(encoded).hexdigest(),
            }},
        }

    @staticmethod
    def encode(receipt):
        return (json.dumps(receipt, indent=2, sort_keys=True) + '\n').encode()

    def test_new_execution_is_preserved_without_rewriting_either_input(self):
        current = self.historical | {'execution': {'image': 'current-image'}}
        content = self.encode(current)
        reference_before = self.encode(self.reference)
        self.assertEqual(current, reference_preparation(content, self.reference))
        self.assertEqual(self.encode(current), content)
        self.assertEqual(reference_before, self.encode(self.reference))

    def test_every_scientific_field_and_added_field_remain_bound_to_original_hash(self):
        for name in ('record_id', 'sources', 'selection', 'elements', 'extra'):
            with self.subTest(name=name):
                changed = self.historical | {name: 'changed', 'execution': {'image': 'current'}}
                with self.assertRaisesRegex(ValueError, 'pinned scientific reference'):
                    reference_preparation(self.encode(changed), self.reference)

    def test_execution_provenance_cannot_be_omitted(self):
        current = {key: value for key, value in self.historical.items() if key != 'execution'}
        with self.assertRaisesRegex(ValueError, 'execution provenance is missing'):
            reference_preparation(self.encode(current), self.reference)

    def test_duplicate_keys_and_format_changes_are_not_normalized_away(self):
        content = self.encode(self.historical)
        for changed in (content + b' ', content.replace(b'"record_id": "123"',
                        b'"record_id": "tampered", "record_id": "123"')):
            with self.subTest(content=changed):
                with self.assertRaisesRegex(ValueError, 'canonical producer output'):
                    reference_preparation(changed, self.reference)
