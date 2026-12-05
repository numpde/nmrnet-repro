"""Frozen generated collections cross the protocol without regeneration."""

from provider_core.container_guard import require_container

require_container()

import sys
import unittest

from tests.unit.smiles_fakes import SETTINGS, SOURCE, collection, typed_result_size

from nmrnet_provider.smiles import ConformerShortfall
from nmrnet_provider.smiles_protocol import conformer_reply, prepared_conformers


class SmilesProtocolNormativeTests(unittest.TestCase):
    def test_exact_bytes_ids_and_private_metadata_round_trip_in_returned_order(self):
        expected = collection()
        reply = conformer_reply(expected, encoded_size=typed_result_size)
        actual = prepared_conformers(reply, SOURCE, 2, **SETTINGS)

        self.assertEqual(actual, expected)
        self.assertEqual([item.conformer_id for item in actual.conformers], [2, 0])
        self.assertNotIn("PRIVATE_NATIVE_DIAGNOSTIC", repr(actual))
        self.assertNotIn("rdkit", sys.modules)

    def test_shortfall_keeps_the_whole_partial_and_zero_is_not_success(self):
        for identifiers in ((2, 0), ()):
            with self.subTest(identifiers=identifiers):
                partial = collection(identifiers, requested=3)
                reply = conformer_reply(partial, encoded_size=typed_result_size)

                with self.assertRaises(ConformerShortfall) as caught:
                    prepared_conformers(reply, SOURCE, 3, **SETTINGS)

                self.assertEqual(caught.exception.partial, partial)
                self.assertNotIn("PRIVATE_NATIVE_DIAGNOSTIC", str(caught.exception))

    def test_encoder_refuses_more_conformers_than_the_requested_collection(self):
        with self.assertRaisesRegex(ValueError, "count"):
            conformer_reply(collection(requested=1), encoded_size=typed_result_size)
