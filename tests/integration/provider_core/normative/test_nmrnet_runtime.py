"""Actual configured assembly joins signed discovery to each interpreted route."""

import asyncio
import hashlib
import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from tests.fakes.attempts import start_response
from tests.fakes.execution import unexpected_condition
from tests.fakes.job_input import facts, response
from tests.fakes.uploads import UPLOAD_REF, member
from tests.integration.nmrnet.interpreter_ports import UploadPorts, tool_reply
from tests.integration.nmrnet.pasted_ports import PastedPorts
from tests.integration.nmrnet.runtime_ports import RuntimePeers
from tests.integration.nmrnet.smiles_ports import SessionPorts
from tests.integration.nmrnet.test_nmrnet_session import HostOwner, ScientificWorker

from nmrnet_provider.process_reports import failure_evidence
from nmrnet_provider.runtime import assemble_attempt
from nmrnet_provider.smiles import ConformerShortfall
from nmrnet_provider.smiles_protocol import ConformerOutputLimit, conformer_evidence
from nmrnet_provider.worker_client import ModelCallFailed, WorkerExchangeTimedOut, WorkerResultRejected
from provider_core.attempt_record import AcknowledgedAttempt
from provider_core.controller import ControllerFailed, StartDeferred
from provider_core.execution import ExecutionFailed
from provider_core.validation.upstream.nmr.v1.job_input import verify_job_input
from provider_core.producer_checkpoint import DeliveryAcceptedCheckpoint
from provider_core.uploads import UploadInputRejected


class ConfiguredRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_generation_capacity_failures_retain_original_cause_without_prediction_or_terminal_report(self):
        for failure_kind in ("shortfall", "output_limit"):
            with self.subTest(failure_kind=failure_kind):
                ports = SessionPorts()
                original = (
                    ConformerShortfall(replace(ports.batch, conformers=ports.batch.conformers[:1]))
                    if failure_kind == "shortfall"
                    else ConformerOutputLimit(
                        {
                            "kind": "conformer_output_limit",
                            "allocation": "PRIVATE_ALLOCATION",
                            "coordinates_available": False,
                            **conformer_evidence(ports.batch),
                        },
                        requested_count=2,
                    )
                )
                ports.generator.generate.side_effect = original
                async with RuntimePeers(ports, "smiles") as fixture:
                    pending = await fixture.discover()
                    controller = await assemble_attempt(**fixture.arguments(pending))
                    fixture.stack.push_async_callback(fixture.settle_controller, controller)
                    with self.assertRaises(ControllerFailed) as caught:
                        await controller.run(pending)
                    self.assertIs(caught.exception, controller.last_failure)
                    self.assertIs(type(caught.exception.cause), ExecutionFailed)
                    self.assertIs(caught.exception.cause.cause, original)
                    self.assertTrue(controller.shutdown_ready)
                    self.assertTrue(fixture.claims.owns_job(pending.scope, pending.input.job_ref))
                    self.assertTrue(ports.generator_host.confirmed)
                    ports.generator.generate.assert_awaited_once()
                    ports.generator.close.assert_called_once()
                    ports.generator.wait_closed.assert_awaited_once()
                    fixture.allocate_prediction.assert_not_awaited()
                    ports.allocate_reader.assert_not_awaited()
                    self.assertEqual([], ports.worker.events)
                    self.assertEqual(1, len(fixture.model_peer.requests))
                    requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
                    self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))

    async def test_malformed_prediction_reply_retains_attempt_and_original_evidence(self):
        ports = SessionPorts()
        rejected = WorkerResultRejected({"kind": "result", "result": "PRIVATE_INCOMPLETE"})
        ports.worker.execute = AsyncMock(side_effect=rejected)
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            (failure,) = await asyncio.gather(controller.run(pending), return_exceptions=True)
            self.assertIs(controller.require_held_failure(pending, failure), failure)
            self.assertIs(failure.cause.cause.__cause__, rejected)
            self.assertTrue(ports.host.confirmed)
            self.assertTrue(fixture.claims.owns_job(pending.scope, pending.input.job_ref))
            ports.worker.execute.assert_awaited_once()
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))

    async def test_post_send_prediction_timeout_retains_attempt_without_retry(self):
        ports = SessionPorts()
        timed_out = WorkerExchangeTimedOut("Prediction response was not confirmed.", send_started=True)
        ports.worker.execute = AsyncMock(side_effect=timed_out)
        async with RuntimePeers(ports, "smiles") as fixture:
            fixture.config = replace(fixture.config, scientific_max_retries=1)
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            (failure,) = await asyncio.gather(controller.run(pending), return_exceptions=True)
            self.assertIs(controller.require_held_failure(pending, failure), failure)
            self.assertIs(failure.cause.cause.__cause__, timed_out)
            self.assertTrue(ports.host.confirmed)
            ports.worker.execute.assert_awaited_once()
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))

    async def test_retry_timeout_retains_first_failure_and_does_not_run_again(self):
        ports = SessionPorts()
        first = ModelCallFailed("PRIVATE_FIRST_MODEL_FAILURE")
        ports.worker.execute = AsyncMock(side_effect=first)
        replacement = ScientificWorker(ports.worker.artifacts, ports.worker.runtime)
        replacement_host = HostOwner()

        async def timed_out(_handle):
            try:
                async with asyncio.timeout(0.001):
                    await asyncio.Event().wait()
            except TimeoutError as cause:
                raise WorkerExchangeTimedOut("Prediction response was not confirmed.", send_started=True) from cause

        replacement.execute = AsyncMock(side_effect=timed_out)

        async def allocate():
            if not ports.host.confirmed:
                return ports.worker, ports.host, ports.worker.runtime
            return replacement, replacement_host, replacement.runtime

        async with RuntimePeers(ports, "smiles") as fixture:
            fixture.config = replace(fixture.config, scientific_max_retries=1)
            fixture.allocate_prediction.side_effect = allocate
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            (failure,) = await asyncio.gather(controller.run(pending), return_exceptions=True)
            self.assertIs(controller.require_held_failure(pending, failure), failure)
            evidence = json.dumps(failure_evidence(failure, secrets=()))
            self.assertIn("ModelCallFailed", evidence)
            self.assertIn("WorkerExchangeTimedOut", evidence)
            self.assertTrue(replacement_host.confirmed)
            self.assertEqual(2, fixture.allocate_prediction.await_count)
            replacement.execute.assert_awaited_once()

    async def test_controller_stop_during_generation_blocks_prediction_allocation(self):
        ports = SessionPorts()
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_generation(*_arguments):
            entered.set()
            await release.wait()
            return ports.batch

        ports.generator.generate = AsyncMock(side_effect=held_generation)
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            task = asyncio.create_task(controller.run(pending))
            await asyncio.wait_for(entered.wait(), 3)
            controller.request_stop()
            release.set()
            (failure,) = await asyncio.gather(task, return_exceptions=True)
            self.assertIsInstance(failure, BaseException)
            self.assertTrue(ports.generator_host.confirmed)
            fixture.allocate_prediction.assert_not_awaited()
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))

    async def test_controller_stop_during_generator_allocation_blocks_generation(self):
        ports = SessionPorts()
        entered, release = asyncio.Event(), asyncio.Event()
        allocate = ports.allocate_generator

        async def held_allocation(**settings):
            entered.set()
            await release.wait()
            return await allocate(**settings)

        async def unexpected_generation(*_arguments):
            raise RuntimeError("generation began after the stop request")

        ports.generator.generate = AsyncMock(side_effect=unexpected_generation)
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**(fixture.arguments(pending) | {"allocate_generator": held_allocation}))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            task = asyncio.create_task(controller.run(pending))
            await asyncio.wait_for(entered.wait(), 3)
            controller.request_stop()
            release.set()
            (failure,) = await asyncio.gather(task, return_exceptions=True)
            self.assertIsInstance(failure, BaseException)
            ports.generator.generate.assert_not_awaited()
            self.assertTrue(ports.generator_host.confirmed)
            fixture.allocate_prediction.assert_not_awaited()
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))

    async def test_stop_during_generator_allocation_preserves_retirement_failure(self):
        ports = SessionPorts()
        entered, release = asyncio.Event(), asyncio.Event()
        allocate = ports.allocate_generator
        ports.generator_host.failure = OSError(5, "PRIVATE_GENERATOR_RETIREMENT")

        async def held_allocation(**settings):
            entered.set()
            await release.wait()
            return await allocate(**settings)

        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**(fixture.arguments(pending) | {"allocate_generator": held_allocation}))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            task = asyncio.create_task(controller.run(pending))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                controller.request_stop()
                release.set()
                (failure,) = await asyncio.gather(task, return_exceptions=True)
                evidence = json.dumps(failure_evidence(failure, secrets=()))
                self.assertIn("ExecutionStopRequested", evidence)
                self.assertIn("OSError", evidence)
                self.assertIn('"errno": 5', evidence)
                ports.generator.generate.assert_not_awaited()
            finally:
                release.set()
                ports.generator_host.failure = None

    async def test_controller_stop_during_preparation_blocks_first_prediction(self):
        ports = SessionPorts()
        entered, release = asyncio.Event(), asyncio.Event()
        prepare = ports.worker.prepare

        async def blocked_execution(_handle):
            await asyncio.Event().wait()

        ports.worker.execute = AsyncMock(side_effect=blocked_execution)

        async def held_prepare(requests):
            entered.set()
            await release.wait()
            return await prepare(requests)

        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            with patch.object(ports.worker, "prepare", side_effect=held_prepare):
                task = asyncio.create_task(controller.run(pending))
                await asyncio.wait_for(entered.wait(), 3)
                controller.request_stop()
                release.set()
                (failure,) = await asyncio.gather(task, return_exceptions=True)
            self.assertIsInstance(failure, BaseException)
            ports.worker.execute.assert_not_awaited()
            self.assertTrue(ports.host.confirmed)
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))

    async def test_stop_during_first_retirement_blocks_retry_dispatch(self):
        await self.check_stop_during_first_retirement(request_controller_stop=False)

    async def test_controller_stop_during_first_retirement_blocks_retry_dispatch(self):
        await self.check_stop_during_first_retirement(request_controller_stop=True)

    async def check_stop_during_first_retirement(self, *, request_controller_stop):
        ports = SessionPorts()
        ports.worker.execute = AsyncMock(side_effect=ModelCallFailed("PRIVATE_FIRST_MODEL_FAILURE"))
        replacement = ScientificWorker(ports.worker.artifacts, ports.worker.runtime)

        async def blocked_execution(_handle):
            await asyncio.Event().wait()

        replacement.execute = AsyncMock(side_effect=blocked_execution)
        replacement_host = HostOwner()
        entered, release = asyncio.Event(), asyncio.Event()
        retire = ports.host.retire_channel

        async def held_retirement(worker):
            entered.set()
            await release.wait()
            return await retire(worker)

        async def allocate():
            if not ports.host.confirmed:
                return ports.worker, ports.host, ports.worker.runtime
            return replacement, replacement_host, replacement.runtime

        async with RuntimePeers(ports, "smiles") as fixture:
            fixture.config = replace(fixture.config, scientific_max_retries=1)
            fixture.allocate_prediction.side_effect = allocate
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            with patch.object(ports.host, "retire_channel", side_effect=held_retirement):
                task = asyncio.create_task(controller.run(pending))
                await asyncio.wait_for(entered.wait(), 3)
                if request_controller_stop:
                    controller.request_stop()
                else:
                    fixture.stop.set()
                release.set()
                (failure,) = await asyncio.gather(task, return_exceptions=True)
            replacement.execute.assert_not_awaited()
            fixture.allocate_prediction.assert_awaited_once()
            evidence = json.dumps(failure_evidence(failure, secrets=()))
            self.assertIn("ModelCallFailed", evidence)
            self.assertIn("ExecutionStopRequested", evidence)
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))

    async def test_configured_model_retry_delivers_one_result_for_same_attempt(self):
        ports = SessionPorts()
        failure = ModelCallFailed("PRIVATE_FIRST_MODEL_FAILURE")
        ports.worker.execute = AsyncMock(side_effect=failure)
        replacement = ScientificWorker(ports.worker.artifacts, ports.worker.runtime)
        replacement_host = HostOwner()

        async def allocate():
            if not ports.host.confirmed:
                return ports.worker, ports.host, ports.worker.runtime
            return replacement, replacement_host, replacement.runtime

        async with RuntimePeers(ports, "smiles") as fixture:
            fixture.config = replace(fixture.config, scientific_max_retries=1)
            fixture.allocate_prediction.side_effect = allocate
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            outcome = await controller.run(pending)
            self.assertIsInstance(outcome, DeliveryAcceptedCheckpoint)
            await fixture.wait_published()
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertEqual(1, sum(b"/start HTTP/" in request for request in requests))
            self.assertEqual(0, sum(b"/fail HTTP/" in request for request in requests))
            self.assertEqual(1, sum(b"/complete HTTP/" in request for request in requests))
            self.assertEqual(ports.worker.requests, replacement.requests)
            self.assertTrue(ports.host.confirmed)
            self.assertTrue(replacement_host.confirmed)
            self.assertEqual(1, replacement.events.count("execute"))
            notices = [item for item in fixture.operator_notices if item[0] == "prediction_failed"]
            self.assertEqual(1, len(notices))
            self.assertIs(notices[0][1], failure)

    async def test_prediction_operator_failure_retains_attempt_and_original_diagnostic_without_terminal_report(self):
        ports = SessionPorts()
        original = ModelCallFailed("Authored prediction failure; api_key=PRIVATE_PREDICTION_DIAGNOSTIC; " + "💧" * 300000)
        ports.worker.execute = AsyncMock(side_effect=original)
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            (failure,) = await asyncio.gather(controller.run(pending), return_exceptions=True)
            self.assertIsInstance(failure, ControllerFailed)
            self.assertIs(controller.last_failure, failure)
            self.assertTrue(controller.shutdown_ready)
            self.assertIs(failure.cause.cause, original)
            self.assertTrue(ports.host.confirmed)
            self.assertTrue(fixture.claims.owns_job(pending.scope, pending.input.job_ref))
            fixture.allocate_prediction.assert_awaited_once()
            ports.worker.execute.assert_awaited_once()
            requests = [request.split(b"\r\n", 1)[0] for request in fixture.api_peer.requests]
            self.assertFalse(any(b"/fail HTTP/" in request or b"/complete HTTP/" in request for request in requests))
            rendered = json.dumps(failure_evidence(failure, secrets=("PRIVATE_PREDICTION_DIAGNOSTIC",)))
            self.assertIn("Authored prediction failure", rendered)
            self.assertIn("omitted_characters", rendered)
            self.assertNotIn("PRIVATE_PREDICTION_DIAGNOSTIC", rendered)

    async def test_late_start_ack_after_admission_stop_does_not_enter_science(self):
        ports = SessionPorts()
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            admission, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            original_reply = fixture.api_peer.response_factory

            async def reply(request, body):
                if request.split(b"\r\n", 1)[0].split()[1].endswith(b"/start"):
                    entered.set()
                    await release.wait()
                return await original_reply(request, body)

            fixture.api_peer.response_factory = reply
            controller = await assemble_attempt(**(fixture.arguments(pending) | {"admission_stopping": admission}))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            task = asyncio.create_task(controller.run(pending))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                admission.set()
                release.set()
                outcome = await asyncio.wait_for(task, 3)
                self.assertIs(type(outcome), StartDeferred)
                self.assertTrue(outcome.may_have_committed)
                self.assertEqual([], fixture.model_peer.requests)
                self.assertEqual([], ports.worker.events)
                self.assertEqual(1, sum(b"/start HTTP/1.1" in request for request in fixture.api_peer.requests))
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)

    async def test_stopped_admission_never_starts_or_enters_science(self):
        ports = SessionPorts()
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            admission = asyncio.Event()
            controller = await assemble_attempt(**(fixture.arguments(pending) | {"admission_stopping": admission}))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            admission.set()
            outcome = await controller.run(pending)
            self.assertIs(type(outcome), StartDeferred)
            self.assertFalse(outcome.may_have_committed)
            self.assertFalse(any(b"/start HTTP/1.1" in request for request in fixture.api_peer.requests))
            self.assertEqual([], fixture.model_peer.requests)
            self.assertEqual([], ports.worker.events)

    async def test_terminal_start_replay_never_acquires_prediction_or_interprets_input(self):
        ports = SessionPorts()
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            with patch(
                "tests.integration.nmrnet.runtime_ports.start_response",
                return_value=start_response(
                    analysis_kind_ref=pending.analysis_kind_ref,
                    state="failed",
                    replayed=True,
                ),
            ):
                outcome = await controller.run(pending)
            self.assertIsInstance(outcome, AcknowledgedAttempt)
            fixture.allocate_prediction.assert_not_awaited()
            self.assertEqual([], fixture.model_peer.requests)
            self.assertEqual([], ports.worker.events)
            ports.allocate_generator.assert_not_awaited()
            ports.allocate_reader.assert_not_awaited()

    async def test_unit_correction_uses_the_declared_job_unit_before_one_reader_and_prediction(self):
        source = b"H 0.125 0 0\n"
        ports = PastedPorts(source, source_format="table", source_unit="nm")
        instructions = ports.instructions.specification_bytes + b" The coordinates are explicitly in nm."
        ports.instructions = verify_job_input(response(instructions), feed=facts(instructions))
        async with RuntimePeers(ports, "pasted") as fixture:

            async def model_reply(request, raw):
                self.assertIn(b"authorization: bearer private_model_key\r\n", request.lower())
                self.assertNotIn(b"signature:", request.lower())
                messages = json.loads(raw)["messages"]
                self.assertEqual(messages[1]["content"], instructions.decode())
                corrected = messages[-2]["role"] == "tool"
                if corrected:
                    self.assertEqual(
                        "Cannot prepare coordinates: specify source unit angstrom, nm or bohr.",
                        messages[-2]["content"],
                    )
                    ports.allocate_reader.assert_not_awaited()
                    ports.allocate_generator.assert_not_awaited()
                    ports.uploads.acquire.assert_not_awaited()
                    self.assertEqual([], ports.worker.events)
                    call_id, unit = "corrected", "nm"
                else:
                    call_id, unit = "invalid", "unknown"
                return tool_reply(
                    call_id,
                    "prepare_pasted",
                    {"source_text": source.decode(), "source_format": "table", "source_unit": unit},
                )

            fixture.model_peer.response_factory = model_reply
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            prepare = ports.worker.prepare
            durable = []
            execute_session = controller.session.execute
            selected_identity = None

            async def capture_identity(handle, **kwargs):
                nonlocal selected_identity
                selected_identity = handle.identity
                return await execute_session(handle, **kwargs)

            async def require_frozen_selection(requests):
                self.assertTrue(fixture.claims.owns_job(pending.scope, pending.input.job_ref))
                identity = json.loads(selected_identity.content)
                self.assertEqual(identity["geometries"][0]["source"]["input_fingerprint"], pending.input.input_fingerprint)
                durable.append(identity)
                return await prepare(requests)

            with (
                patch.object(controller.session, "execute", side_effect=capture_identity),
                patch.object(ports.worker, "prepare", side_effect=require_frozen_selection),
            ):
                outcome = await controller.run(pending)
            self.assertIsInstance(outcome, DeliveryAcceptedCheckpoint)
            await fixture.wait_published()
            self.assertFalse((fixture.files.state / "checkpoints.sqlite3").exists())
            self.assertEqual(2, len(fixture.model_peer.requests))
            self.assertEqual(fixture.result["interpretation"], durable[0]["interpretation"])
            self.assertEqual("medium", fixture.result["output"]["verbosity"])
            self.assertEqual(2, durable[0]["interpretation"]["visits"][-1]["turns_started"])
            self.assertEqual(1, durable[0]["interpretation"]["visits"][-1]["corrections"])
            self.assertEqual(["prepare_pasted"], durable[0]["interpretation"]["operations"])
            (geometry,) = fixture.result["geometries"]
            self.assertEqual(
                {"atoms": ["H"], "coordinates": [[1.25, 0, 0]], "coordinate_unit": "angstrom"}, geometry["prepared_request"]
            )
            self.assertEqual("nm", geometry["preparation"]["source_unit"])
            self.assertEqual(10, geometry["preparation"]["scale_to_angstrom"])
            self.assertEqual(geometry["source"]["sha256"], hashlib.sha256(source).hexdigest())
            self.assertEqual([1], geometry["source"]["positions"])
            self.assertEqual(geometry["source"]["input_fingerprint"], pending.input.input_fingerprint)
            self.assertEqual(durable[0]["geometries"][0]["source"], geometry["source"])
            self.assertEqual(durable[0]["geometries"][0]["request_sha256"], hashlib.sha256(ports.worker.requests[0]).hexdigest())
            self.assertEqual(durable[0]["interpretation"], json.loads(selected_identity.content)["interpretation"])
            ports.allocate_reader.assert_awaited_once()
            ports.reader.read.assert_awaited_once_with(source, source_format="table", source_unit="nm", selection=None)
            ports.allocate_generator.assert_not_awaited()
            self.assertEqual(["prepare", "execute", "close", "closed"], ports.worker.events)
            self.assertTrue(ports.host.confirmed)

    async def test_selected_precision_and_exact_ram_evidence_need_no_local_checkpoint_storage(self):
        ports = SessionPorts()
        execute = ports.worker.execute

        async def long_predictions(handle):
            outcomes = await execute(handle)
            for item in outcomes:
                for row in item["prediction"]["predictions"]:
                    row["shift_ppm"] = 32.309967041015625
            return outcomes

        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            execute_session = controller.session.execute
            captured = None

            async def capture_outcome(handle, **kwargs):
                nonlocal captured
                captured = await execute_session(handle, **kwargs)
                return captured

            with (
                patch.object(ports.worker, "execute", side_effect=long_predictions),
                patch.object(controller.session, "execute", side_effect=capture_outcome),
            ):
                outcome = await controller.run(pending)
            self.assertIsInstance(outcome, DeliveryAcceptedCheckpoint)
            await fixture.wait_published()
            self.assertEqual({"shift_significant_digits": 4, "verbosity": "max"}, fixture.result["output"])
            for geometry in fixture.result["geometries"]:
                self.assertTrue(all(row["shift_ppm"] == 32.31 for row in geometry["predictions"]))
            evidence = json.loads(captured.evidence.content)
            for geometry in evidence["geometries"]:
                self.assertTrue(all(row["shift_ppm"] == 32.309967041015625 for row in geometry["prediction"]["predictions"]))
            body, raw_evidence = fixture.api_peer.request_bodies[-1], captured.evidence.content
            self.assertEqual(hashlib.sha256(body).hexdigest(), outcome.selection.body_sha256.removeprefix("sha256:"))
            self.assertFalse((fixture.files.state / "checkpoints.sqlite3").exists())

            alternative = SessionPorts()

            async def choose(_instructions, capability):
                await capability.prepare_smiles(smiles="CCl", requested_count=2, output={"shift_significant_digits": 2})

            session = alternative.make_session(alternative.owner(choose))
            fixture.stack.push_async_callback(session.retire)
            handle = await session.prepare(
                alternative.acknowledged, alternative.instructions, report_condition=unexpected_condition
            )
            self.assertEqual(
                {"shift_significant_digits": 2, "verbosity": "medium"}, json.loads(handle.identity.content)["output"]
            )
            self.assertEqual(fixture.api_peer.request_bodies[-1], body)
            self.assertEqual(captured.evidence.content, raw_evidence)
            self.assertEqual([], alternative.worker.events)
            self.assertEqual(1, len(fixture.model_peer.requests))
            self.assertEqual(["prepare", "execute", "close", "closed"], ports.worker.events)

    async def test_upload_selection_refusals_correct_in_the_same_conversation_before_one_grant(self):
        for mistake in ("not_inspected", "unknown_member", "changed_membership", "oversized_member"):
            with self.subTest(mistake=mistake):
                await self.check_mistake(mistake)

    async def check_mistake(self, mistake):
        ports = UploadPorts()
        async with RuntimePeers(ports, "upload") as fixture:
            settings = fixture.config.uploads
            fixture.config = replace(
                fixture.config, uploads=replace(settings, limits=replace(settings.limits, per_source_bytes=len(ports.source)))
            )
            original_api = fixture.api_reply
            membership_reads = 0

            async def api_reply(request, body):
                nonlocal membership_reads
                response = await original_api(request, body)
                if request.split(b"\r\n", 1)[0].endswith(b"/uploads HTTP/1.1"):
                    membership_reads += 1
                    if mistake == "changed_membership" and membership_reads >= 2:
                        document = json.loads(response)
                        document["uploads"][0]["description"] = "Changed description"
                        response = json.dumps(document).encode()
                    elif mistake == "oversized_member":
                        document = json.loads(response)
                        document["uploads"].append(
                            member(upload_ref="upload:sha256:" + "f" * 64, byte_length=len(ports.source) + 1)
                        )
                        response = json.dumps(document).encode()
                return response

            async def model_reply(_headers, raw):
                messages = json.loads(raw)["messages"]
                replies = [message["content"] for message in messages if message["role"] == "tool"]
                corrected = any(not reply.startswith("{") for reply in replies)
                if replies and not replies[-1].startswith("{"):
                    acquisition = controller.session._input_preparation._uploads
                    self.assertIsInstance(acquisition.last_failure, UploadInputRejected)
                    self.assertFalse(acquisition.last_failure.grant_issued)
                    self.assertEqual(0, acquisition.received_bytes)
                    ports.allocate_reader.assert_not_awaited()
                    ports.allocate_generator.assert_not_awaited()
                    self.assertEqual([], fixture.store_peer.requests)
                    self.assertFalse(any(b"/read-capability " in request for request in fixture.api_peer.requests))
                    return tool_reply("reinspect", "inspect_uploads", {})
                if not replies and mistake != "not_inspected":
                    return tool_reply("inspect", "inspect_uploads", {})
                upload_ref = (
                    "upload:sha256:" + "f" * 64
                    if mistake in ("unknown_member", "oversized_member") and not corrected
                    else UPLOAD_REF
                )
                return tool_reply(
                    f"prepare-{len(replies)}",
                    "prepare_upload",
                    {
                        "upload_ref": upload_ref,
                        "source_format": "xyz",
                        "source_unit": "angstrom",
                        "selection": [2, 1],
                        "alternate_location": None,
                    },
                )

            fixture.api_peer.response_factory = api_reply
            fixture.model_peer.response_factory = model_reply
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            fixture.stack.push_async_callback(fixture.settle_controller, controller)
            execute_session = controller.session.execute
            selected = None

            async def capture_identity(handle, **kwargs):
                nonlocal selected
                selected = handle.identity
                return await execute_session(handle, **kwargs)

            with patch.object(controller.session, "execute", side_effect=capture_identity):
                confirmed = await controller.run(pending)
            self.assertIsInstance(confirmed, DeliveryAcceptedCheckpoint)
            await fixture.wait_published()
            self.assertEqual(1, fixture.result["interpretation"]["visits"][-1]["corrections"])
            self.assertEqual(fixture.result["interpretation"], json.loads(selected.content)["interpretation"])
            # silent-defaults: allow-contract -- The not-inspected case starts at preparation; the other cases first inspect the Upload and therefore use one more turn.
            self.assertEqual(len(fixture.model_peer.requests), 3 if mistake == "not_inspected" else 4)
            self.assertEqual(1, len(fixture.store_peer.requests))
            self.assertEqual(1, sum(b"/read-capability " in request for request in fixture.api_peer.requests))
            ports.allocate_reader.assert_awaited_once()
            self.assertEqual(["prepare", "execute", "close", "closed"], ports.worker.events)

    async def test_returned_controller_never_acquires_prediction_when_not_run(self):
        ports = SessionPorts()
        async with RuntimePeers(ports, "smiles") as fixture:
            pending = await fixture.discover()
            controller = await assemble_attempt(**fixture.arguments(pending))
            await controller.settle()
            self.assertFalse(ports.host.confirmed)
            self.assertEqual([], ports.worker.events)
            fixture.allocate_prediction.assert_not_awaited()
            self.assertEqual([], fixture.model_peer.requests)
            self.assertEqual(1, len(fixture.api_peer.requests))
            self.assertFalse((fixture.files.state / "checkpoints.sqlite3").exists())

    async def test_three_routes_consume_discovered_identity_and_publish_a_complete_result(self):
        for route in ("smiles", "pasted", "upload"):
            with self.subTest(route=route):
                if route == "smiles":
                    ports = SessionPorts()
                elif route == "pasted":
                    ports = PastedPorts(b"H 0.125 0 0\n", source_format="table", source_unit="nm")
                else:
                    ports = UploadPorts()
                async with RuntimePeers(ports, route) as fixture:
                    pending = await fixture.discover()
                    fixture.verify_discovery_signature()
                    controller = await assemble_attempt(**fixture.arguments(pending))
                    fixture.stack.push_async_callback(fixture.settle_controller, controller)
                    self.assertEqual([], ports.worker.events)
                    ports.allocate_generator.assert_not_awaited()
                    ports.allocate_reader.assert_not_awaited()
                    outcome = await controller.run(pending)
                    self.assertIsInstance(outcome, DeliveryAcceptedCheckpoint)
                    await fixture.wait_published()
                    self.assertFalse((fixture.files.state / "checkpoints.sqlite3").exists())
                    self.assertTrue(ports.host.confirmed)
                    self.assertEqual(["prepare", "execute", "close", "closed"], ports.worker.events)
                    self.assertEqual(fixture.result["input_fingerprint"], pending.input.input_fingerprint)
                    self.assertIn("interpretation", fixture.result)
                    if route == "pasted":
                        self.assertEqual([[1.25, 0, 0]], fixture.result["geometries"][0]["prepared_request"]["coordinates"])
                    if route == "upload":
                        self.assertEqual([item["source"]["record_number"] for item in fixture.result["geometries"]], [2, 1])
                        self.assertEqual(1, len(fixture.store_peer.requests))
                        self.assertNotIn(b"signature:", fixture.store_peer.requests[0].lower())
