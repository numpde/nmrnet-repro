"""Known generation failures terminate the Job without admitting partial science."""

import asyncio
import hashlib
import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock

from tests.fakes.execution import unexpected_condition
from tests.integration.nmrnet.smiles_ports import SessionPorts

from nmrnet_provider.input_preparation import PreparationRetirementFailed
from nmrnet_provider.session import FailureCode
from nmrnet_provider.smiles import ConformerShortfall
from nmrnet_provider.smiles_protocol import ConformerOutputLimit
from provider_core.analysis import AnalysisFailure


def output_limit(batch):
    """Author the compact port failure; real frame-limit tests live separately."""
    reply = {
        "kind": "conformer_output_limit",
        "allocation": "PRIVATE_ALLOCATION",
        "coordinates_available": False,
        "provenance_utf8": batch.provenance.decode(),
        "diagnostic": batch.diagnostic,
        "conformers": [
            {
                "conformer_id": item.conformer_id,
                "request_sha256": hashlib.sha256(item.request_bytes).hexdigest(),
                "request_byte_length": len(item.request_bytes),
                "stereochemistry_sha256": hashlib.sha256(item.stereochemistry).hexdigest(),
                "stereochemistry_byte_length": len(item.stereochemistry),
            }
            for item in batch.conformers
        ],
    }
    return ConformerOutputLimit(reply, 2)


class SmilesFailureTests(unittest.IsolatedAsyncioTestCase):
    async def run_failure(self, ports, failure):
        self.addAsyncCleanup(ports.session.retire)
        ports.generator.generate.side_effect = failure
        outcome = await ports.session.prepare(
            ports.acknowledged, ports.instructions, report_condition=unexpected_condition
        )
        self.assertIsInstance(outcome, AnalysisFailure)
        self.assertNotIn("PRIVATE", outcome.message)
        self.assertIn("fewer conformers", outcome.message)
        self.assertEqual([], ports.worker.events)
        self.assertFalse(ports.host.confirmed)
        ports.generator.retire.assert_awaited_once()
        with self.assertRaises(ValueError):
            await ports.session.execute(object(), report_condition=unexpected_condition)
        with self.assertRaises(ValueError):
            await ports.session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)

        return (outcome, json.loads(outcome.evidence.content)["generation_failure"])

    async def test_oversized_request_returns_bounded_guidance_without_allocating_a_worker(self):
        ports = SessionPorts()

        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl", requested_count=10**1200)

        session = ports.make_session(ports.owner(choose))
        self.addAsyncCleanup(session.retire)
        outcome = await session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)
        self.assertIs(outcome.code, FailureCode.INVALID_INPUT)
        self.assertIn("at most 16 per Job", outcome.message)
        self.assertLess(len(outcome.message), 1024)
        ports.allocate_generator.assert_not_called()
        self.assertEqual([], ports.worker.events)

    async def test_shortfall_preserves_ordered_identities_without_coordinates(self):
        ports = SessionPorts()
        partial = replace(ports.batch, conformers=ports.batch.conformers[:1])
        (outcome, generation) = await self.run_failure(ports, ConformerShortfall(partial))
        self.assertIs(outcome.code, FailureCode.CONFORMER_SHORTFALL)
        self.assertIn("1 of 2", outcome.message)
        self.assertEqual(ports.batch.diagnostic, generation["diagnostic"])
        [record] = generation["conformers"]
        self.assertEqual(2, record["conformer_id"])
        self.assertEqual(hashlib.sha256(partial.conformers[0].request_bytes).hexdigest(), record["request_sha256"])
        self.assertNotIn("request_utf8", record)

    async def test_output_limit_preserves_original_compact_diagnostic(self):
        ports = SessionPorts()
        failure = output_limit(ports.batch)
        (outcome, generation) = await self.run_failure(ports, failure)
        self.assertIs(outcome.code, FailureCode.RESULT_SIZE_LIMIT)
        self.assertEqual(json.loads(failure.diagnostic), generation)

    async def test_zero_conformers_report_no_fabricated_identities(self):
        ports = SessionPorts()
        failure = ConformerShortfall(replace(ports.batch, conformers=()))
        (outcome, generation) = await self.run_failure(ports, failure)
        self.assertIs(outcome.code, FailureCode.CONFORMER_SHORTFALL)
        self.assertIn("0 of 2", outcome.message)
        self.assertEqual([], generation["conformers"])

    async def test_large_partial_diagnostic_is_bounded_with_explicit_omission(self):
        ports = SessionPorts()
        partial = replace(ports.batch, conformers=ports.batch.conformers[:1], diagnostic="PRIVATE" * 40000)
        (_, generation) = await self.run_failure(ports, ConformerShortfall(partial))
        self.assertIn("diagnostic truncated", generation["diagnostic"])

    async def test_unconfirmed_retirement_keeps_operational_cleanup_wrapper_and_original_shortfall(self):
        ports = SessionPorts()
        self.addAsyncCleanup(ports.session.retire)
        failure = ConformerShortfall(replace(ports.batch, conformers=ports.batch.conformers[:1]))
        ports.generator.generate.side_effect = failure
        cleanup = OSError("PRIVATE_CLEANUP")
        ports.generator.retire.side_effect = cleanup
        try:
            with self.assertRaises(PreparationRetirementFailed) as caught:
                await ports.session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)
            self.assertIs(caught.exception.operation_failure, failure)
            self.assertIs(caught.exception.failures[0][1], cleanup)
            self.assertEqual([], ports.worker.events)
        finally:
            ports.generator.retire.side_effect = None

    async def test_generation_failure_after_retirement_still_propagates_original_failure(self):
        ports = SessionPorts()
        entered, release = asyncio.Event(), asyncio.Event()
        failure = ConformerShortfall(replace(ports.batch, conformers=ports.batch.conformers[:1]))

        async def late(_instructions, *, require_execution):
            require_execution()
            entered.set()
            await release.wait()
            raise failure

        preparation = AsyncMock()
        preparation.prepare.side_effect = late
        ports.session = ports.make_session(preparation)
        self.addAsyncCleanup(ports.session.retire)
        task = asyncio.create_task(
            ports.session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            await ports.session.retire()
        finally:
            release.set()
        with self.assertRaises(ConformerShortfall) as caught:
            await asyncio.wait_for(task, timeout=1)
        self.assertIs(caught.exception, failure)
        self.assertEqual([], ports.worker.events)
        self.assertFalse(ports.host.confirmed)
