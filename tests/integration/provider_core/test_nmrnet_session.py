"""NMRNet sessions preserve scientific inputs through live ownership and handoff.

Science, retirement and relay handoff are recording ports. The final case also
sends its exact handed-off body through real signed TLS, as a separate receiving
proof. It does not qualify a running relay, real workers or Engine retirement.
"""

import asyncio
import base64
import copy
import hashlib
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from nmr_diagnostics import DiagnosticSnapshot, Sensitive, Sensitivity, render

from tests.fakes.api import api
from tests.fakes.api_tls import api_tls_peer
from tests.fakes.attempt_store import admission, record, scope
from tests.fakes.attempts import complete_response, observation, progress_response, start_response
from tests.fakes.checkpoint_execution import RecordingDelivery
from tests.fakes.execution import unexpected_condition
from tests.fakes.job_input import facts, response
from tests.integration.nmrnet.retirement_ports import retire_worker_channel
from tests.integration.nmrnet.session_ports import CoordinateJsonPreparation, RecordingPredictionCall

from nmrnet_provider.input_geometry import InputRejected, prepare_json
from nmrnet_provider.input_preparation import InputSelectionTimeLimit, InputWorkerCallLimit, PreparationRetirementFailed

from nmrnet_provider.interpreter import (
    InterpreterEvidence,
    InspectionUnavailable,
    ModelReportedInputProblem,
    _InputProblemReport,
)

from nmrnet_provider.prepared_input import OutputSettings, PreparedJobInput
from nmrnet_provider.result import MAX_RESULT_BYTES, ResultPlan, ResultRejected

from nmrnet_provider.session import (
    NMRNetSession,
    PreparationEvidenceFailed,
    ResultAssemblyFailed,
    SessionRetirementFailed,
)

from provider_core.analysis import AnalysisFailure, AnalysisOutcomeUnresolved, PreparedAnalysis

from provider_core.attempt_record import (
    MAX_EVIDENCE_BYTES,
    acknowledge_start,
)

from provider_core.controller import AttemptController, LiveStartPolicy
from provider_core.chat_errors import ChatFailed
from provider_core.conversation_errors import ConversationFailed
from provider_core.execution import ExecutionStopped
from provider_core.diagnostic_reporting import AttemptDiagnostic, ReportingSettings

from provider_core.interpreter import (
    InterpretationFailed,
    InterpretationInputRejected,
    ModelReportedInterpretationProblem,
)

from provider_core.ownership import AttemptClaims
from provider_core.producer_checkpoint import DeliveryAcceptedCheckpoint
from provider_core.result_verbosity import ResultVerbosity
from provider_core.transport import HttpTransport
from provider_core.validation.upstream.nmr.v1.job_input import verify_job_input

RAW = b'{"atoms":["H"],"coordinates":[[0,0,0]],"coordinate_unit":"angstrom"}'


class ScientificWorker:
    def __init__(self, artifacts, runtime):
        (self.artifacts, self.runtime) = (artifacts, runtime)
        self.events = []
        self.handle = object()

    async def prepare(self, raw_requests):
        self.events.append("prepare")
        self.requests = raw_requests

        return self.handle

    async def execute(self, handle):
        if handle is not self.handle:
            raise AssertionError("Wrong worker handle")

        self.events.append("execute")

        # repo-check: allow-tuple-generator -- ResultPlan.finish rejects outcome batches that are not tuples; proof=nmrnet_provider/result.py::ResultPlan.finish.
        outcomes = tuple(self.outcome(raw)[0] for raw in self.requests)

        for (ordinal, outcome) in enumerate(outcomes, 1):
            for prediction in outcome["prediction"]["predictions"]:
                prediction["shift_ppm"] = float(ordinal)

        return outcomes

    def outcome(self, raw):
        atoms = json.loads(raw)["atoms"]
        artifacts = copy.deepcopy(self.artifacts)
        artifacts["elements"] = {head: value for (head, value) in artifacts["elements"].items() if head in atoms}

        return (
            {
                "request_sha256": hashlib.sha256(raw).hexdigest(),
                "prediction": {
                    "unit": "ppm",
                    "predictions": [
                        {"atom_index": index, "element": atom, "shift_ppm": 1.2}
                        for (index, atom) in enumerate(atoms)
                        if atom in {"H", "C"}
                    ],
                },
                "provenance": {"artifacts": artifacts, "runtime": copy.deepcopy(self.runtime)},
                "private_warnings": [],
            },
        )

    def close(self):
        self.events.append("close")

    async def wait_closed(self):
        self.events.append("closed")


class HostOwner:
    def __init__(self):
        self.confirmed = False
        self.failure = None

    async def retire(self):
        if self.failure is not None:
            raise self.failure

        self.confirmed = True

    async def retire_channel(self, worker):
        return await retire_worker_channel(worker, self)


class NMRNetSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        member = {"archive_sha256": "a" * 64, "member": "fixture", "size": 1, "sha256": "b" * 64}
        artifacts = {"dictionary": member, "elements": {"H": {"checkpoint": member, "scaler": member}}}
        runtime = {"python": "3.12.12", "installed_distributions": {"scikit-learn": "1.8.0"}}
        self.worker = ScientificWorker(artifacts, runtime)
        self.host = HostOwner()
        self.allocate_prediction = AsyncMock(return_value=(self.worker, self.host, self.worker.runtime))
        self.prediction = await RecordingPredictionCall(self.allocate_prediction).start()

        self.addAsyncCleanup(self.prediction.close)
        self.session = self.make_session()
        self.pending = replace(record(), input=facts(RAW))
        self.acknowledged = acknowledge_start(self.pending, admission())
        self.instructions = verify_job_input(response(RAW), feed=facts(RAW))

    def make_session(self, preparation=None, *, reporting=None, diagnostic_secrets=()):
        if preparation is None:
            preparation = CoordinateJsonPreparation()

        if isinstance(preparation, Mock):
            preparation.input_diagnostics = ()

        self.new_input_preparation = Mock(return_value=preparation)

        return NMRNetSession(
            prediction=self.prediction,
            execution_identity={"image_id": "fixture"},
            selected_artifacts=self.worker.artifacts,
            new_input_preparation=self.new_input_preparation,
            reporting=reporting,
            diagnostic_secrets=diagnostic_secrets,
        )

    async def test_session_reuses_started_prediction_without_loading_heads_during_preparation(self):
        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None
        preparation.prepare.return_value = PreparedJobInput((prepare_json(RAW),), "direct_coordinate_json")
        self.session = self.make_session(preparation)

        self.allocate_prediction.assert_awaited_once_with()
        self.new_input_preparation.assert_not_called()
        await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)
        self.new_input_preparation.assert_called_once_with(self.acknowledged)

        preparation.prepare.assert_awaited_once_with(
            self.instructions,
            require_execution=unexpected_condition.require_execution
        )

        self.allocate_prediction.assert_awaited_once_with()
        self.assertEqual([], self.worker.events)
        await self.session.retire()

    async def test_preparation_owner_supplies_one_ordered_batch_and_retires_with_session(self):
        first = prepare_json(RAW)
        second = prepare_json(b'{"atoms":["H"],"coordinates":[[1,2,3]],"coordinate_unit":"angstrom"}')
        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None
        preparation.prepare.return_value = PreparedJobInput((second, first), "xyz")
        self.session = self.make_session(preparation)

        handle = object()

        with patch.object(self.worker, "prepare", new=AsyncMock(return_value=handle)) as dispatch:
            candidate = await self.session.prepare(
                self.acknowledged,
                self.instructions,
                report_condition=unexpected_condition
            )

            dispatch.assert_not_awaited()

            with (
                patch.object(self.worker, "execute", side_effect=RuntimeError("fixture stops after dispatch")),
                self.assertRaises(AnalysisOutcomeUnresolved),
            ):
                await self.session.execute(candidate, report_condition=unexpected_condition)

        preparation.prepare.assert_awaited_once_with(
            self.instructions,
            require_execution=unexpected_condition.require_execution
        )

        dispatch.assert_awaited_once_with((second.request_bytes, first.request_bytes))
        retained = json.loads(candidate.identity.content)["geometries"]

        self.assertEqual(
            [
                hashlib.sha256(item.request_bytes).hexdigest()
                for item in (second, first)
            ],
            [
                item["request_sha256"]
                for item in retained
            ],
        )

        await self.session.retire()
        preparation.retire.assert_awaited_once_with()
        self.assertFalse(self.host.confirmed)

    async def test_preparation_cleanup_failure_keeps_the_resident_model_owned_by_provider(self):
        failure = OSError("private source cleanup evidence")
        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None
        preparation.prepare.return_value = PreparedJobInput((prepare_json(RAW),), "direct_coordinate_json")
        preparation.retire.side_effect = failure
        self.session = self.make_session(preparation)

        await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        with self.assertRaises(SessionRetirementFailed) as caught:
            await self.session.retire()

        self.assertEqual(caught.exception.failures, (("input_retirement", failure),))
        self.assertFalse(self.host.confirmed)
        self.assertEqual([], self.worker.events)

    async def test_retirement_during_input_preparation_prevents_scientific_dispatch(self):
        await self.assert_late_input_blocked(rejection=None)

    async def test_input_rejection_after_retirement_cannot_become_a_job_outcome(self):
        await self.assert_late_input_blocked(
            rejection=InputRejected("Cannot read selected record: its atom count is missing.")
        )

    async def test_interpreter_refusal_after_retirement_cannot_become_a_job_outcome(self):
        for rejection in (InterpretationInputRejected("PRIVATE CONTEXT LIMIT"), InterpretationFailed((), ())):
            with self.subTest(rejection=type(rejection).__name__):
                await self.assert_late_input_blocked(rejection=rejection)

    async def assert_late_input_blocked(self, *, rejection):
        (entered, release) = (asyncio.Event(), asyncio.Event())

        async def prepare(_instructions, *, require_execution):
            require_execution()
            entered.set()
            await release.wait()

            if rejection is not None:
                raise rejection

            return PreparedJobInput((prepare_json(RAW),), "xyz")

        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None
        preparation.prepare.side_effect = prepare
        self.session = self.make_session(preparation)

        task = asyncio.create_task(
            self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)
        )

        await entered.wait()
        await self.session.retire()
        release.set()

        with self.assertRaisesRegex(ValueError, "retirement"):
            await task

        self.assertEqual([], self.worker.events)
        self.allocate_prediction.assert_awaited_once_with()

    async def test_identity_capacity_stops_dispatch_even_when_the_whole_result_fits(self):
        """Inject a planned batch at the binding seam; this does not qualify batch execution."""

        raw = (
            json
            .dumps(
                {"coordinate_unit": "angstrom", "atoms": ["O"] * 128, "coordinates": [[0, 0, 0]] * 128}
            )
            .encode()
        )

        geometry = replace(
            prepare_json(raw),
            source_position_kind="atom_id",
            # repo-check: allow-tuple-generator -- The fixture preserves tuple-valued source positions for each ordered geometry; proof=nmrnet_provider/input_geometry.py::PreparedGeometry.
            source_positions=tuple(
                (2**53 - 1 - index)
                for index in range(128)
            ),
        )

        # repo-check: allow-tuple-generator -- PreparedJobInput freezes ordered geometries as a tuple; proof=nmrnet_provider/prepared_input.py::PreparedJobInput.
        geometries = tuple(replace(geometry, source_record_number=index) for index in range(1, 113))

        plan = ResultPlan(
            PreparedJobInput(geometries, "mol2"),
            job_ref=self.instructions.job_ref,
            execution_attempt_ref=self.acknowledged.admission.execution_attempt_ref,
            input_fingerprint=self.instructions.identity.input_fingerprint,
            execution_identity={"image_id": "fixture"},
            selected_artifacts=self.worker.artifacts,
            runtime_expectations=self.worker.runtime,
        )

        self.assertGreater(len(plan.prepared_identity), MAX_EVIDENCE_BYTES)
        self.assertLessEqual(plan.maximum_result_bytes, MAX_RESULT_BYTES)

        with (
            patch("nmrnet_provider.session.ResultPlan", return_value=plan),
            self.assertRaises(PreparationEvidenceFailed),
        ):
            await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertEqual([], self.worker.events)
        await self.session.retire()
        self.assertFalse(self.host.confirmed)

    async def test_result_capacity_returns_actionable_failure_before_prediction(self):
        raw = (
            json
            .dumps(
                {"coordinate_unit": "angstrom", "atoms": ["H"] * 128, "coordinates": [[0, 0, 0]] * 128}
            )
            .encode()
        )

        geometry = prepare_json(raw)
        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None
        preparation.prepare.return_value = PreparedJobInput((geometry,) * 128, "direct_coordinate_json")
        session = self.make_session(preparation)
        outcome = await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertIs(type(outcome), AnalysisFailure)
        self.assertEqual("result_size_limit", outcome.code.value)
        self.assertIn("did not run", outcome.message)
        self.assertIn("may exceed", outcome.message)
        self.assertEqual([], self.worker.events)
        await session.retire()
        self.assertFalse(self.host.confirmed)

    async def test_other_result_rejection_remains_internal(self):
        with (
            patch("nmrnet_provider.session.ResultPlan", side_effect=ResultRejected("structural failure")),
            self.assertRaisesRegex(ResultRejected, "structural failure"),
        ):
            await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertEqual([], self.worker.events)
        await self.session.retire()

    async def test_interpreter_diagnostics_share_the_existing_total_identity_capacity(self):
        preparation = AsyncMock()
        history = [{"endpoint_index": 0, "failure": {"message": "bounded cause " * MAX_EVIDENCE_BYTES}}]
        preparation.interpreter_diagnostics = InterpreterEvidence(json.dumps(history).encode(), ())
        preparation.prepare.return_value = PreparedJobInput((prepare_json(RAW),), "xyz")
        session = self.make_session(preparation)

        with self.assertRaises(PreparationEvidenceFailed) as caught:
            await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertEqual(caught.exception.document["interpreter_diagnostics"], history)
        self.assertEqual([], self.worker.events)
        await session.retire()
        self.assertFalse(self.host.confirmed)

    async def test_exact_handle_is_consumed_and_model_retirement_belongs_to_provider(self):
        handle = await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertIs(type(handle), PreparedAnalysis)
        self.assertEqual("nmrnet.prepared_input.v1", handle.identity.schema_id)
        candidate = json.loads(handle.identity.content)

        self.assertEqual(hashlib.sha256(RAW).hexdigest(), candidate["geometries"][0]["request_sha256"])
        self.assertEqual([], self.worker.events)
        self.assertNotIn("prepared_request", candidate["geometries"][0])

        with self.assertRaises(ValueError):
            await self.session.execute(object(), report_condition=unexpected_condition)

        with self.assertRaises(ValueError):
            await self.session.execute(PreparedAnalysis(handle.identity), report_condition=unexpected_condition)

        outcome = await self.session.execute(handle, report_condition=unexpected_condition)

        self.assertEqual(json.loads(outcome.result.content)["geometries"][0]["prepared_request"], json.loads(RAW))

        with self.assertRaises(ValueError):
            await self.session.execute(handle, report_condition=unexpected_condition)

        self.host.failure = RuntimeError("private host evidence")

        await self.session.retire()
        self.assertFalse(self.host.confirmed)

        with self.assertRaises(BaseExceptionGroup) as caught:
            await self.prediction.close()

        self.assertIs(caught.exception.exceptions[0], self.host.failure)
        self.host.failure = None

        await self.prediction.close()
        self.assertTrue(self.host.confirmed)
        self.assertEqual(1, self.worker.events.count("execute"))

    async def test_low_output_does_not_bypass_private_identity_capacity_or_start_prediction(self):
        raw = RAW
        verified = verify_job_input(response(raw), feed=facts(raw))
        acknowledged = acknowledge_start(replace(record(), input=facts(raw)), admission())

        manifest = {
            f"tools/module_{index}.py": {"sha256": "a" * 64, "size": index}
            for index in range(MAX_EVIDENCE_BYTES // 80)
        }

        self.session = NMRNetSession(
            prediction=self.prediction,
            execution_identity={"image_id": "fixture", "tool_sources": manifest},
            selected_artifacts=self.worker.artifacts,
            new_input_preparation=lambda _job: CoordinateJsonPreparation(
                output=OutputSettings(verbosity=ResultVerbosity.LOW)
            ),
        )

        with self.assertRaises(PreparationEvidenceFailed) as caught:
            await self.session.prepare(acknowledged, verified, report_condition=unexpected_condition)

        self.assertGreater(len(json.dumps(caught.exception.document)), MAX_EVIDENCE_BYTES)
        self.assertEqual([], self.worker.events)
        await self.session.retire()
        self.assertFalse(self.host.confirmed)

    async def test_bad_input_rejects_before_worker_and_cannot_be_retried(self):
        raw = b'{"atoms":'
        acknowledged = acknowledge_start(replace(record(), input=facts(raw)), admission())

        outcome = await self.session.prepare(
            acknowledged,
            verify_job_input(response(raw), feed=facts(raw)),
            report_condition=unexpected_condition
        )

        self.assertIsInstance(outcome, AnalysisFailure)
        self.assertEqual("invalid_input", outcome.code.value)
        self.assertEqual([], self.worker.events)

        with self.assertRaises(ValueError):
            await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        await self.session.retire()
        self.assertFalse(self.host.confirmed)
        self.allocate_prediction.assert_awaited_once_with()

    async def test_reader_diagnostic_is_retained_privately_with_expected_input_failure(self):
        preparation = AsyncMock()
        history = [{"endpoint_index": 0, "failure": {"type": "ChatFailed", "reason": "request_limit"}}]
        preparation.interpreter_diagnostics = InterpreterEvidence(json.dumps(history).encode(), ())

        refusal = InputRejected("Cannot read selected record: missing atoms.", diagnostic="private native canary")
        refusal.__cause__ = ValueError("private decoder detail")
        preparation.prepare.side_effect = refusal

        reporting = ReportingSettings.from_config(
            {
                "logging": {"level": "INFO"},
                "diagnostics": {
                    "operator": ["public", "input", "operator", "external"],
                    "job": ["public", "input", "external"],
                },
            }
        )

        session = self.make_session(preparation, reporting=reporting)
        outcome = await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertIsInstance(outcome, AnalysisFailure)
        self.assertNotIn("private native", outcome.message)
        captured = outcome.error
        bound = AttemptDiagnostic(self.acknowledged, captured, reporting=reporting)
        private = bound.operator_payload(
            self.acknowledged,
            outcome_summary=outcome.message,
            failure_code=outcome.code.value,
            maximum_bytes=MAX_EVIDENCE_BYTES,
        ).decode()

        self.assertIn("private native canary", private)
        self.assertIn("private decoder detail", private)
        self.assertEqual(history, json.loads(outcome.evidence.content)["interpreter_diagnostics"])
        self.assertNotIn("private native canary", render(captured))

        text = bound.job_text(self.acknowledged, outcome_summary=outcome.message)

        self.assertIn("missing atoms", text)

        for surface in (text, json.dumps(bound.job_diagnostic(self.acknowledged))):
            self.assertNotIn("private native canary", surface)
            self.assertNotIn("private decoder detail", surface)

        self.assertNotIn(
            "private native canary",
            render(captured, allowed=frozenset({Sensitivity.INPUT, Sensitivity.OPERATOR}))
        )

        self.assertEqual([], self.worker.events)
        await session.retire()

    async def test_typed_interpreter_categories_reach_only_selected_final_sinks(self):
        operator = Sensitive("OPERATOR_CATEGORY_CANARY", Sensitivity.OPERATOR)
        external = Sensitive("EXTERNAL_CATEGORY_CANARY", Sensitivity.EXTERNAL)
        secret = Sensitive("SECRET_CATEGORY_CANARY", Sensitivity.SECRET)
        diagnostic = DiagnosticSnapshot.from_message(t"Interpreter evidence: {operator=}; {external=}; {secret=}")
        history = InterpreterEvidence(b'[{"private_record":"RAW_RECORD_CANARY"}]', (diagnostic,))

        for names in ((), ("input",), ("operator",), ("external",), ("input", "operator", "external")):
            with self.subTest(categories=names):
                reporting = ReportingSettings.from_config(
                    {
                        "logging": {"level": "WARNING"},
                        "diagnostics": {
                            "operator": ["public", *names],
                            "job": ["public", *(["input"] if "input" in names else [])],
                            "model": ["public", *names],
                        },
                    }
                )

                preparation = AsyncMock()
                preparation.interpreter_diagnostics = history

                preparation.prepare.side_effect = InputRejected(
                    "Cannot read selected input.",
                    diagnostic="NATIVE_EXTERNAL_CANARY"
                )

                session = self.make_session(preparation, reporting=reporting)

                outcome = await session.prepare(
                    self.acknowledged,
                    self.instructions,
                    report_condition=unexpected_condition
                )

                self.assertIs(outcome.reporting, reporting)

                self.assertEqual(
                    "RAW_RECORD_CANARY",
                    json.loads(outcome.evidence.content)["interpreter_diagnostics"][0]["private_record"],
                )

                bound = AttemptDiagnostic(self.acknowledged, outcome.error, reporting=reporting)

                surfaces = (
                    ("job", bound.job_text(self.acknowledged, outcome_summary=outcome.message)),
                    ("job", json.dumps(bound.job_diagnostic(self.acknowledged))),
                    (
                        "operator",
                        bound
                        .operator_payload(
                            self.acknowledged,
                            outcome_summary=outcome.message,
                            failure_code=outcome.code.value,
                            maximum_bytes=MAX_EVIDENCE_BYTES,
                        )
                        .decode(),
                    ),
                )

                for (destination, surface) in surfaces:
                    permitted = names if destination == "operator" else tuple(name for name in names if name == "input")

                    self.assertEqual("input" in permitted, self.instructions.identity.input_fingerprint in surface)
                    self.assertEqual("operator" in permitted, "OPERATOR_CATEGORY_CANARY" in surface)
                    self.assertEqual("external" in permitted, "EXTERNAL_CATEGORY_CANARY" in surface)

                    self.assertEqual(
                        ("input" in permitted) and ("external" in permitted),
                        "NATIVE_EXTERNAL_CANARY" in surface
                    )

                    self.assertNotIn("SECRET_CATEGORY_CANARY", surface)
                    self.assertNotIn("RAW_RECORD_CANARY", surface)

                self.assertEqual([], self.worker.events)
                await session.retire()

    async def test_large_admitted_native_record_is_separate_from_bounded_diagnostic_capture(self):
        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None
        native = "NATIVE_START" + "x" * 12000 + "NATIVE_END"
        preparation.prepare.side_effect = InputRejected("Cannot read selected input.", diagnostic=native)
        session = self.make_session(preparation)
        outcome = await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertEqual(native, json.loads(outcome.evidence.content)["diagnostic"])
        self.assertNotIn("NATIVE_START", render(outcome.error))
        self.assertEqual([], self.worker.events)
        await session.retire()

    async def test_interpretation_failure_preserves_original_visits_reports_and_corrections(self):
        report = ModelReportedInputProblem(_InputProblemReport("other_input_problem", "PRIVATE MOLECULE"))
        handoff = ModelReportedInterpretationProblem(model_summary="PRIVATE SUMMARY")
        handoff.__cause__ = report
        later_report = ModelReportedInputProblem(_InputProblemReport("source_unit_unclear", "PRIVATE UNIT"))
        later_handoff = ModelReportedInterpretationProblem(model_summary="PRIVATE LATER SUMMARY")
        later_handoff.__cause__ = later_report
        another = ModelReportedInterpretationProblem(model_summary="SECOND PRIVATE SUMMARY")
        another.__cause__ = report
        forged = ModelReportedInterpretationProblem(model_summary="FORGED SUMMARY")
        forged.__cause__ = RuntimeError("FORGED CAUSE")
        operational = RuntimeError("PRIVATE OPERATIONAL FAILURE")

        cases = (
            ((1, operational), (2, handoff)),
            ((1, handoff), (2, later_handoff), (2, operational)),
            ((1, later_handoff), (2, handoff)),
            ((1, handoff), (2, operational)),
            ((1, handoff), (1, another)),
            ((1, forged),),
            ((1, report),),
            (),
        )

        correction = RuntimeError("PRIVATE CORRECTION FAILURE")
        corrections = ((1, correction),)

        for failures in cases:
            with self.subTest(failures=failures):
                failure = InterpretationFailed(failures, corrections)
                preparation = AsyncMock()

                diagnostics = InterpreterEvidence(
                    b'{"private": "PRIVATE EVIDENCE"}',
                    (DiagnosticSnapshot.from_message("Interpreter correction retained."),),
                )

                preparation.interpreter_diagnostics = diagnostics
                preparation.prepare.side_effect = failure

                reporting = ReportingSettings.from_config(
                    {"logging": {"level": "WARNING"}, "diagnostics": {"job": ["public"]}}
                )

                session = self.make_session(preparation, reporting=reporting)

                outcome = await session.prepare(
                    self.acknowledged,
                    self.instructions,
                    report_condition=unexpected_condition
                )

                self.assertIsInstance(outcome, AnalysisFailure)
                self.assertEqual("interpretation_failed", outcome.code.value)
                self.assertIs(outcome.reporting, reporting)

                self.assertEqual(
                    json.loads(diagnostics.content),
                    json.loads(outcome.evidence.content)["interpreter_diagnostics"]
                )

                self.assertIn("InterpretationFailed", render(outcome.error))
                self.assertNotIn("PRIVATE MOLECULE", outcome.message)
                self.assertIs(failure.failures, failures)
                self.assertIs(failure.correction_failures, corrections)
                self.assertIs(handoff.__cause__, report)
                self.assertIs(later_handoff.__cause__, later_report)
                self.assertIs(preparation.interpreter_diagnostics, diagnostics)
                self.assertEqual([], self.worker.events)
                self.allocate_prediction.assert_awaited_once_with()

                with self.assertRaises(ValueError):
                    await session.execute(object(), report_condition=unexpected_condition)

                await session.retire()
                preparation.retire.assert_awaited_once_with()
                self.assertFalse(self.host.confirmed)

    async def test_plain_interpreter_input_refusal_is_terminal_before_prediction(self):
        failure = InterpretationInputRejected("PRIVATE CONTEXT LIMIT")
        preparation = AsyncMock()
        history = InterpreterEvidence(b'{"event":"input_refused"}', ())
        preparation.interpreter_diagnostics = history
        preparation.prepare.side_effect = failure

        reporting = ReportingSettings.from_config(
            {
                "logging": {"level": "WARNING"},
                "diagnostics": {"job": ["public", "input"]},
            }
        )

        session = self.make_session(preparation, reporting=reporting)
        outcome = await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertIsInstance(outcome, AnalysisFailure)
        self.assertEqual("interpretation_failed", outcome.code.value)
        self.assertIs(outcome.reporting, reporting)
        self.assertEqual(json.loads(history.content), json.loads(outcome.evidence.content)["interpreter_diagnostics"])
        self.assertNotIn("PRIVATE CONTEXT LIMIT", outcome.message)
        bound = AttemptDiagnostic(self.acknowledged, outcome.error, reporting=reporting)

        self.assertNotIn("PRIVATE CONTEXT LIMIT", bound.job_text(self.acknowledged, outcome_summary=outcome.message))
        self.assertNotIn("PRIVATE CONTEXT LIMIT", json.dumps(bound.job_diagnostic(self.acknowledged)))
        self.assertIn("InterpretationInputRejected", render(outcome.error))
        self.assertEqual([], self.worker.events)

        with self.assertRaises(ValueError):
            await session.execute(object(), report_condition=unexpected_condition)

        with self.assertRaises(ValueError):
            await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        await session.retire()
        preparation.retire.assert_awaited_once_with()
        self.assertFalse(self.host.confirmed)
        self.allocate_prediction.assert_awaited_once_with()

    async def test_known_input_refusal_survives_failed_cleanup_and_same_owner_retirement_retry(self) -> None:
        rejected = ChatFailed("http_status", "PRIVATE_RESPONSE")
        service_failure = InterpretationFailed(((1, ConversationFailed("No successor", cause=rejected)),), ())

        reporting = ReportingSettings.from_config({
            "logging": {"level": "INFO"},
            "diagnostics": {
                "operator": ["public", "input", "operator", "external"],
                "job": ["public", "input", "external"],
            },
        })

        for (refusal, code) in (
            (InputRejected("No usable geometry was selected."), "invalid_input"),
            (InterpretationInputRejected("The input exceeds the interpreter budget."), "interpretation_failed"),
            (InterpretationFailed((), ()), "interpretation_failed"),
            (service_failure, "interpretation_failed"),
        ):
            with self.subTest(refusal=type(refusal).__name__):
                cleanup = OSError("PRIVATE_CLEANUP")
                preparation = AsyncMock()
                preparation.interpreter_diagnostics = InterpreterEvidence(b'{"event":"input_refused"}', ())

                preparation.prepare.side_effect = PreparationRetirementFailed(
                    (("interpreter_retirement", cleanup),),
                    operation_failure=refusal,
                )

                preparation.retire.side_effect = [cleanup, None]
                session = self.make_session(preparation, reporting=reporting)

                outcome = await session.prepare(
                    self.acknowledged,
                    self.instructions,
                    report_condition=unexpected_condition
                )

                self.assertIsInstance(outcome, AnalysisFailure)
                self.assertEqual(code, outcome.code.value)
                self.assertIn(type(refusal).__name__, render(outcome.error))
                self.assertEqual([], self.worker.events)

                bound = AttemptDiagnostic(self.acknowledged, outcome.error, reporting=reporting)

                message = bound.job_text(
                    self.acknowledged,
                    outcome_summary=outcome.message,
                    primary_failure_explained=outcome.primary_failure_explained,
                )

                self.assertIn("PRIVATE_CLEANUP", render(outcome.error, allowed=frozenset(Sensitivity)))
                self.assertNotIn("PRIVATE_CLEANUP", message)
                self.assertNotIn("PRIVATE_CLEANUP", json.dumps(bound.job_diagnostic(self.acknowledged)))
                self.assertEqual(int(refusal is service_failure), message.count("interpretation service rejected"))

                with self.assertRaises(SessionRetirementFailed) as caught:
                    await session.retire()

                self.assertEqual((("input_retirement", cleanup),), caught.exception.failures)
                await session.retire()
                self.assertEqual(2, preparation.retire.await_count)
                preparation.prepare.assert_awaited_once()

    async def test_cancelled_or_grouped_interpreter_failure_stays_operational(self):
        failures = (
            asyncio.CancelledError(),
            ExceptionGroup(
                "Independent preparation failures",
                [
                    InterpretationFailed((), ()),
                    RuntimeError("PRIVATE OPERATIONAL FAILURE"),
                ],
            ),
            *(
                PreparationRetirementFailed(
                    (("input_retirement", OSError("Unconfirmed cleanup")),),
                    operation_failure=operation_failure,
                )
                for operation_failure in (
                    None,
                    asyncio.CancelledError(),
                    InputWorkerCallLimit(maximum_calls=1, calls_started=1),
                    RuntimeError("Unclassified operation failure"),
                    ExceptionGroup(
                        "Independent failures",
                        [InterpretationFailed((), ()), RuntimeError("Unknown effect")]
                    ),
                )
            ),
        )

        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                preparation = AsyncMock()
                history = InterpreterEvidence(b'{"event":"interrupted"}', ())
                preparation.interpreter_diagnostics = history
                preparation.prepare.side_effect = failure
                session = self.make_session(preparation)

                with self.assertRaises(type(failure)) as caught:
                    await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

                self.assertIs(caught.exception, failure)
                self.assertIs(preparation.interpreter_diagnostics, history)
                self.assertEqual([], self.worker.events)
                await session.retire()
                preparation.retire.assert_awaited_once_with()
                self.assertFalse(self.host.confirmed)

        self.allocate_prediction.assert_awaited_once_with()

    async def test_interpreter_refusal_evidence_failure_preserves_original_observations(self):
        diagnostic = DiagnosticSnapshot.from_message("Retained interpreter failure.")

        for content in (b'{', json.dumps({"private": "x" * MAX_EVIDENCE_BYTES}).encode()):
            with self.subTest(content_bytes=len(content)):
                failure = InterpretationFailed((), ())
                history = InterpreterEvidence(content, (diagnostic,))
                preparation = AsyncMock()
                preparation.interpreter_diagnostics = history
                preparation.prepare.side_effect = failure
                session = self.make_session(preparation)

                with self.assertRaises(PreparationEvidenceFailed) as caught:
                    await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

                self.assertIs(caught.exception.preparation_failure, failure)
                self.assertEqual(caught.exception.interpreter_diagnostics, history.diagnostics)
                self.assertIsNotNone(caught.exception.__cause__)
                self.assertIs(preparation.interpreter_diagnostics, history)

                if content != b'{':
                    self.assertEqual(json.loads(content), caught.exception.document["interpreter_diagnostics"])

                self.assertEqual([], self.worker.events)
                await session.retire()
                preparation.retire.assert_awaited_once_with()

    async def test_exhausted_input_budgets_fail_the_attempt_without_prediction(self):
        for failure in (
            InputWorkerCallLimit(maximum_calls=2, calls_started=2),
            InputSelectionTimeLimit(5, cause=TimeoutError()),
        ):
            with self.subTest(failure=type(failure).__name__):
                preparation = AsyncMock()
                preparation.interpreter_diagnostics = None
                preparation.prepare.side_effect = failure
                session = self.make_session(preparation)
                self.addAsyncCleanup(session.retire)
                outcome = await session.prepare(
                    self.acknowledged, self.instructions, report_condition=unexpected_condition
                )
                self.assertEqual("preparation_limit", outcome.code.value)
                self.assertEqual(str(failure), outcome.message)
                self.assertEqual([], self.worker.events)

    async def test_unsettled_inspection_propagates_original_failure_and_cause(self):
        cause = TimeoutError("PRIVATE SOURCE FAILURE")
        failure = InspectionUnavailable()
        failure.__cause__ = cause
        preparation = AsyncMock()
        diagnostics = b'{"private": "PRIVATE EVIDENCE"}'
        preparation.interpreter_diagnostics = diagnostics
        preparation.prepare.side_effect = failure
        session = self.make_session(preparation)

        with self.assertRaises(type(failure)) as caught:
            await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertIs(caught.exception, failure)
        self.assertIs(preparation.interpreter_diagnostics, diagnostics)
        self.assertEqual([], self.worker.events)
        self.allocate_prediction.assert_awaited_once_with()

        with self.assertRaises(ValueError):
            await session.execute(object(), report_condition=unexpected_condition)

        with self.assertRaises(ValueError):
            await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        await session.retire()
        preparation.retire.assert_awaited_once_with()
        self.assertFalse(self.host.confirmed)

        self.assertIs(failure.__cause__, cause)

    async def test_oversized_reader_diagnostic_is_kept_whole_when_evidence_admission_fails(self):
        rejection = InputRejected("Cannot read selected record: missing atoms.", diagnostic="private" * 40000)
        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None
        preparation.prepare.side_effect = rejection
        session = self.make_session(preparation)

        with self.assertRaises(PreparationEvidenceFailed) as caught:
            await session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        self.assertIs(caught.exception.preparation_failure, rejection)
        self.assertEqual(280000, len(caught.exception.document["diagnostic"]))
        self.assertIsNotNone(caught.exception.__cause__)
        self.assertEqual([], self.worker.events)
        await session.retire()

    async def test_substituted_verified_input_never_reaches_worker(self):
        with self.assertRaises(ValueError):
            await self.session.prepare(
                self.acknowledged,
                verify_job_input(response(b"different"), feed=facts(b"different")),
                report_condition=unexpected_condition,
            )

        self.new_input_preparation.assert_not_called()
        self.assertEqual([], self.worker.events)
        await self.session.retire()

    async def test_failed_assembly_preserves_received_outcome_without_rerun(self):
        handle = await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)
        result = self.worker.outcome(RAW)
        result[0]["prediction"]["unit"] = "wrong"

        with patch.object(self.worker, "execute", new=AsyncMock(return_value=result)) as execute:
            with self.assertRaises(ResultAssemblyFailed) as failure:
                await self.session.execute(handle, report_condition=unexpected_condition)

            self.assertIs(failure.exception.worker_result, result)
            self.assertIsNotNone(failure.exception.__cause__)

            with self.assertRaises(ValueError):
                await self.session.execute(handle, report_condition=unexpected_condition)

            self.assertEqual(1, execute.await_count)

        await self.session.retire()

    async def test_evidence_overflow_preserves_untruncated_worker_outcome(self):
        handle = await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)
        result = self.worker.outcome(RAW)

        result[0]["private_warnings"] = [
            {
                "category": "builtins.UserWarning",
                "head": "H",
                "versions": None,
                "message": "private" * 40000,
                "filename": "/private",
                "lineno": 1,
            }
        ]

        with (
            patch.object(self.worker, "execute", new=AsyncMock(return_value=result)),
            self.assertRaises(ResultAssemblyFailed) as failure,
        ):
            await self.session.execute(handle, report_condition=unexpected_condition)

        self.assertIs(failure.exception.worker_result, result)
        self.assertEqual(280000, len(result[0]["private_warnings"][0]["message"]))
        await self.session.retire()

    async def test_cancelled_worker_preparation_cannot_reuse_the_execution_handle(self):
        entered = asyncio.Event()

        async def blocked(_raw):
            entered.set()
            await asyncio.Future()

        handle = await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

        with patch.object(self.worker, "prepare", side_effect=blocked):
            task = asyncio.create_task(self.session.execute(handle, report_condition=unexpected_condition))

            await asyncio.wait_for(entered.wait(), timeout=1)
            task.cancel()

            with self.assertRaises(asyncio.CancelledError):
                await task

        with self.assertRaises(ValueError):
            await self.session.execute(handle, report_condition=unexpected_condition)

        await self.session.retire()
        self.assertFalse(self.host.confirmed)

        with self.assertRaises(ValueError):
            await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)

    async def test_retirement_during_admitted_prediction_keeps_its_late_result_unpublished(self):
        (entered, release) = (asyncio.Event(), asyncio.Event())

        async def prepare(requests):
            self.worker.requests = requests

            entered.set()
            await release.wait()

            return self.worker.handle

        handle = await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)
        outcomes = self.worker.outcome(RAW)

        with (
            patch.object(self.worker, "prepare", side_effect=prepare),
            patch.object(self.worker, "execute", new=AsyncMock(return_value=outcomes)) as execute,
        ):
            task = asyncio.create_task(self.session.execute(handle, report_condition=unexpected_condition))

            await asyncio.wait_for(entered.wait(), timeout=1)
            await self.session.retire()
            release.set()

            with self.assertRaises(ResultAssemblyFailed) as caught:
                await task

        execute.assert_awaited_once_with(self.worker.handle)
        self.assertIs(caught.exception.worker_result, outcomes)
        self.assertFalse(self.host.confirmed)

    async def test_sdk_execution_stop_preserves_its_original_identity_without_dispatch(self):
        handle = await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)
        stopped = ExecutionStopped(SimpleNamespace(state="expired", job_state="closed"))
        condition = SimpleNamespace(require_execution=Mock(side_effect=stopped))

        with self.assertRaises(ExecutionStopped) as caught:
            await self.session.execute(handle, report_condition=condition)

        self.assertIs(stopped, caught.exception)
        self.assertEqual([], self.worker.events)
        await self.session.retire()

    async def test_worker_preparation_failure_preserves_cause_and_consumes_handle(self):
        handle = await self.session.prepare(self.acknowledged, self.instructions, report_condition=unexpected_condition)
        cause = OSError("private uncertain worker admission")

        with (
            patch.object(self.worker, "prepare", side_effect=cause),
            self.assertRaises(AnalysisOutcomeUnresolved) as caught,
        ):
            await self.session.execute(handle, report_condition=unexpected_condition)

        self.assertIs(caught.exception.__cause__, cause)

        with self.assertRaises(ValueError):
            await self.session.execute(handle, report_condition=unexpected_condition)

        await self.session.retire()
        self.assertEqual([], self.worker.events)
        self.assertFalse(self.host.confirmed)

    async def test_signed_api_receives_exact_handed_off_scientific_result_with_live_ownership(self):
        diagnostic = "PRIVATE_PREPARATION_LIFECYCLE"
        preparation = AsyncMock()
        preparation.interpreter_diagnostics = None

        preparation.prepare.return_value = PreparedJobInput(
            (replace(prepare_json(RAW), diagnostic=diagnostic),),
            "direct_coordinate_json"
        )

        self.session = self.make_session(preparation)

        replies = [
            start_response(),
            observation(),
            response(RAW),
            progress_response(),
            observation(),
            progress_response(phase="running"),
            observation(),
            observation(),
        ]

        async def respond(request, body):
            target = request.split(b"\r\n", 1)[0].split()[1]

            if target.endswith(b"/complete"):
                self.assertFalse(self.host.confirmed)
                self.assertEqual(["prepare", "execute"], self.worker.events)
                content = base64.b64decode(json.loads(body)["canonical_result_base64"], validate=True)

                return complete_response(
                    result_schema_id="nmrnet.coordinate_shifts.result.v2",
                    result_fingerprint="sha256:" + hashlib.sha256(content).hexdigest(),
                    result_byte_length=len(content),
                )

            return replies.pop(0)

        async with api_tls_peer("success", response_factory=respond) as peer:
            recovery_scope = replace(scope(), api_origin=peer.origin)
            pending = replace(self.pending, scope=recovery_scope)
            transport = HttpTransport(trust=peer.trust, exchange_seconds=1, retirement_seconds=0.5)
            client = api(transport, peer.origin)
            claims = AttemptClaims.live()

            try:
                delivery = RecordingDelivery()
                delivery.endpoint = replace(delivery.endpoint, api_origin=peer.origin)

                controller = AttemptController.live(
                    client,
                    claims,
                    self.session,
                    scope=recovery_scope,
                    stopping=asyncio.Event(),
                    start_policy=LiveStartPolicy(1, Mock(), Mock()),
                    allow_active_start_replay=True,
                    delivery=delivery,
                    on_delivery_retry=lambda *_: self.fail("Unexpected handoff retry in the receiving fixture"),
                    delivery_retry_initial_seconds=0.01,
                    delivery_retry_max_seconds=0.04,
                    allowed_job_states=frozenset({"open"}),
                    poll_seconds=1,
                    task_settle_seconds=0.1,
                )

                prepare_worker = self.worker.prepare
                (prepare_session, execute_session) = (self.session.prepare, self.session.execute)
                observed = {}

                async def capture_prepared(*args, **kwargs):
                    handle = await prepare_session(*args, **kwargs)
                    observed["identity"] = handle.identity

                    return handle

                async def capture_outcome(*args, **kwargs):
                    outcome = await execute_session(*args, **kwargs)
                    observed["outcome"] = outcome

                    return outcome

                async def require_retained_identity(raw_requests):
                    self.assertEqual(claims.live_owners(), (controller,))
                    candidate = json.loads(observed["identity"].content)

                    self.assertEqual(candidate["preparation_diagnostics"][0]["diagnostic"], diagnostic)

                    self.assertEqual(
                        [
                            hashlib.sha256(raw).hexdigest()
                            for raw in raw_requests
                        ],
                        [
                            item["request_sha256"]
                            for item in candidate["geometries"]
                        ],
                    )

                    return await prepare_worker(raw_requests)

                with (
                    patch.object(self.session, "prepare", side_effect=capture_prepared),
                    patch.object(self.session, "execute", side_effect=capture_outcome),
                    patch.object(self.worker, "prepare", side_effect=require_retained_identity),
                ):
                    accepted = await controller.run(pending)

                self.assertIs(type(accepted), DeliveryAcceptedCheckpoint)
                self.assertEqual((), claims.live_owners())
                self.assertTrue(controller.shutdown_ready)
                self.assertEqual(1, len(delivery.delivery_outcomes))
                item = delivery.delivery_outcomes[0]

                self.assertEqual(item.body_sha256, accepted.selection.body_sha256)
                candidate = json.loads(observed["identity"].content)
                result = json.loads(base64.b64decode(json.loads(item.body)["canonical_result_base64"], validate=True))

                self.assertEqual(
                    candidate["geometries"][0]["request_sha256"],
                    result["geometries"][0]["request_sha256"]
                )

                self.assertNotIn(diagnostic, json.dumps(result))

                self.assertEqual(
                    json.loads(observed["outcome"].evidence.content)["preparation_diagnostics"][0]["diagnostic"],
                    diagnostic,
                )

                self.assertEqual(["prepare", "execute"], self.worker.events)
                self.assertEqual(8, len(peer.requests))

                # This is a separate signed wire assertion after recording
                # handoff, not a claim that the fixture ran a delivery daemon.
                receipt = await client.complete_attempt(item.body, execution_attempt_ref=item.execution_attempt_ref)

                self.assertEqual(receipt.execution_attempt_ref, item.execution_attempt_ref)
                self.assertEqual(peer.request_bodies[-1], item.body)
                self.assertEqual(9, len(peer.requests))
            finally:
                await self.session.retire()

            await transport.retire()
