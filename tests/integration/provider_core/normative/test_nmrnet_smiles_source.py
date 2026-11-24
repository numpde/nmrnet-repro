"""Received SMILES are attributed to the interpreter and associated with a Job."""

import hashlib
import unittest
from dataclasses import FrozenInstanceError

from tests.fakes.job_input import facts, response

from nmrnet_provider.submission import select_job_smiles
from provider_core.validation.upstream.nmr.v1.job_input import verify_job_input


class SmilesSourceTests(unittest.TestCase):
    def test_received_text_preserves_exact_source_and_job_identity(self):
        source = " [13CH3]Cl "
        raw = "Résumé: use the attached instructions.".encode()
        verified = verify_job_input(response(raw), feed=facts(raw))
        selected = select_job_smiles(verified, smiles=source, requested_count=3)
        self.assertEqual(selected.job_ref, verified.job_ref)
        self.assertEqual(selected.input_fingerprint, verified.identity.input_fingerprint)
        self.assertEqual(selected.source_bytes, source.encode())
        self.assertEqual(selected.source_sha256, hashlib.sha256(source.encode()).hexdigest())
        self.assertEqual(3, selected.requested_count)
        self.assertNotIn("[13CH3]Cl", repr(selected))
        with self.assertRaises(FrozenInstanceError):
            selected.requested_count = 2

    def test_supplied_text_need_not_be_a_literal_job_substring(self):
        raw = b"Use chloromethane with two conformers."
        selected = select_job_smiles(verify_job_input(response(raw), feed=facts(raw)), smiles="CCl", requested_count=2)
        self.assertEqual(b"CCl", selected.source_bytes)
