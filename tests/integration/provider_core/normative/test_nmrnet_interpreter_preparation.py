"""Trusted interpreter observations survive the existing two scientific input paths.

Choice, model response and retirement are recording ports here. Existing source
readers and session/planner admission are real; no external model is contacted.
"""

import asyncio
import json
import unittest
from nmr_diagnostics import Sensitivity, render
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.fakes.execution import unexpected_condition
from tests.fakes.tls_peer import TlsPeer
from tests.fakes.uploads import UPLOAD_REF
from tests.integration.nmrnet.interpreter_ports import UploadPorts, chat_endpoint, fixture_interpreter
from tests.integration.nmrnet.pasted_ports import PastedPorts
from tests.integration.nmrnet.smiles_ports import SessionPorts

from nmrnet_provider.input_preparation import InputSelectionTimeLimit
from nmrnet_provider.interpreter import _TOOLS
from nmrnet_provider.process_reports import failure_evidence
from provider_core.conversation_errors import ConversationFailed

OBSERVATION = (
    b'{"endpoint":{"configuration_id":"fixture","model":"fixture-model"},"prompt_sha256":"authored-test-identity"}'
)


class InterpreterPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_deadline_during_generation_after_clean_retirement(self):
        ports = SessionPorts()
        entered = asyncio.Event()

        async def generate(*_arguments):
            entered.set()
            await asyncio.Event().wait()

        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl", requested_count=2)

        ports.generator.generate.side_effect = generate
        owner = ports.owner(choose, seconds=0.05)
        session = ports.make_session(owner)

        self.addAsyncCleanup(session.retire)

        with self.assertRaises(InputSelectionTimeLimit) as caught:
            await session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)

        self.assertEqual(0.05, caught.exception.seconds)
        self.assertIsInstance(caught.exception.cause, TimeoutError)
        self.assertIsInstance(caught.exception.cause.__cause__, asyncio.CancelledError)
        self.assertTrue(entered.is_set())
        self.assertTrue(ports.generator.retire.await_count == 1)
        self.assertEqual([], ports.worker.events)

    async def test_deadline_waits_for_late_generation_before_selecting_failure(self):
        ports = SessionPorts()
        interrupted = asyncio.Event()
        release = asyncio.Event()

        async def generate(*_arguments):
            try:
                await asyncio.Event().wait()
            # silent-defaults: allow-exception-outcome -- The generator deliberately completes after cancellation so the test can verify that the deadline waits for retirement and still reports its timeout.
            except asyncio.CancelledError:
                interrupted.set()
                await release.wait()

                return ports.batch

        async def choose(_instructions, capability):
            await capability.prepare_smiles(smiles="CCl", requested_count=2)

        ports.generator.generate.side_effect = generate
        owner = ports.owner(choose, seconds=0.2)
        session = ports.make_session(owner)

        self.addAsyncCleanup(session.retire)

        task = asyncio.create_task(
            session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)
        )

        try:
            await asyncio.wait_for(interrupted.wait(), 1)
            self.assertFalse(task.done())
            self.assertFalse(ports.generator.retire.await_count == 1)
            release.set()

            with self.assertRaises(InputSelectionTimeLimit) as caught:
                await asyncio.wait_for(task, 1)

            self.assertEqual(0.2, caught.exception.seconds)
            self.assertIsInstance(caught.exception.cause, TimeoutError)
            self.assertIsInstance(caught.exception.cause.__cause__, asyncio.CancelledError)
            self.assertTrue(ports.generator.retire.await_count == 1)
            self.assertEqual([], ports.worker.events)
        finally:
            release.set()

            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def test_only_upload_tool_can_derive_unit_from_its_json_file(self):
        tools = {item["function"]["name"]: item["function"]["parameters"] for item in json.loads(_TOOLS)}

        self.assertNotIn("source_unit", tools["prepare_upload"]["required"])
        self.assertEqual(["string", "null"], tools["prepare_upload"]["properties"]["source_unit"]["type"])
        self.assertIn("source_unit", tools["prepare_pasted"]["required"])

    async def test_owned_input_deadline_during_model_post_propagates_with_final_diagnostics(self):
        ports = SessionPorts()

        async with TlsPeer("body-stall", response_headers=((b"x-request-id", b"request:input-time-limit"),)) as peer:
            chooser = fixture_interpreter((chat_endpoint(peer, exchange_seconds=2),), timeout_seconds=2)
            owner = ports.owner(chooser.run, chooser=chooser, seconds=0.5)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            with self.assertRaises(InputSelectionTimeLimit) as caught:
                await asyncio.wait_for(
                    session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition),
                    2,
                )

            self.assertEqual(0.5, caught.exception.seconds)
            self.assertIsInstance(caught.exception.cause, TimeoutError)
            interruption = caught.exception.cause.__cause__

            self.assertIsInstance(interruption, asyncio.CancelledError)
            diagnostics = json.dumps(json.loads(owner.interpreter_diagnostics.content))

            for fact in ("request:input-time-limit", "request_cancelled", "may have been processed"):
                self.assertIn(fact, diagnostics)

            self.assertNotIn("PRIVATE_MODEL_KEY", diagnostics)
            self.assertEqual(1, len(peer.requests))
            ports.allocate_reader.assert_not_called()
            ports.allocate_generator.assert_not_called()
            self.assertEqual([], ports.worker.events)

            for transport in ports.transports:
                transport.retire.assert_awaited_once()

    async def test_owned_model_wait_deadline_after_fallback_keeps_both_endpoint_causes(self):
        ports = SessionPorts()

        async with (
            TlsPeer("success", response_status=503, response_body=b"PRIVATE_MODEL_BODY") as unavailable,
            TlsPeer("body-stall", response_headers=((b"x-request-id", b"request:after-fallback"),)) as waiting,
        ):
            chooser = fixture_interpreter(
                (
                    chat_endpoint(unavailable, identifier="first"),
                    # Keep the input deadline ahead of the HTTP deadline even with minimum retry jitter.
                    chat_endpoint(waiting, identifier="second", exchange_seconds=5),
                ),
                timeout_seconds=6,
            )

            owner = ports.owner(chooser.run, chooser=chooser, seconds=2.5)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            with self.assertRaises((InputSelectionTimeLimit, BaseExceptionGroup)) as caught:
                await session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)

            if isinstance(caught.exception, InputSelectionTimeLimit):
                self.assertEqual(2.5, caught.exception.seconds)
                self.assertIsInstance(caught.exception.cause, TimeoutError)
            else:
                (admitted, unexpected) = caught.exception.split((TimeoutError, ConversationFailed))

                self.assertIsNone(unexpected)
                self.assertIsNotNone(admitted.subgroup(TimeoutError))
                self.assertIsNotNone(admitted.subgroup(ConversationFailed))
                projection = failure_evidence(caught.exception, secrets=())

                self.assertEqual("ExceptionGroup", projection["exception_type"])
                rendered = json.dumps(projection)

                self.assertNotIn("PRIVATE_MODEL_KEY", rendered)
                self.assertNotIn("PRIVATE_MODEL_BODY", rendered)

            diagnostics = json.dumps(json.loads(owner.interpreter_diagnostics.content))

            rendered = "\n".join(
                render(
                    item,
                    allowed=frozenset(
                        {Sensitivity.PUBLIC, Sensitivity.INPUT, Sensitivity.OPERATOR, Sensitivity.EXTERNAL}
                    ),
                )
                for item in owner.interpreter_diagnostics.diagnostics
            )

            self.assertIn("status", rendered)
            self.assertIn("503", rendered)
            self.assertIn("request:after-fallback", diagnostics)
            self.assertIn("CancelledError", diagnostics)
            self.assertNotIn("PRIVATE_MODEL_KEY", diagnostics)
            self.assertNotIn("PRIVATE_MODEL_BODY", diagnostics)
            self.assertEqual((len(unavailable.requests), len(waiting.requests)), (2, 1))
            self.assertEqual([], ports.worker.events)

    async def test_selection_deadline_precedes_the_stalled_fallback_exchange(self) -> None:
        """The selection owner stops fallback before either model timer can expire."""
        session_ports = SessionPorts()

        async with (
            TlsPeer("success", response_status=503, response_body=b"PRIVATE_MODEL_BODY") as unavailable,
            TlsPeer("body-stall", response_headers=((b"x-request-id", b"request:owned-fallback"),)) as stalled,
        ):
            model_endpoints = (
                chat_endpoint(unavailable, identifier="first"),
                chat_endpoint(stalled, identifier="second", exchange_seconds=30),
            )

            input_interpreter = fixture_interpreter(model_endpoints, timeout_seconds=60)
            input_preparation = session_ports.owner(input_interpreter.run, chooser=input_interpreter, seconds=2.5)

            input_selection = asyncio.create_task(
                input_preparation.prepare(session_ports.instructions, require_execution=lambda: None)
            )

            try:
                await asyncio.wait_for(stalled.received.wait(), 4)

                with self.assertRaises(InputSelectionTimeLimit) as selection_limit:
                    await input_selection

                self.assertEqual(2.5, selection_limit.exception.seconds)
                self.assertIsInstance(selection_limit.exception.cause, TimeoutError)
                self.assertTrue(input_interpreter.retirement_confirmed)
                self.assertTrue(input_preparation._chooser_task.done())
                self.assertTrue(input_preparation._chooser_retirement_task.done())
                self.assertIsNone(input_preparation.last_retirement_failure)
                private_interpreter_evidence = json.dumps(json.loads(input_preparation.interpreter_diagnostics.content))

                self.assertIn("503", private_interpreter_evidence)
                self.assertIn("request:owned-fallback", private_interpreter_evidence)
                self.assertIn("CancelledError", private_interpreter_evidence)
                self.assertNotIn("PRIVATE_MODEL_KEY", private_interpreter_evidence)
                self.assertNotIn("PRIVATE_MODEL_BODY", private_interpreter_evidence)
                self.assertEqual((2, 1), (len(unavailable.requests), len(stalled.requests)))
                self.assertEqual([], session_ports.worker.events)
                session_ports.allocate_reader.assert_not_called()
                session_ports.allocate_generator.assert_not_called()

                await input_preparation.retire()

                self.assertEqual((2, 1), (len(unavailable.requests), len(stalled.requests)))
            finally:
                if not input_selection.done():
                    input_selection.cancel()
                    await asyncio.gather(input_selection, return_exceptions=True)

                await input_preparation.retire()

    async def test_each_prepare_capability_freezes_the_shared_output_fragment(self):
        for route in ("pasted", "smiles", "upload"):
            with self.subTest(route=route):
                ports = (
                    PastedPorts(b"H 0 0 0\n", source_format="table", source_unit="nm")
                    if route == "pasted"
                    else UploadPorts()
                    if route == "upload"
                    else SessionPorts()
                )

                output = {
                    "verbosity": {"pasted": "low", "upload": "medium", "smiles": "max"}[route],
                    "shift_significant_digits": 5,
                }

                # silent-defaults: allow-contract -- Bind this finite route and its source ports while its chooser runs asynchronously.
                async def choose(_instructions, capability, *, route=route, ports=ports, output=output):
                    if route == "pasted":
                        await capability.prepare_pasted(
                            source_text=ports.source_text,
                            source_format="table",
                            source_unit="nm",
                            output=output
                        )
                    elif route == "upload":
                        await capability.prepare_upload(
                            UPLOAD_REF,
                            source_format="xyz",
                            source_unit="angstrom",
                            selection=(2, 1),
                            output=output
                        )
                    else:
                        await capability.prepare_smiles(smiles="CCl", requested_count=2, output=output)

                owner = ports.owner(choose)

                self.addAsyncCleanup(owner.retire)
                prepared = await owner.prepare(ports.instructions, require_execution=lambda: None)

                self.assertEqual(prepared.output.as_dict(), output)
                output["verbosity"] = "untrusted later mutation"

                self.assertNotEqual(prepared.output.verbosity.value, output["verbosity"])

    async def test_supplied_and_generated_identity_retains_observation_after_chooser_retirement(self):
        async def choose(ports, route, _instructions, capability):
            if route == "pasted":
                await capability.prepare_pasted(
                    source_text=ports.source_text,
                    source_format="table",
                    source_unit="nm",
                    output={"verbosity": "max"}
                )
            else:
                await capability.prepare_smiles(smiles="CCl", requested_count=2, output={"verbosity": "max"})

            return OBSERVATION

        for route in ("pasted", "smiles"):
            with self.subTest(route=route):
                if route == "pasted":
                    ports = PastedPorts(b"H 0 0 0\n", source_format="table", source_unit="nm")
                else:
                    ports = SessionPorts()

                chooser = SimpleNamespace(run=partial(choose, ports, route), retire=AsyncMock())
                preparation = ports.owner(chooser.run, chooser=chooser)
                session = ports.make_session(preparation)

                self.addAsyncCleanup(session.retire)

                handle = await session.prepare(
                    ports.acknowledged,
                    ports.instructions,
                    report_condition=unexpected_condition
                )

                self.assertEqual([], ports.worker.events)
                chooser.retire.assert_awaited_once()
                self.assertEqual(json.loads(handle.identity.content)["interpretation"], json.loads(OBSERVATION))
                outcome = await session.execute(handle, report_condition=unexpected_condition)

                self.assertEqual(json.loads(outcome.result.content)["interpretation"], json.loads(OBSERVATION))
                await session.retire()
                chooser.retire.assert_awaited_once()
