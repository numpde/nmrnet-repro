"""Current source clients retain SDK processes and distinguish source refusals.

The table/XYZ readers are real; the operational-failure case injects only the
native reader exception. No molecular model or external interpreter runs here.
"""

import json
import sys
import unittest
from unittest.mock import Mock

from tests.fakes.runner import RunningSupervisor
from tests.fakes.uploads import UPLOAD_REF
from tests.integration.nmrnet.smiles_ports import InputPorts

from nmrnet_provider.geometry_client import GeometryClient
from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.source_call import NativePolicy
from provider_core.process_wire import decoded_error_evidence


class SourceCallTests(unittest.IsolatedAsyncioTestCase):
    def runner(self, *, fail_read=False):
        bootstrap = "from provider_core.process_worker import main\n"
        if fail_read:
            bootstrap += (
                "from unittest.mock import patch\n"
                "with patch('nmrnet_provider.source_contribution.read_records', side_effect=OSError(5, 'private native read failure')):\n"
                "    main()\n"
            )
        else:
            bootstrap += "main()\n"
        runner = RunningSupervisor(role="reader", worker_argv=(sys.executable, "-c", bootstrap))
        self.addCleanup(runner.close)
        return runner

    def client(self, runner):
        permission = Mock()
        client = GeometryClient(policy=NativePolicy(5, 5, 5), require_execution=permission)
        # These are fixture-owned SDK endpoints, replacing only deployment paths.
        client.runner = {
            **client.runner,
            "socket": str(runner.socket_path),
            "lease_file": str(runner.endpoint / ".owner-session.lock"),
        }
        self.addAsyncCleanup(client.retire)
        return client, permission

    async def test_two_one_use_calls_keep_exact_atom_order_and_retire_before_replacement(self):
        runner = self.runner()
        for source, coordinates in ((b"H 0 0 0\nC 1.09 0 0\n", [1.09, 0, 0]), (b"C 0 0 0\nH 0 1.09 0\n", [0, 1.09, 0])):
            client, permission = self.client(runner)
            (geometry,) = await client.read(source, source_format="table", source_unit="angstrom", selection=None)
            packet = json.loads(geometry.request_bytes)
            self.assertEqual(packet["atoms"], [row.split()[0].decode() for row in source.splitlines()])
            self.assertEqual(packet["coordinates"][1], coordinates)
            self.assertEqual((1, 2), geometry.source_positions)
            self.assertGreaterEqual(permission.call_count, 1)
            await client.retire()
            self.assertTrue(client.call.host.retired)
            self.assertEqual([], list(runner.scratch.iterdir()))
        self.assertNotIn("rdkit", sys.modules)
        self.assertNotIn("torch", sys.modules)

    async def test_expected_source_rejection_is_correctable_after_sdk_retirement(self):
        runner = self.runner()
        client, _permission = self.client(runner)
        with self.assertRaises(InputRejected):
            await client.read(b"invalid private geometry", source_format="table", source_unit="angstrom", selection=None)
        await client.retire()
        self.assertTrue(client.call.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_native_operational_failure_is_not_model_feedback_or_scientific_submission(self):
        runner = self.runner(fail_read=True)
        client, _permission = self.client(runner)
        ports = InputPorts()

        async def choose(_instructions, capability):
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

        owner = ports.owner(choose, allocate_reader=Mock(return_value=client))
        self.addAsyncCleanup(owner.retire)
        with self.assertRaises(OSError) as caught:
            await owner.prepare(ports.instructions, require_execution=lambda: None)
        remote = decoded_error_evidence(caught.exception)
        self.assertEqual("builtins.OSError", remote.original_type)
        self.assertEqual("[Errno 5] private native read failure", remote.message)
        self.assertIsNone(owner._candidate)
        self.assertNotIsInstance(caught.exception, InputRejected)
        ports.allocate_generator.assert_not_called()
        self.assertTrue(client.call.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))
