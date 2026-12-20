"""Invalid input, generation failure and uncertain cleanup cannot yield a candidate."""

import asyncio
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock

from tests.fakes.uploads import UPLOAD_REF
from tests.integration.nmrnet.smiles_ports import InputPorts

from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.input_preparation import InputWorkerCallLimit, PreparationRetirementFailed, WorkLimitExceededError
from nmrnet_provider.smiles import ConformerShortfall


class SmilesPreparationRejectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ports = InputPorts()

    async def test_invalid_received_smiles_allocates_no_generator(self):
        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl PRIVATE invalid", requested_count=2)

        owner = self.ports.owner(choose)
        with self.assertRaises(InputRejected):
            await owner.prepare(self.ports.instructions, require_execution=lambda: None)
        self.ports.allocate_generator.assert_not_called()
        await owner.retire()

    async def test_rejected_upload_and_generation_share_the_work_limit(self):
        self.ports.reader.read.side_effect = InputRejected("Cannot read selected records.")

        async def choose(_instructions, capability):
            with self.assertRaises(InputRejected):
                await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))
            with self.assertRaises(InputWorkerCallLimit) as caught:
                await capability.prepare_smiles(smiles="CCl", requested_count=2)
            self.assertEqual((caught.exception.maximum_calls, caught.exception.calls_started), (1, 1))

        owner = self.ports.owner(choose, max_worker_calls=1)
        with self.assertRaisesRegex(ValueError, "select"):
            await owner.prepare(self.ports.instructions, require_execution=lambda: None)
        self.ports.allocate_generator.assert_not_called()
        await owner.retire()

    async def test_shortfall_retains_typed_failure_and_confirms_retirement_without_submission(self):
        partial = replace(self.ports.batch, conformers=self.ports.batch.conformers[:1])
        failure = ConformerShortfall(partial)
        self.ports.generator.generate.side_effect = failure

        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl", requested_count=2)

        owner = self.ports.owner(choose)
        with self.assertRaises(ConformerShortfall) as caught:
            await owner.prepare(self.ports.instructions, require_execution=lambda: None)
        self.assertIs(caught.exception, failure)
        self.ports.generator.retire.assert_awaited_once()
        await owner.retire()

    async def test_generation_and_cleanup_failure_preserve_both_private_causes(self):
        failure = InputRejected("Cannot generate conformers: invalid selected molecular graph.", diagnostic="PRIVATE_PARSE")
        cleanup = OSError("PRIVATE_HOST_RETIREMENT")
        self.ports.generator.generate.side_effect = failure
        self.ports.generator.retire.side_effect = cleanup

        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl", requested_count=2)

        owner = self.ports.owner(choose)
        with self.assertRaises(PreparationRetirementFailed) as caught:
            await owner.prepare(self.ports.instructions, require_execution=lambda: None)
        self.assertIs(caught.exception.operation_failure, failure)
        self.assertIs(caught.exception.failures[0][1], cleanup)
        self.assertNotIn("PRIVATE_", str(caught.exception))
        self.ports.generator.retire.side_effect = None
        await owner.retire()

    async def test_unconfirmed_worker_retirement_precedes_malformed_choices_on_every_route(self):
        cleanup = OSError("PRIVATE_HOST_RETIREMENT")
        self.ports.generator.retire.side_effect = cleanup

        async def choose(_instructions, capability):
            with self.assertRaises(OSError) as caught:
                await capability.prepare_smiles(smiles="CCl", requested_count=2)
            self.assertIs(caught.exception, cleanup)
            with self.assertRaisesRegex(RuntimeError, "retirement"):
                await capability.prepare_smiles(smiles="", requested_count=2)
            with self.assertRaisesRegex(RuntimeError, "retirement"):
                await capability.prepare_upload(UPLOAD_REF, source_format="unsupported", source_unit="angstrom", selection=(1,))

        owner = self.ports.owner(choose)
        with self.assertRaisesRegex(ValueError, "select"):
            await owner.prepare(self.ports.instructions, require_execution=lambda: None)
        self.ports.allocate_generator.assert_called_once()
        self.ports.allocate_reader.assert_not_called()
        self.ports.uploads.acquire.assert_not_awaited()
        self.ports.generator.retire.side_effect = None
        await owner.retire()


    async def test_cancellation_after_generation_starts_retires_without_a_candidate(self):
        entered = asyncio.Event()

        async def generate(_source, _count):
            entered.set()
            await asyncio.Future()

        self.ports.generator.generate.side_effect = generate

        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl", requested_count=2)

        owner = self.ports.owner(choose)
        task = asyncio.create_task(owner.prepare(self.ports.instructions, require_execution=lambda: None))
        await asyncio.wait_for(entered.wait(), timeout=1)
        self.ports.allocate_generator.assert_called_once()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.ports.generator.retire.assert_awaited_once()
        with self.assertRaisesRegex(ValueError, "not active"):
            await owner.inspect()
        await owner.retire()

    async def test_excessive_count_cannot_start_workers_or_downloads(self):
        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl", requested_count=17)

        async def upload(_instructions, capability):
            await capability.prepare_upload(
                UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=tuple(range(1, 18))
            )

        for select in (choose, upload):
            owner = self.ports.owner(select)
            with self.assertRaisesRegex(WorkLimitExceededError, "17 geometries.*16 per Job"):
                await owner.prepare(self.ports.instructions, require_execution=lambda: None)
            await owner.retire()

        self.ports.allocate_generator.assert_not_called()
        self.ports.allocate_reader.assert_not_called()
        self.ports.uploads.acquire.assert_not_awaited()

    async def test_all_records_are_counted_after_reading_without_silent_truncation(self):
        self.ports.reader.read.return_value *= 17

        async def choose(_instructions, capability):
            await capability.prepare_upload(
                UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection="all"
            )

        owner = self.ports.owner(choose)
        self.addAsyncCleanup(owner.retire)
        with self.assertRaisesRegex(WorkLimitExceededError, "17 geometries.*16 per Job"):
            await owner.prepare(self.ports.instructions, require_execution=lambda: None)
        self.ports.reader.retire.assert_awaited_once()
