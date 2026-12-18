"""Correction, terminal reports and operational failures keep their own authority."""

import asyncio
import json
import unittest
from unittest.mock import patch

import httpcore
from nmr_diagnostics import Sensitivity, render
from provider_core.attempt_record import MAX_EVIDENCE_BYTES
from tests.fakes.controller import cancel_task
from tests.fakes.execution import unexpected_condition
from tests.fakes.tls_peer import TlsPeer
from tests.integration.nmrnet.interpreter_ports import chat_endpoint, fixture_interpreter, tool_reply
from tests.integration.nmrnet.smiles_ports import SessionPorts

from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.interpreter import InspectionUnavailable
from nmrnet_provider.process_reports import failure_evidence
from nmrnet_provider.session import PreparationEvidenceFailed
from provider_core.analysis import AnalysisFailure
from provider_core.conversation import ConversationFailed
from provider_core.diagnostic_reporting import AttemptDiagnostic, ReportingSettings
from provider_core.interpreter import InterpretationFailed, ModelReportedInterpretationProblem


class InterpreterBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_inspection_settles_source_failure_before_job_outcome(self):
        ports = SessionPorts()
        failure = OSError(5, "PRIVATE_LATE_SOURCE_FAILURE")
        ports.uploads.last_failure = None

        async def inspect():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise failure from None

        async def choose(_headers, _raw):
            return tool_reply("inspect", "inspect_uploads", {})

        ports.uploads.inspect.side_effect = inspect

        async with TlsPeer("success", response_factory=choose) as first, TlsPeer("success") as second:
            chooser = fixture_interpreter(
                (chat_endpoint(first, identifier="first"), chat_endpoint(second, identifier="second")),
                timeout_seconds=0.3,
            )

            owner = ports.owner(chooser.run, chooser=chooser)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            with self.assertRaises(InspectionUnavailable) as caught:
                await session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)

            self.assertIs(caught.exception.__cause__, failure)
            self.assertIs(owner.source_failure, failure)
            self.assertIsNone(owner._source_task)
            self.assertEqual(0, len(second.requests))
            self.assertNotIn("PRIVATE_LATE_SOURCE_FAILURE", str(caught.exception))
            self.assertEqual([], ports.worker.events)

    async def test_interrupted_model_post_retains_final_private_diagnostics_after_received_headers(self):
        await self.check_interrupted_post(repeated_cancellation=False)

    async def test_late_shared_retirement_retains_diagnostics_after_preparation_waiter_is_cancelled_twice(self):
        await self.check_interrupted_post(repeated_cancellation=True)

    async def check_interrupted_post(self, *, repeated_cancellation):
        ports = SessionPorts()
        received_head = asyncio.Event()
        original = httpcore.AsyncConnectionPool.handle_async_request

        async def observe_head(pool, request):
            response = await original(pool, request)

            received_head.set()

            return response

        async with TlsPeer(
            "body-stall",
            response_headers=((b"x-request-id", b"request:input-selection"), (b"x-private", b"PRIVATE_HEADER")),
        ) as peer:
            chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
            owner = ports.owner(chooser.run, chooser=chooser)
            (retiring, release_retirement) = (asyncio.Event(), asyncio.Event())
            original_retire = chooser._conversation.retire

            async def held_retirement():
                retiring.set()
                await release_retirement.wait()
                await original_retire()

            if repeated_cancellation:
                chooser._conversation.retire = held_retirement

            task = None

            try:
                with patch.object(httpcore.AsyncConnectionPool, "handle_async_request", new=observe_head):
                    task = asyncio.create_task(owner.prepare(ports.instructions, require_execution=lambda: None))

                    await asyncio.wait_for(received_head.wait(), chooser._conversation.interpretation_budget_seconds)
                    task.cancel()

                    if repeated_cancellation:
                        await asyncio.wait_for(retiring.wait(), 1)
                        task.cancel()

                    with self.assertRaises(asyncio.CancelledError):
                        await task

                    if repeated_cancellation:
                        # Only the outer waiter ended. The original shared
                        # retirement task finishes while preparation is FINISHED.
                        release_retirement.set()

                        await asyncio.wait_for(asyncio.shield(owner._chooser_retirement_task), 1)

                diagnostics = json.loads(owner.interpreter_diagnostics.content)

                rendered = "\n".join(
                    render(
                        item,
                        allowed=frozenset(
                            {Sensitivity.PUBLIC, Sensitivity.INPUT, Sensitivity.OPERATOR, Sensitivity.EXTERNAL}
                        ),
                    )
                    for item in owner.interpreter_diagnostics.diagnostics
                )

                for fact in ("request:input-selection", "200", "status", "request_cancelled"):
                    self.assertIn(fact, rendered)

                for secret in ("PRIVATE_MODEL_KEY", "PRIVATE_HEADER", ports.instructions.specification_text):
                    self.assertNotIn(secret, rendered)

                # Evidence-capacity failures use the same existing entry shape
                # when projecting the final model cause to the operator.
                limited = PreparationEvidenceFailed(
                    {"interpreter_diagnostics": diagnostics},
                    interpreter_diagnostics=owner.interpreter_diagnostics.diagnostics,
                )

                summary = json.dumps(failure_evidence(limited, secrets=("PRIVATE_MODEL_KEY",)))

                self.assertIn("request:input-selection", summary)
                self.assertIn("request_cancelled", summary)
                self.assertEqual(1, len(peer.requests))
                ports.allocate_reader.assert_not_called()
                ports.allocate_generator.assert_not_called()
            finally:
                release_retirement.set()

                if task is not None:
                    await cancel_task(task)

                await owner.retire()

    async def test_failed_interpreter_cannot_retarget_old_diagnostics_to_another_capability(self):
        (ports, other_ports) = (SessionPorts(), SessionPorts())

        async with TlsPeer("success", response_status=503, response_body=b"PRIVATE_BODY") as peer:
            chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
            owner = ports.owner(chooser.run, chooser=chooser)
            other = other_ports.owner(chooser.run, chooser=chooser)

            try:
                with self.assertRaises(ConversationFailed):
                    await owner.prepare(ports.instructions, require_execution=lambda: None)

                self.assertIsNotNone(owner.interpreter_diagnostics)

                with self.assertRaisesRegex(ValueError, "diagnostic recipient"):
                    await chooser.run(other_ports.instructions, other)

                await owner.retire()
                self.assertIsNone(other.interpreter_diagnostics)
                self.assertEqual(2, len(peer.requests))
            finally:
                await owner.retire()

    async def test_corrected_reader_rejection_keeps_private_diagnostics_and_prior_endpoint_failure_before_generation(
        self,
    ):
        ports = SessionPorts()

        rejection = InputRejected(
            "Cannot select those records.",
            diagnostic="PRIVATE reader dump PRIVATE_MODEL_KEY api_key=PRIVATE_CREDENTIAL "
            + "x" * 12000
            + " END_READER_DUMP",
        )

        ports.reader.read.side_effect = rejection

        async def generate(_smiles, _count):
            diagnostics = json.loads(owner.interpreter_diagnostics.content)

            self.assertIn(1, [entry.get("turn_index") for entry in diagnostics])
            self.assertEqual(0, diagnostics[0]["endpoint_index"])
            self.assertIn(str(rejection), json.dumps(diagnostics))

            return ports.batch

        ports.generator.generate.side_effect = generate

        async def lost_reply(_headers, _raw):
            return None

        async def respond(_headers, raw):
            messages = json.loads(raw)["messages"]

            if messages[-2]["role"] == "tool":
                self.assertEqual(messages[-2]["content"].splitlines()[0], str(rejection))
                self.assertNotIn("PRIVATE reader dump", json.dumps(messages))

                return tool_reply("corrected", "prepare_smiles", {"smiles": "CCl", "requested_count": 2})

            return tool_reply(
                "rejected",
                "prepare_upload",
                {
                    "upload_ref": ports.uploads.acquire.return_value.upload_ref,
                    "source_format": "xyz",
                    "source_unit": "angstrom",
                    "selection": [1],
                    "alternate_location": None,
                },
            )

        async with (
            TlsPeer("success", response_factory=lost_reply) as first,
            TlsPeer("success", response_factory=respond) as second,
        ):
            chooser = fixture_interpreter(
                (chat_endpoint(first, identifier="first"), chat_endpoint(second, identifier="second")),
                timeout_seconds=3,
            )

            owner = ports.owner(chooser.run, chooser=chooser)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            handle = await session.prepare(
                ports.acknowledged,
                ports.instructions,
                report_condition=unexpected_condition
            )

            prepared = json.loads(handle.identity.content)
            private = json.dumps(prepared["interpreter_diagnostics"])

            self.assertIn(str(rejection), private)
            self.assertIn("PRIVATE reader dump", private)
            self.assertIn("END_READER_DUMP", private)
            self.assertIn("omitted_characters", private)
            self.assertNotIn("PRIVATE_MODEL_KEY", private)
            self.assertNotIn("PRIVATE_CREDENTIAL", private)
            self.assertLessEqual(len(handle.identity.content), MAX_EVIDENCE_BYTES)

            rejected = next(
                entry["input_rejection"]
                for entry in prepared["interpreter_diagnostics"]
                if "input_rejection" in entry
            )

            self.assertLessEqual(len(rejected["diagnostic"]["head"]) + len(rejected["diagnostic"]["tail"]), 8192)
            self.assertEqual(1, prepared["interpretation"]["visits"][-1]["corrections"])
            self.assertNotIn("Cannot select", json.dumps(prepared["interpretation"]))
            self.assertEqual([], ports.worker.events)
            outcome = await session.execute(handle, report_condition=unexpected_condition)

            self.assertNotIn("interpreter_diagnostics", json.loads(outcome.result.content))
            self.assertNotIn(b"PRIVATE reader dump", outcome.result.content)

            self.assertEqual(
                json.loads(outcome.evidence.content)["interpreter_diagnostics"],
                prepared["interpreter_diagnostics"]
            )

            ports.generator.generate.assert_awaited_once_with(b"CCl", 2)
            ports.reader.read.assert_awaited_once()
            self.assertEqual(["prepare", "execute"], ports.worker.events)

    async def test_invalid_shift_precision_is_corrected_before_any_preparation_effect(self):
        for digits in (0, 18, True, None, 4.0):
            with self.subTest(digits=digits):
                ports = SessionPorts()

                # silent-defaults: allow-contract -- Bind this finite subcase's ports and invalid value for the asynchronous local peer.
                async def respond(_headers, raw, *, ports=ports, digits=digits):
                    messages = json.loads(raw)["messages"]

                    if messages[-2]["role"] == "tool":
                        self.assertIn("shift_significant_digits", messages[-2]["content"])
                        ports.allocate_reader.assert_not_called()
                        ports.allocate_generator.assert_not_called()
                        ports.uploads.acquire.assert_not_awaited()

                        return tool_reply(
                            "corrected",
                            "prepare_smiles",
                            {"smiles": "CCl", "requested_count": 2, "output": {"shift_significant_digits": 3}},
                        )

                    return tool_reply(
                        "invalid",
                        "prepare_smiles",
                        {"smiles": "CCl", "requested_count": 2, "output": {"shift_significant_digits": digits}},
                    )

                async with TlsPeer("success", response_factory=respond) as peer:
                    chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
                    session = ports.make_session(ports.owner(chooser.run, chooser=chooser))

                    self.addAsyncCleanup(session.retire)

                    handle = await session.prepare(
                        ports.acknowledged,
                        ports.instructions,
                        report_condition=unexpected_condition
                    )

                    identity = json.loads(handle.identity.content)

                    self.assertEqual({"shift_significant_digits": 3, "verbosity": "medium"}, identity["output"])
                    self.assertEqual(1, identity["interpretation"]["visits"][-1]["corrections"])
                    self.assertEqual(2, identity["interpretation"]["visits"][-1]["turns_started"])
                    ports.generator.generate.assert_awaited_once_with(b"CCl", 2)
                    self.assertEqual([], ports.worker.events)

    async def test_unknown_report_issue_invites_correction_without_echoing_untrusted_text(self) -> None:
        ports = SessionPorts()

        async def respond(_headers, raw):
            messages = json.loads(raw)["messages"]

            if messages[-2]["role"] == "tool":
                self.assertEqual(
                    "The issue field must be one of the advertised choices.",
                    messages[-2]["content"],
                )

                self.assertNotIn("PRIVATE_UNKNOWN_ISSUE", json.dumps(messages[-2:]))
                self.assertNotIn("PRIVATE_DISCARDED_REPORT", json.dumps(messages[-2:]))

                return tool_reply(
                    "corrected",
                    "report_interpretation_problem",
                    {
                        "issue": "source_unit_unclear",
                        "message": "PRIVATE_RETAINED_REPORT",
                    },
                )

            return tool_reply(
                "invalid",
                "report_interpretation_problem",
                {
                    "issue": "PRIVATE_UNKNOWN_ISSUE",
                    "message": "PRIVATE_DISCARDED_REPORT",
                },
            )

        async with TlsPeer("success", response_factory=respond) as peer:
            chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
            owner = ports.owner(chooser.run, chooser=chooser)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            outcome = await session.prepare(
                ports.acknowledged,
                ports.instructions,
                report_condition=unexpected_condition
            )

            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual("interpretation_failed", outcome.code.value)
            interpretation_failure = chooser._conversation.last_failure

            self.assertIsInstance(interpretation_failure, InterpretationFailed)
            self.assertIn("InterpretationFailed", render(outcome.error))
            self.assertNotIn("PRIVATE_", outcome.message)
            self.assertNotIn("PRIVATE_", str(interpretation_failure))
            self.assertIn("PRIVATE_RETAINED_REPORT", owner.interpreter_diagnostics.content.decode())

            self.assertEqual(
                json.loads(owner.interpreter_diagnostics.content),
                json.loads(outcome.evidence.content)["interpreter_diagnostics"],
            )

            self.assertTrue(
                all(
                    isinstance(error, ModelReportedInterpretationProblem)
                    for (_, error) in interpretation_failure.failures
                )
            )

            self.assertEqual(2, len(peer.request_bodies))
            ports.allocate_reader.assert_not_called()
            ports.allocate_generator.assert_not_called()
            self.assertEqual([], ports.worker.events)

    async def test_oversized_report_is_corrected_by_utf8_bytes_before_capture(self) -> None:
        ports = SessionPorts()
        oversized_explanation = "é" * 1024 + "a"

        async def respond(_headers: object, raw: bytes) -> bytes:
            messages = json.loads(raw)["messages"]

            if messages[-2]["role"] == "tool":
                self.assertIn("2048 UTF-8 bytes", messages[-2]["content"])
                self.assertNotIn(oversized_explanation, messages[-2]["content"])

                return tool_reply(
                    "corrected",
                    "report_interpretation_problem",
                    {"issue": "other_input_problem", "message": "ADMITTED_MODEL_REPORT"},
                )

            return tool_reply(
                "oversized",
                "report_interpretation_problem",
                {"issue": "other_input_problem", "message": oversized_explanation},
            )

        async with TlsPeer("success", response_factory=respond) as peer:
            chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
            owner = ports.owner(chooser.run, chooser=chooser)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            outcome = await session.prepare(
                ports.acknowledged,
                ports.instructions,
                report_condition=unexpected_condition,
            )

            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual("interpretation_failed", outcome.code.value)
            self.assertEqual(2, len(peer.request_bodies))
            self.assertIn("ADMITTED_MODEL_REPORT", owner.interpreter_diagnostics.content.decode())
            self.assertNotIn(oversized_explanation, owner.interpreter_diagnostics.content.decode())
            self.assertEqual([], ports.worker.events)
            ports.allocate_generator.assert_not_called()

    async def test_maximum_utf8_report_is_retained_without_correction(self) -> None:
        """A full-byte report remains protected evidence without starting science."""
        ports = SessionPorts()
        model_explanation = "é" * 1024

        self.assertEqual(2048, len(model_explanation.encode("utf-8")))

        async def respond(_headers: object, _raw: bytes) -> bytes:
            return tool_reply(
                "report",
                "report_interpretation_problem",
                {"issue": "other_input_problem", "message": model_explanation},
            )

        async with TlsPeer("success", response_factory=respond) as peer:
            chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
            owner = ports.owner(chooser.run, chooser=chooser)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            outcome = await session.prepare(
                ports.acknowledged,
                ports.instructions,
                report_condition=unexpected_condition,
            )

            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual("interpretation_failed", outcome.code.value)
            self.assertEqual(1, len(peer.request_bodies))
            retained_diagnostics = json.dumps(json.loads(owner.interpreter_diagnostics.content), ensure_ascii=False)

            self.assertIn(model_explanation, retained_diagnostics)
            self.assertNotIn("PRIVATE_MODEL_KEY", retained_diagnostics)
            self.assertEqual([], ports.worker.events)
            ports.allocate_reader.assert_not_called()
            ports.allocate_generator.assert_not_called()

    async def test_real_rejection_is_corrected_in_the_same_conversation_before_one_generation(self):
        ports = SessionPorts()

        async def respond(_headers, raw):
            messages = json.loads(raw)["messages"]

            if messages[-2]["role"] == "tool":
                self.assertIn("count", messages[-2]["content"])
                self.assertEqual("fixture reasoning", messages[-3]["reasoning_content"])

                return tool_reply("corrected", "prepare_smiles", {"smiles": "CCl", "requested_count": 2})

            return tool_reply("invalid", "prepare_smiles", {"smiles": "CCl", "requested_count": 0})

        async with TlsPeer("success", response_factory=respond) as peer:
            chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
            session = ports.make_session(ports.owner(chooser.run, chooser=chooser))

            self.addAsyncCleanup(session.retire)

            handle = await session.prepare(
                ports.acknowledged,
                ports.instructions,
                report_condition=unexpected_condition
            )

            ports.generator.generate.assert_awaited_once_with(b"CCl", 2)
            observation = json.loads(handle.identity.content)["interpretation"]

            self.assertEqual(1, observation["visits"][-1]["corrections"])
            self.assertEqual(2, observation["visits"][-1]["turns_started"])
            self.assertEqual(2, len(peer.request_bodies))
            self.assertEqual([], ports.worker.events)

    async def test_model_reports_exhaust_ladder_without_disclosing_private_explanation(
        self,
    ) -> None:
        ports = SessionPorts()

        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"job": ["public", "input"]}}
        )

        report = "PRIVATE_SOURCE_EXCERPT " + "x" * 1500
        issues = iter(("source_unit_unclear", "other_input_problem"))

        async def respond(_headers: object, _raw: bytes) -> bytes:
            return tool_reply(
                "report",
                "report_interpretation_problem",
                {"issue": next(issues), "message": report}
            )

        async with TlsPeer("success", response_factory=respond) as peer:
            first = chat_endpoint(peer, identifier="first")
            unused = chat_endpoint(peer, identifier="unused")
            chooser = fixture_interpreter((first, unused), timeout_seconds=4)
            owner = ports.owner(chooser.run, chooser=chooser)
            session = ports.make_session(owner, reporting=reporting)

            self.addAsyncCleanup(session.retire)

            outcome = await session.prepare(
                ports.acknowledged,
                ports.instructions,
                report_condition=unexpected_condition
            )

            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual("interpretation_failed", outcome.code.value)
            interpretation_failure = chooser._conversation.last_failure

            self.assertIsInstance(interpretation_failure, InterpretationFailed)
            self.assertEqual(2, len(interpretation_failure.failures))

            self.assertTrue(
                all(
                    isinstance(error, ModelReportedInterpretationProblem)
                    for (_, error) in interpretation_failure.failures
                )
            )

            diagnostic = AttemptDiagnostic(ports.acknowledged, outcome.error, reporting=reporting)

            for job_projection in (
                diagnostic.job_text(ports.acknowledged, outcome_summary=outcome.message),
                json.dumps(diagnostic.job_diagnostic(ports.acknowledged)),
            ):
                self.assertNotIn("Specify angstrom", job_projection)
                self.assertIn("could not select molecular input", job_projection)
                self.assertIn("SMILES with an explicit conformer count", job_projection)
                self.assertNotIn("PRIVATE_SOURCE_EXCERPT", job_projection)
                self.assertNotIn("PRIVATE_MODEL_KEY", job_projection)
                self.assertNotIn("fixture reasoning", job_projection)
                self.assertNotIn("independently verified", job_projection)

            self.assertIn("InterpretationFailed", render(outcome.error))
            self.assertNotIn("PRIVATE_SOURCE_EXCERPT", outcome.message)
            self.assertNotIn("PRIVATE_SOURCE_EXCERPT", str(interpretation_failure))
            self.assertIn("PRIVATE_SOURCE_EXCERPT", owner.interpreter_diagnostics.content.decode())
            self.assertNotIn("PRIVATE_MODEL_KEY", owner.interpreter_diagnostics.content.decode())

            self.assertEqual(
                json.loads(owner.interpreter_diagnostics.content),
                json.loads(outcome.evidence.content)["interpreter_diagnostics"],
            )

            self.assertEqual(2, len(peer.request_bodies))
            self.assertNotIn("PRIVATE_SOURCE_EXCERPT", peer.request_bodies[1].decode())
            self.assertEqual([], ports.worker.events)
            ports.allocate_generator.assert_not_called()
            ports.uploads.acquire.assert_not_awaited()
            self.assertTrue(first.retirement_confirmed and unused.retirement_confirmed)

    async def test_endpoint_refusal_supersedes_previous_input_advice(self) -> None:
        """An unavailable service gives no basis to recommend changing input units."""
        ports = SessionPorts()

        async def respond(_headers: object, _raw: bytes) -> bytes:
            return tool_reply(
                "report",
                "report_interpretation_problem",
                {"issue": "source_unit_unclear", "message": "PRIVATE_SOURCE_EXCERPT"},
            )

        async with TlsPeer("success", response_factory=respond) as first, TlsPeer("success", response_status=403) as last:
            chooser = fixture_interpreter(
                (chat_endpoint(first, identifier="first"), chat_endpoint(last, identifier="last")),
                timeout_seconds=4,
            )

            owner = ports.owner(chooser.run, chooser=chooser)

            reporting = ReportingSettings.from_config(
                {"logging": {"level": "INFO"}, "diagnostics": {"job": ["public", "input", "external"]}}
            )

            session = ports.make_session(owner, reporting=reporting)

            self.addAsyncCleanup(session.retire)

            outcome = await session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)
            diagnostic = AttemptDiagnostic(ports.acknowledged, outcome.error, reporting=reporting)

            text = diagnostic.job_text(
                ports.acknowledged,
                outcome_summary=outcome.message,
                primary_failure_explained=outcome.primary_failure_explained,
            )

            self.assertEqual((1, 1), (len(first.requests), len(last.requests)))
            self.assertIn("interpretation service rejected", text.splitlines()[0])
            self.assertEqual(1, text.count("interpretation service rejected"))
            self.assertIn(outcome.error.occurrence, text)
            self.assertIn("Prediction did not run", text)
            self.assertNotIn("Specify angstrom", text)
            self.assertNotIn("Specify angstrom", json.dumps(diagnostic.job_diagnostic(ports.acknowledged)))
            self.assertNotIn("PRIVATE_SOURCE_EXCERPT", text)
            self.assertNotIn("PRIVATE_SOURCE_EXCERPT", json.dumps(diagnostic.job_diagnostic(ports.acknowledged)))
            self.assertEqual([], ports.worker.events)

    async def test_expected_reader_rejection_returns_only_its_safe_reason(self) -> None:
        ports = SessionPorts()
        failure = InputRejected("Cannot select those records.", diagnostic="PRIVATE reader dump")
        ports.reader.read.side_effect = failure

        async def respond(_headers, raw):
            messages = json.loads(raw)["messages"]

            if messages[-2]["role"] == "tool":
                self.assertNotIn("PRIVATE", json.dumps(messages))
                self.assertEqual(messages[-2]["content"].splitlines()[0], str(failure))

                return tool_reply(
                    "report",
                    "report_interpretation_problem",
                    {"issue": "record_selection_unclear", "message": "The selected records could not be read."},
                )

            return tool_reply(
                "prepare",
                "prepare_upload",
                {
                    "upload_ref": ports.uploads.acquire.return_value.upload_ref,
                    "source_format": "xyz",
                    "source_unit": "angstrom",
                    "selection": [1],
                    "alternate_location": None,
                },
            )

        async with TlsPeer("success", response_factory=respond) as peer:
            chooser = fixture_interpreter((chat_endpoint(peer),), timeout_seconds=2)
            owner = ports.owner(chooser.run, chooser=chooser)
            session = ports.make_session(owner)

            self.addAsyncCleanup(session.retire)

            outcome = await session.prepare(
                ports.acknowledged,
                ports.instructions,
                report_condition=unexpected_condition
            )

            self.assertIsInstance(outcome, AnalysisFailure)
            self.assertEqual("interpretation_failed", outcome.code.value)
            interpretation_failure = chooser._conversation.last_failure

            self.assertIsInstance(interpretation_failure, InterpretationFailed)
            self.assertIn("InterpretationFailed", render(outcome.error))
            private = json.loads(owner.interpreter_diagnostics.content)

            self.assertEqual(private, json.loads(outcome.evidence.content)["interpreter_diagnostics"])

            self.assertIn(1, [entry.get("turn_index") for entry in private])
            self.assertIn(str(failure), json.dumps(private))
            self.assertIn("PRIVATE reader dump", json.dumps(private))
            self.assertNotIn("PRIVATE reader dump", str(interpretation_failure))
            self.assertNotIn("PRIVATE reader dump", outcome.message)
            ports.reader.retire.assert_awaited_once()
            self.assertEqual([], ports.worker.events)

    async def test_operational_generation_failure_cannot_become_model_correction_or_fallback(
        self,
    ):
        ports = SessionPorts()
        failure = OSError("PRIVATE native worker crash")
        ports.generator.generate.side_effect = failure

        async def respond(_headers, _raw):
            return tool_reply(
                "prepare",
                "prepare_smiles",
                {"smiles": "CCl", "requested_count": 2},
            )

        async with TlsPeer("success", response_factory=respond) as peer:
            chooser = fixture_interpreter(
                (
                    chat_endpoint(peer, identifier="first"),
                    chat_endpoint(peer, identifier="unused"),
                ),
                timeout_seconds=4,
            )

            session = ports.make_session(ports.owner(chooser.run, chooser=chooser))

            self.addAsyncCleanup(session.retire)

            with self.assertRaises(OSError) as caught:
                await session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)

            self.assertIs(caught.exception, failure)
            self.assertEqual(1, len(peer.request_bodies))
            ports.generator.retire.assert_awaited_once()
            self.assertEqual([], ports.worker.events)
