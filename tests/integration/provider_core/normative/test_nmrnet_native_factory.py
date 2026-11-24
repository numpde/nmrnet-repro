"""Successful controller and source handoffs leave no factory-owned history."""

import asyncio
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.fakes.attempt_store import record
from tests.integration.nmrnet.retirement_ports import retire_worker_channel

from nmrnet_provider.native_factory import NativeAttemptFactory, NativePolicy
from nmrnet_provider.smiles import GenerationSettings
from provider_core.controller import LiveStartPolicy
from provider_core.execution import ConditionRecovery, ObservationRecovery
from provider_core.ownership import AttemptClaims


class NativeFactoryTransferTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_factory_releases_two_attempts_and_both_source_roles_on_transfer(self):
        settings = GenerationSettings(17, 80, 1)
        config = SimpleNamespace(
            scientific_max_retries=0, preparation=SimpleNamespace(generation_settings=settings, generation_seconds=2)
        )
        factory = NativeAttemptFactory(
            admission_stopping=asyncio.Event(),
            config=config,
            prose_services=(),
            claims=AttemptClaims.live(),
            execution_identity={"prediction_declaration_sha256": "d" * 64},
            selected_artifacts={},
            policy=NativePolicy(allocation_seconds=1, prediction_seconds=2, source_seconds=1),
            observation_recovery=ObservationRecovery(1, 1, Mock(), Mock()),
            condition_recovery=ConditionRecovery(1, 1, Mock(), Mock()),
            start_policy=LiveStartPolicy(1, Mock(), Mock()),
            on_operator_notice=Mock(),
            on_unconfirmed_phase_progress=Mock(),
            on_delivery_retry=Mock(),
        )
        ports = []
        stopping_events = []

        async def opened(role, *, job_ref):
            self.assertIsNone(job_ref)
            self.assertIn(role, ("reader", "smiles"))
            worker = Mock(close=Mock(), wait_closed=AsyncMock())
            allocation = Mock(role=role, runtime={}, retire=AsyncMock(), settle=AsyncMock())
            allocation.retirement = allocation
            allocation.retire_channel = partial(retire_worker_channel, native_retirement=allocation)
            factory.allocations.append(allocation)
            factory.clients[allocation] = worker
            ports.append((worker, allocation))
            return worker, allocation

        async def assembled(**arguments):
            self.assertIs(arguments["prose_services"], factory.prose_services)
            self.assertIs(arguments["start_policy"], factory.start_policy)
            self.assertIs(arguments["claims"], factory.claims)
            self.assertIs(arguments["stopping"], stopping)
            self.assertIs(arguments["on_delivery_retry"], factory.on_delivery_retry)
            self.assertIs(arguments["condition_recovery"], factory.condition_recovery)
            self.assertEqual(factory.open_prediction, arguments["open_prediction"])
            self.assertIs(arguments["on_unconfirmed_phase_progress"], factory.on_unconfirmed_phase_progress)
            self.assertNotIn("api", arguments)
            self.assertNotIn("store", arguments)
            self.assertNotIn("setup_owner", arguments)
            self.assertNotIn("worker", arguments)
            self.assertNotIn("retirement", arguments)
            self.assertNotIn("runtime_expectations", arguments)
            return SimpleNamespace(prediction=arguments["open_prediction"]())

        with (
            patch.object(factory, "_open_role", side_effect=opened),
            patch("nmrnet_provider.native_factory.assemble_attempt", side_effect=assembled),
        ):
            for _attempt in range(2):
                config.scientific_max_retries = _attempt
                stopping = asyncio.Event()
                stopping_events.append(stopping)
                controller = await factory(record(), stopping=stopping)
                self.assertTrue(factory.shutdown_ready)
                self.assertEqual([], factory.allocations)
                self.assertEqual({}, factory.clients)
                self.assertIsNone(controller.prediction.host)
                self.assertFalse(controller.prediction.closed)
                self.assertEqual(1 + _attempt, controller.prediction.settings.error_policy.max_attempts)
                self.assertEqual(bool(_attempt), controller.prediction.settings.error_policy.retry_scientific_failures)
                self.assertEqual(2 * (1 + _attempt), controller.prediction.settings.error_policy.total_seconds)
                self.assertEqual(2, controller.prediction.settings.operation_policy.execution_stop_request_seconds)
                self.assertEqual(10, controller.prediction.settings.operation_policy.execution_stop_grace_seconds)
                self.assertEqual(1, controller.prediction.settings.host["initialization_seconds"])
                self.assertEqual(1, controller.prediction.settings.host["retirement_seconds"])
                self.assertEqual(2 * 1024 * 1024, controller.prediction.settings.host["input_bytes"])
                self.assertEqual(2 * 1024 * 1024, controller.prediction.settings.host["result_bytes"])
                self.assertEqual("d" * 64, controller.prediction.startup["expected_declaration_sha256"])
                await controller.prediction.close()
                reader, reader_retirement = await factory.allocate_reader()
                self.assertEqual([], factory.allocations)
                self.assertEqual({}, factory.clients)
                generator, generator_retirement = await factory.allocate_generator(settings=settings, operation_seconds=2)
                self.assertEqual([], factory.allocations)
                self.assertEqual({}, factory.clients)
                self.assertIs(reader, ports[-2][0])
                self.assertIs(generator, ports[-1][0])
                for owner in (reader_retirement, generator_retirement):
                    owner.retire.assert_not_awaited()
                    await owner.retire()
        self.assertEqual(4, len(ports))
        stopping_events[0].set()
        self.assertFalse(stopping_events[1].is_set())
