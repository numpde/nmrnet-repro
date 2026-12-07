"""Adversarial preparation contracts with controlled source and reader ports.

Real XYZ parsing and immutable verified Upload values are used here. The separate
Upload session fixture covers actual TLS acquisition and durable publication.
"""

import asyncio
import hashlib
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tests.fakes.job_input import facts, response
from tests.fakes.attempt_store import admission, record
from tests.fakes.uploads import UPLOAD_REF

from nmrnet_provider.input_geometry import InputRejected

from nmrnet_provider.input_preparation import (
    InputPreparation,
    InputSelectionTimeLimit,
    InputWorkerCallLimit,
    PreparationRetirementFailed,
)

from nmrnet_provider.smiles import GenerationSettings
from nmrnet_provider.xyz import prepare_xyz
from provider_core.uploads import VerifiedUpload
from provider_core.attempt_record import acknowledge_start
from provider_core.validation.upstream.nmr.v1.job_input import verify_job_input


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    async def wait_for_entry(self, task, entered):
        observation = asyncio.create_task(entered.wait())

        try:
            async with asyncio.timeout(2):
                (done, _pending) = await asyncio.wait((task, observation), return_when=asyncio.FIRST_COMPLETED)

                if task in done:
                    await task
                    self.fail("Preparation ended before entering the selected allocation")

                await observation
        finally:
            observation.cancel()
            await asyncio.gather(observation, return_exceptions=True)

    def setUp(self):
        self.source = Path("/workspace/tests/fixtures/preparation/normative/mixed_records.xyz").read_bytes()

        self.verified = VerifiedUpload(
            "job:example",
            UPLOAD_REF,
            len(self.source),
            "sha256:" + hashlib.sha256(self.source).hexdigest(),
            self.source,
        )

        self.uploads = SimpleNamespace(
            job_ref="job:example",
            inspect=AsyncMock(),
            acquire=AsyncMock(return_value=self.verified),
            recovery_failure=None,
        )

        self.transports = (SimpleNamespace(retire=AsyncMock()), SimpleNamespace(retire=AsyncMock()))
        self.readers = []
        self.instructions = verify_job_input(response(), feed=facts())

    def allocate(self, *, require_execution):
        require_execution()

        async def read(source, **options):
            self.assertIs(source, self.source)
            options.pop("source_format")
            options.pop("alternate_location")

            return prepare_xyz(source, **options)

        reader = SimpleNamespace(read=read, retire=AsyncMock())

        self.readers.append(reader)

        return reader

    # silent-defaults: allow-contract -- Ordinary preparation allows two reader calls and one second; budget and deadline cases supply different limits.
    def owner(self, script, *, reads=2, seconds=1, allocator=None):
        return InputPreparation(
            acknowledged=acknowledge_start(replace(record(), input=self.instructions.identity), admission()),
            uploads=self.uploads,
            on_source_observation=Mock(),
            source_api_transport=self.transports[0],
            source_store_transport=self.transports[1],
            allocate_reader=self.allocate if allocator is None else allocator,
            allocate_generator=AsyncMock(
                side_effect=AssertionError("Upload fixture unexpectedly allocated a generator.")
            ),
            generation_settings=GenerationSettings(17, 200, 1),
            generation_seconds=2,
            chooser=SimpleNamespace(run=script, retire=AsyncMock()),
            max_worker_calls=reads,
            seconds=seconds,
        )

    async def test_changed_instruction_identity_is_refused_before_source_or_worker_work(self) -> None:
        owner = self.owner(AsyncMock())

        self.addAsyncCleanup(owner.retire)
        changed = verify_job_input(response(b"A different input revision"), feed=facts(b"A different input revision"))

        with self.assertRaisesRegex(ValueError, "exact verified instructions"):
            await owner.prepare(changed, require_execution=lambda: None)

        self.uploads.inspect.assert_not_awaited()
        self.uploads.acquire.assert_not_awaited()
        self.assertEqual([], self.readers)
        self.assertEqual((), owner.input_diagnostics)

    def test_another_jobs_upload_workspace_is_refused_before_use(self) -> None:
        self.uploads.job_ref = "job:other"

        with self.assertRaisesRegex(ValueError, "this Job's Uploads"):
            self.owner(AsyncMock())

        self.uploads.inspect.assert_not_awaited()
        self.uploads.acquire.assert_not_awaited()
        self.assertEqual([], self.readers)

    async def test_selection_correction_reuses_exact_verified_bytes_and_retires_before_replacement(self):
        async def choose(_instructions, capability):
            await capability.inspect()

            with self.assertRaises(InputRejected):
                await capability.prepare_upload(
                    UPLOAD_REF,
                    source_format="xyz",
                    source_unit="angstrom",
                    selection=(99,)
                )

            self.readers[0].retire.assert_awaited_once()
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(2, 1))

        owner = self.owner(choose)
        prepared = await owner.prepare(self.instructions, require_execution=lambda: None)

        self.assertEqual([geometry.source_record_number for geometry in prepared.geometries], [2, 1])
        self.uploads.acquire.assert_awaited_once_with(UPLOAD_REF)
        self.assertEqual(2, len(self.readers))
        await owner.retire()

    async def test_success_freezes_input_and_forbids_further_source_operations(self):
        async def choose(_instructions, capability):
            await capability.inspect()
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(2, 1))

            with self.assertRaisesRegex(ValueError, "not active"):
                await capability.inspect()

            with self.assertRaisesRegex(ValueError, "not active"):
                await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

        owner = self.owner(choose)
        prepared = await owner.prepare(self.instructions, require_execution=lambda: None)

        self.assertEqual(2, len(prepared.geometries))
        self.assertEqual(1, len(self.readers))

        with self.assertRaises(ValueError):
            await owner.prepare(self.instructions, require_execution=lambda: None)

        await owner.retire()

    async def test_invalid_options_and_exhausted_read_budget_never_acquire_another_source(self):
        async def choose(_instructions, capability):
            with self.assertRaises(InputRejected):
                await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="guessed", selection=(1,))

            self.uploads.acquire.assert_not_awaited()

            with self.assertRaises(InputRejected):
                await capability.prepare_upload(
                    UPLOAD_REF,
                    source_format="xyz",
                    source_unit="angstrom",
                    selection=(99,)
                )

            with self.assertRaises(InputWorkerCallLimit) as caught:
                await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(2,))

            self.assertEqual((caught.exception.maximum_calls, caught.exception.calls_started), (1, 1))

        owner = self.owner(choose, reads=1)

        with self.assertRaisesRegex(ValueError, "select"):
            await owner.prepare(self.instructions, require_execution=lambda: None)

        self.uploads.acquire.assert_awaited_once()
        self.assertEqual(1, len(self.readers))
        await owner.retire()

    async def test_acquisition_failure_does_not_consume_a_parse_attempt(self):
        self.uploads.acquire.side_effect = (RuntimeError("controlled acquisition failure"), self.verified)

        async def choose(_instructions, capability):
            with self.assertRaisesRegex(RuntimeError, "acquisition"):
                await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(2,))

        owner = self.owner(choose, reads=1)
        prepared = await owner.prepare(self.instructions, require_execution=lambda: None)

        self.assertEqual(2, prepared.geometries[0].source_record_number)
        self.assertEqual(1, len(self.readers))
        await owner.retire()

    async def test_read_rejection_and_failed_cleanup_keep_both_private_causes(self):
        rejection = InputRejected(
            "Cannot read selected geometry: its atom block is incomplete.",
            diagnostic="private native evidence"
        )

        cleanup = OSError("private host evidence")

        def allocate(*, require_execution):
            reader = self.allocate(require_execution=require_execution)
            reader.read = AsyncMock(side_effect=rejection)
            reader.retire.side_effect = cleanup

            return reader

        async def choose(_instructions, capability):
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

        owner = self.owner(choose, allocator=allocate)

        with self.assertRaises(PreparationRetirementFailed) as caught:
            await owner.prepare(self.instructions, require_execution=lambda: None)

        self.assertIs(caught.exception.operation_failure, rejection)
        self.assertIs(caught.exception.cause, rejection)
        self.assertEqual("private native evidence", caught.exception.operation_failure.diagnostic)
        self.assertIs(caught.exception.failures[0][1], cleanup)
        self.assertNotIn(rejection.diagnostic, str(caught.exception))
        self.assertNotIn(str(cleanup), str(caught.exception))
        self.readers[0].retire.side_effect = None

        await owner.retire()

    async def test_uncertain_reader_retirement_blocks_replacement_and_preserves_owner(self):
        original_allocate = self.allocate
        failure = OSError("private exact-allocation cleanup evidence")

        def allocate(*, require_execution):
            reader = original_allocate(require_execution=require_execution)
            reader.retire.side_effect = failure

            return reader

        async def choose(_instructions, capability):
            with self.assertRaises(OSError) as caught:
                await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

            self.assertIs(caught.exception, failure)

            with self.assertRaisesRegex(RuntimeError, "retirement"):
                await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(2,))

        owner = self.owner(choose, allocator=allocate)

        with self.assertRaisesRegex(ValueError, "select"):
            await owner.prepare(self.instructions, require_execution=lambda: None)

        with self.assertRaises(PreparationRetirementFailed):
            await owner.retire()

        for transport in self.transports:
            transport.retire.assert_awaited_once()

        self.assertEqual(1, len(self.readers))
        self.readers[0].retire.side_effect = None

        await owner.retire()

    async def test_preparation_timeout_keeps_source_cleanup_owned(self):
        async def choose(_instructions, capability):
            await capability.inspect()
            await asyncio.Future()

        owner = self.owner(choose, seconds=0.02)

        with self.assertRaises(InputSelectionTimeLimit):
            await owner.prepare(self.instructions, require_execution=lambda: None)

        await owner.retire()

        for transport in self.transports:
            transport.retire.assert_awaited_once()

    async def test_both_source_cleanup_failures_are_retained_with_their_owners(self):
        (first, second) = (OSError("API closure canary"), OSError("store closure canary"))
        self.transports[0].retire.side_effect = first
        self.transports[1].retire.side_effect = second
        owner = self.owner(AsyncMock())

        with self.assertRaises(PreparationRetirementFailed) as caught:
            await owner.retire()

        self.assertEqual(
            caught.exception.failures,
            (("source_api_retirement", first), ("source_store_retirement", second))
        )

        for transport in self.transports:
            transport.retire.assert_awaited_once()
            transport.retire.side_effect = None

        await owner.retire()

    async def test_cleanup_cancellation_retains_the_original_reader_rejection(self):
        rejection = InputRejected("Cannot read selected record: missing atoms.", diagnostic="private reader canary")
        cancelled = asyncio.CancelledError()

        def allocate(*, require_execution):
            reader = self.allocate(require_execution=require_execution)
            reader.read = AsyncMock(side_effect=rejection)
            reader.retire.side_effect = cancelled

            return reader

        async def choose(_instructions, capability):
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

        owner = self.owner(choose, allocator=allocate)

        with self.assertRaises(asyncio.CancelledError) as caught:
            await owner.prepare(self.instructions, require_execution=lambda: None)

        self.assertIs(caught.exception, cancelled)
        self.assertIs(caught.exception.__cause__.operation_failure, rejection)
        self.readers[0].retire.side_effect = None

        await owner.retire()

    async def test_client_is_owned_before_its_first_read_await_and_retired_on_cancellation(self):
        (entered, release) = (asyncio.Event(), asyncio.Event())

        async def read(*_args, **_options):
            entered.set()
            await release.wait()

        def allocate(*, require_execution):
            reader = self.allocate(require_execution=require_execution)
            reader.read = AsyncMock(side_effect=read)

            return reader

        async def choose(_instructions, capability):
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

        owner = self.owner(choose, allocator=allocate)
        task = asyncio.create_task(owner.prepare(self.instructions, require_execution=lambda: None))

        await self.wait_for_entry(task, entered)
        self.assertIs(owner._input_worker, self.readers[0])
        task.cancel()
        release.set()

        with self.assertRaises(asyncio.CancelledError):
            await task

        self.readers[0].retire.assert_awaited_once()
        self.readers[0].read.assert_awaited_once()
        await owner.retire()

    async def test_retirement_settles_acquisition_before_closing_its_transports(self):
        (entered, release, settled) = (asyncio.Event(), asyncio.Event(), asyncio.Event())
        later_exchange = AsyncMock()

        async def acquire(_reference):
            entered.set()

            try:
                await release.wait()
                await later_exchange()

                return self.verified
            finally:
                settled.set()

        async def transport_retire():
            self.assertTrue(
                settled.is_set(),
                msg="Source transports closed while acquisition could start another exchange"
            )

        self.uploads.acquire.side_effect = acquire

        for transport in self.transports:
            transport.retire.side_effect = transport_retire

        async def choose(_instructions, capability):
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

        owner = self.owner(choose)
        preparing = asyncio.create_task(owner.prepare(self.instructions, require_execution=lambda: None))

        await self.wait_for_entry(preparing, entered)
        await owner.retire()
        release.set()

        with self.assertRaises(asyncio.CancelledError):
            await preparing

        later_exchange.assert_not_awaited()
        self.assertEqual([], self.readers)

        with self.assertRaisesRegex(ValueError, "retiring"):
            await owner.inspect()
