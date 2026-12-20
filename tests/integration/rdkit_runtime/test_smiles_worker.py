"""Run the actual native generator across the one-use private process channel.

Shortfall and unexpected failure are controlled injections, not observed natural
ETKDG failure rates. These process tests do not prove host container retirement.
"""

from provider_core.container_guard import require_container

require_container()

import hashlib
import json
import unittest
from unittest.mock import Mock

from tests.integration.rdkit_runtime.source_runner import native_call

from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.smiles import ConformerShortfall, GenerationSettings
from nmrnet_provider.smiles_client import SmilesClient
from nmrnet_provider.source_call import NativePolicy
from provider_core.process_wire import decoded_error_evidence
from provider_core.conversation_errors import ToolRejected

SETTINGS = GenerationSettings(seed=20261019, max_iterations=1280, timeout_seconds=1, max_atoms=128)


def worker_bootstrap(fault):
    common = (
        "from provider_core.process_worker import main\n"
        "from unittest.mock import patch\n"
    )

    if fault == "shortfall":
        return (
            common
            + """
from rdkit.Chem import rdDistGeom
original = rdDistGeom.EmbedMultipleConfs
def subset(molecule, *, numConfs, params):
    return list(original(molecule, numConfs=numConfs, params=params))[::2]
with patch.object(rdDistGeom, 'EmbedMultipleConfs', side_effect=subset):
    main()
"""
        )

    if fault == "crash":
        return (
            common
            + """
with patch('nmrnet_provider.source_contribution.generate_conformers', side_effect=RuntimeError('PRIVATE_WORKER_FAULT')):
    main()
"""
        )

    return common + "main()\n"


class NativeSmilesWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def generate(self, source, count, *, fault=None):
        permission = Mock()

        client = SmilesClient(
            policy=NativePolicy(5, 5, 5),
            settings=SETTINGS,
            operation_seconds=5,
            require_execution=permission,
        )

        async with native_call(client, role="smiles", bootstrap=worker_bootstrap(fault)):
            result = await client.generate(source, count)

            permission.assert_called()

            return result

    async def test_real_requested_conformers_keep_source_identity_and_generated_hydrogens(self):
        source = b"CCl"
        batch = await self.generate(source, 3)
        metadata = json.loads(batch.provenance)

        self.assertEqual(metadata["source_sha256"], hashlib.sha256(source).hexdigest())
        self.assertEqual(3, metadata["requested_count"])
        self.assertEqual("2026.09.1", metadata["runtime"]["rdkit"])
        self.assertEqual([item.conformer_id for item in batch.conformers], [0, 1, 2])
        self.assertEqual([[2, 0], [3, 0], [4, 0]], metadata["added_hydrogen_parents"])

        for item in batch.conformers:
            request = json.loads(item.request_bytes)

            self.assertEqual("angstrom", request["coordinate_unit"])
            self.assertEqual(["C", "Cl", "H", "H", "H"], request["atoms"])
            self.assertEqual(5, len(request["coordinates"]))

    async def test_invalid_smiles_delivers_native_feedback_without_echoing_private_source(self):
        with self.assertRaises(ToolRejected) as caught:
            await self.generate(b"C(", 1)

        diagnostic = caught.exception.retained_diagnostic()

        self.assertEqual("DiagnosticError", diagnostic.error_type)
        self.assertIsNotNone(diagnostic.cause)
        self.assertEqual("InputRejected", diagnostic.cause.error_type)
        self.assertNotIn("C(", str(caught.exception))
        self.assertEqual(frozenset(), caught.exception.input_origins)

    async def test_injected_post_embedding_shortfall_keeps_actual_noncontiguous_ids(self):
        with self.assertRaises(ConformerShortfall) as caught:
            await self.generate(b"CCCC", 3, fault="shortfall")

        partial = caught.exception.partial

        self.assertEqual([item.conformer_id for item in partial.conformers], [0, 2])
        self.assertEqual(3, json.loads(partial.provenance)["requested_count"])
        self.assertTrue(all(json.loads(item.request_bytes)["coordinates"] for item in partial.conformers))

    async def test_injected_worker_failure_is_private_and_operational(self):
        with self.assertRaises(RuntimeError) as caught:
            await self.generate(b"CCl", 1, fault="crash")

        evidence = decoded_error_evidence(caught.exception)

        self.assertEqual("builtins.RuntimeError", evidence.original_type)
        self.assertEqual("PRIVATE_WORKER_FAULT", evidence.message)
        self.assertNotIsInstance(caught.exception, InputRejected)
