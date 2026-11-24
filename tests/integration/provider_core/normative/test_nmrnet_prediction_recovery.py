"""NMRNet delegates recovery without repeating preparation or result assembly."""

import unittest
from unittest.mock import AsyncMock

from tests.fakes.execution import unexpected_condition
from tests.integration.nmrnet.smiles_ports import SessionPorts


class PredictionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_execution_passes_one_frozen_batch_and_job_permission_to_the_sdk(self):
        ports = SessionPorts()
        session = ports.session
        prepared = await session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)
        prediction = session._prediction
        original = prediction.__call__
        call = AsyncMock(side_effect=original)
        session._prediction = call
        await session.execute(prepared, report_condition=unexpected_condition)
        call.assert_awaited_once()
        arguments = call.await_args.kwargs
        self.assertEqual(ports.worker.requests, arguments["scientific_input"].requests)
        self.assertEqual(unexpected_condition.require_execution, arguments["require_execution"])
        session._prediction = prediction
        await session.retire()
