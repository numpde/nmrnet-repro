"""NMRNet projections retain causal facts without private scientific payloads.

The SDK owns diagnostic traversal; these tests cover the binding's additional
scientific summaries and redaction. Foreground logging is tested separately.
"""

import asyncio
import errno
import hashlib
import itertools
import json
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpcore
from tests.fakes.acquisition import file_sources, private_source_directory, store_headers
from tests.fakes.api import Transport, api, reply
from tests.fakes.attempt_store import admission, record, scope
from tests.fakes.attempts import ATTEMPT_REF, observation, progress_response, start_response
from tests.fakes.checkpoint_execution import RecordingDelivery
from tests.fakes.condition_recovery import ConditionOutageTransport
from tests.fakes.conditions import ConditionTransport
from tests.fakes.execution import unexpected_condition
from tests.fakes.job_input import response
from tests.fakes.live_analysis import LiveSession
from tests.fakes.outcomes import BytesCodec
from tests.fakes.tls_peer import TlsPeer
from tests.integration.nmrnet.interpreter_ports import chat_endpoint
from tests.integration.nmrnet.smiles_ports import SessionPorts

from nmrnet_inference.model import ModelCallFailed
from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.input_preparation import PreparationRetirementFailed
from nmrnet_provider.interpreter import ModelReportedInputProblem, _InputProblemReport
from nmrnet_provider.process_reports import failure_evidence
from nmrnet_provider.result import ResultRejected
from nmrnet_provider.session import PreparationEvidenceFailed, ResultAssemblyFailed
from nmrnet_provider.smiles import ConformerShortfall, GeneratedConformer, GeneratedConformers
from nmrnet_provider.smiles_protocol import ConformerOutputLimit, prepared_conformers
from nmrnet_provider.worker_protocol import WorkerResultRejected
from provider_core.adapters.nmr.v1.attempt_request import fail_body
from provider_core.analysis import AnalysisSuccess
from provider_core.api import ApiFailure
from provider_core.attempt_record import MAX_EVIDENCE_BYTES, ProtectedEvidence, TerminalOperation, acknowledge_start
from provider_core.chat import ChatEndpoint, ChatEndpointSpec, ChatFailed
from provider_core.controller import AttemptController, ControllerFailed, LiveStartPolicy
from provider_core.conversation import ConversationFailed, ToolConversation, ToolRejected
from provider_core.delivery_client import DeliveryRejected
from provider_core.delivery_store import DeliveryOutcome, DeliveryStorageFailed
from provider_core.delivery_worker import DeliveryWorkerFailed
from provider_core.diagnostic_reporting import ReportingSettings

from provider_core.execution import (
    ConditionRecovery,
    ConditionRecoveryExpired,
    ExecutionFailed,
    ExecutionRefused,
    ExecutionStopped,
)

from provider_core.ownership import AttemptClaims, OwnershipRefused
from provider_core.payload import EncodedPayload
from provider_core.process_wire import pack, unpack
from provider_core.starting import StartFailed, StartRefused
from provider_core.transport import ExchangeFailed, HttpResponse, HttpResponseHead
from provider_core.uploads import UploadFailed, UploadInputRejected
from provider_core.validation.upstream.nmr.v1.attempt_response import AttemptObservation
from provider_core.validation.upstream.nmr.v1.credential import CredentialRejected


class _LiveStartTransport:
    async def exchange(self, request, *, maximum_bytes, owner=None):
        if (request.method == "POST") and request.url.path.endswith("/execution-attempts/start"):
            self.calls.append((request, maximum_bytes))

            return reply(start_response())

        return await super().exchange(request, maximum_bytes=maximum_bytes, owner=owner)


class _ConditionTransport(_LiveStartTransport, ConditionTransport):
    pass


class _ConditionOutageTransport(_LiveStartTransport, ConditionOutageTransport):
    pass


class _DiagnosticSession(LiveSession):
    def __init__(self):
        super().__init__()

        self.outcome = AnalysisSuccess(
            result=EncodedPayload(codec=BytesCodec(format="result.v1"), value=b"result bytes"),
            evidence=ProtectedEvidence("evidence.v1", b"private evidence"),
        )

        self.retirement_failure = None

    async def execute(self, prepared, *, report_condition):
        await super().execute(prepared, report_condition=report_condition)

        return self.outcome

    async def retire(self):
        await super().retire()

        if self.retirement_failure is not None:
            raise self.retirement_failure


class _ReportingSession(_DiagnosticSession):
    async def report(self, report_condition):
        await report_condition("waiting_capacity")
        await report_condition(None)

    async def prepare(self, acknowledged, instructions, *, report_condition):
        await self.report(report_condition)

        return await super().prepare(acknowledged, instructions, report_condition=report_condition)

    async def execute(self, prepared, *, report_condition):
        await self.report(report_condition)

        return await super().execute(prepared, report_condition=report_condition)


class _SwallowingSession(_ReportingSession):
    async def report(self, report_condition):
        try:
            await super().report(report_condition)
        except (Exception, asyncio.CancelledError) as cause:
            self.caught = cause


class ReceivingReportTests(unittest.IsolatedAsyncioTestCase):
    def test_scientific_fallback_text_requires_input_and_external_permissions(self):
        native = "NATIVE_WINDOW_START" + "x" * 9000 + "NATIVE_WINDOW_END"
        partial = GeneratedConformers((), b'{"requested_count":1}', native)

        failures = (
            InputRejected("Cannot read selected source.", diagnostic=native),
            ConformerShortfall(partial),
            ConformerOutputLimit({"conformers": [], "provenance_utf8": "PRIVATE_SOURCE", "diagnostic": native}, 1),
            ModelReportedInputProblem(_InputProblemReport("source_unit_unclear", native)),
            PreparationEvidenceFailed(
                {
                    "diagnostic": native,
                    "generation_failure": {"diagnostic": native},
                    "model_report": {"explanation": native},
                    "preparation_diagnostics": [{"diagnostic": native}],
                }
            ),
        )

        for names in (
            ("operator",),
            ("input",),
            ("external",),
            ("input", "external"),
            ("input", "external", "operator"),
        ):
            reporting = ReportingSettings.from_config(
                {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", *names]}}
            )

            for failure in failures:
                with self.subTest(categories=names, failure=type(failure).__name__):
                    rendered = json.dumps(failure_evidence(failure, secrets=(), reporting=reporting))
                    visible = ("input" in names) and ("external" in names)

                    self.assertEqual(visible, "NATIVE_WINDOW_START" in rendered)
                    self.assertEqual(visible, "NATIVE_WINDOW_END" in rendered)
                    self.assertNotIn("PRIVATE_SOURCE", rendered)
                    self.assertIn(type(failure).__name__, rendered)

                    if isinstance(failure, ModelReportedInputProblem):
                        self.assertEqual("operator" in names, "source_unit_unclear" in rendered)

        self.assertEqual(native, partial.diagnostic)
        self.assertEqual(native, failures[-1].document["diagnostic"])

    def test_sdk_native_error_text_is_protected_until_the_reporting_boundary(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        failure = unpack(pack(RuntimeError("PRIVATE_WORKER_FAULT"), reporting=reporting))
        rendered = json.dumps(failure_evidence(failure, secrets=("PRIVATE_WORKER_FAULT",), reporting=reporting))

        self.assertIn("RuntimeError", rendered)
        self.assertIn("[redacted]", rendered)
        self.assertNotIn("PRIVATE_WORKER_FAULT", rendered)

    def test_prediction_diagnostic_is_bounded_and_redacts_known_secret(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        failure = unpack(pack(ModelCallFailed("Model failed; api_key=PRIVATE_KEY"), reporting=reporting))
        rendered = json.dumps(failure_evidence(failure, secrets=("PRIVATE_KEY",), reporting=reporting))

        self.assertIn("Model failed", rendered)
        self.assertIn("ModelCallFailed", rendered)
        self.assertNotIn("PRIVATE_KEY", rendered)

    # silent-defaults: allow-contract -- The ordinary controller fixture polls at one second; the condition-expiry case supplies 0.005 seconds.
    def live_controller(self, transport, session, *, poll_seconds=1, condition_recovery=None):
        claims = AttemptClaims.live()

        controller = AttemptController.live(
            api(transport, scope().api_origin),
            claims,
            session,
            scope=scope(),
            stopping=asyncio.Event(),
            start_policy=LiveStartPolicy(1, Mock(), Mock()),
            allow_active_start_replay=True,
            delivery=RecordingDelivery(),
            on_delivery_retry=Mock(),
            delivery_retry_initial_seconds=0.01,
            delivery_retry_max_seconds=0.04,
            allowed_job_states=frozenset({"open"}),
            poll_seconds=poll_seconds,
            task_settle_seconds=0.1,
            condition_recovery=condition_recovery,
        )

        return (controller, claims)

    # silent-defaults: allow-contract -- Omission supplies no known secret spellings; canary cases provide the values the report must redact.

    async def test_connect_rejection_reaches_operator_as_proxy_status_without_private_reason_or_api_status(self):
        report = failure_evidence(
            ExchangeFailed(
                "The CONNECT proxy refused the tunnel",
                primary=httpcore.ProxyError("PRIVATE_PROXY_REASON"),
                proxy_connect_status=502,
            ),
            secrets=(),
        )

        rendered = json.dumps(report)

        self.assertIn('"proxy_connect_status": 502', rendered)
        self.assertNotIn('"status": 502', rendered)
        self.assertNotIn("PRIVATE_PROXY_REASON", rendered)

    async def test_model_rejection_reason_reaches_protected_renderer_after_all_key_redaction(self):
        (key, other_key) = ("CURRENT_MODEL_KEY", "FALLBACK_CREDENTIAL_" + "z" * 80)

        prompt = ('PRIVATE_INPUT "coordinates"\n'
            'C 0 0 0; api_key=') + key

        reason = "Unsupported tool_choice; password=PRIVATE_FIELD; " + "x" * 940 + other_key

        response = HttpResponse(
            400,
            ((b"x-request-id", b"request:model-rejection"),),
            json
            .dumps(
                {
                    "error": {
                        "message": reason,
                        "code": "unsupported_parameter",
                        "param": "tool_choice",
                        "request": "PRIVATE_RESPONSE_DUMP",
                    }
                }
            )
            .encode(),
        )

        transport = SimpleNamespace(
            exchange_decoded=AsyncMock(return_value=response),
            retire=AsyncMock(),
            retirement_confirmed=True
        )

        endpoint = ChatEndpoint(
            ChatEndpointSpec(
                configuration_id="fixture",
                model="fixture",
                url="https://example.invalid/chat",
                api_key=key,
                reasoning_effort=None,
            ),
            transport=transport,
            request_bytes=4096,
            response_bytes=16384,
        )

        with self.assertRaises(ChatFailed) as caught:
            await endpoint.complete([{"role": "user", "content": prompt}], [])

        rendered = json.dumps(failure_evidence(caught.exception, secrets=(key, other_key)))

        for useful in (
            "Unsupported tool_choice",
            "unsupported_parameter",
            "request:model-rejection",
            '"endpoint_error_unverified": true',
            '"status": 400',
        ):
            self.assertIn(useful, rendered)

        for private in (
            key,
            "FALLBACK_CREDENTIAL_",
            "PRIVATE_FIELD",
            "PRIVATE_RESPONSE_DUMP",
            "PRIVATE_INPUT",
            "C 0 0 0",
        ):
            self.assertNotIn(private, rendered)

    async def test_condition_expiry_retains_first_latest_and_uncertainty_in_stderr(self):
        transport = _ConditionOutageTransport(first_failed_put=5)

        transport.faults = itertools.chain(
            (reply(b"PRIVATE first body", status=503, headers=((b"x-request-id", b"request:condition-first"),)),),
            itertools.repeat(
                reply(b"PRIVATE latest body", status=503, headers=((b"x-request-id", b"request:condition-latest"),))
            ),
        )

        session = _SwallowingSession()

        (controller, claims) = self.live_controller(
            transport,
            session,
            poll_seconds=0.005,
            condition_recovery=ConditionRecovery(0.05, 0.01, Mock(), Mock())
        )

        with self.assertRaises(ControllerFailed) as caught:
            await asyncio.wait_for(controller.run(record()), 2)

        failure = caught.exception.cause

        self.assertIs(type(failure), ExecutionFailed)
        self.assertIs(type(failure.cause), ConditionRecoveryExpired)
        self.assertIs(failure.outcome, session.outcome)
        rendered = json.dumps(failure_evidence(failure, secrets=()))

        for fact in (
            "ConditionRecoveryExpired",
            "request:condition-first",
            "request:condition-latest",
            '"condition_code": "waiting_capacity"',
            '"phase": "running"',
            '"condition_receipt_received": false',
            '"attempt_mutation_may_have_committed": true',
        ):
            self.assertIn(fact, rendered)

        self.assertNotIn("PRIVATE", rendered)

        with self.assertRaises(ControllerFailed):
            await controller.settle()

        self.assertFalse(controller.shutdown_ready)
        self.assertTrue(claims.owns_job(scope(), record().input.job_ref))

    def test_start_failure_keeps_uncertain_send_without_inventing_attempt(self):
        pending = record()

        outage = ApiFailure(
            "start Execution Attempt",
            "API returned HTTP 503; no verified response was obtained",
            response=HttpResponse(503, ((b"x-request-id", b"request:start-outage"),), b"PRIVATE_SERVER_BODY"),
        )

        outage.attempt_mutation_may_have_committed = True

        start_failure = StartFailed(
            "Attempt start lacks a verified owned acknowledgement",
            cause=outage,
            acknowledgement=None,
            api_failure=outage,
            settlement_failures=(),
        )

        report = failure_evidence(start_failure, secrets=(pending.input.job_ref,))
        rendered = json.dumps(report)

        for fact in (
            "Attempt start lacks a verified owned acknowledgement",
            "request:start-outage",
            '"status": 503',
            '"attempt_mutation_may_have_committed": true',
        ):
            self.assertIn(fact, rendered)

        self.assertNotIn("execution_attempt_ref", rendered)
        self.assertNotIn("PRIVATE_SERVER_BODY", rendered)
        self.assertNotIn(pending.input.job_ref, rendered)

    async def test_returned_outcome_in_memory_does_not_claim_durable_retention_or_publication(self):
        session = _DiagnosticSession()

        session.outcome = replace(
            session.outcome,
            result=EncodedPayload(codec=BytesCodec(format="result.v1"), value=b"PRIVATE_RESULT_BYTES"),
        )

        transport = Transport(
            reply(start_response()),
            reply(observation()),
            reply(response()),
            reply(progress_response()),
            reply(observation()),
            reply(progress_response(phase="running")),
            reply(observation()),
            reply(observation(job_state="closed")),
        )

        (controller, claims) = self.live_controller(transport, session)

        with self.assertRaises(ControllerFailed) as caught:
            await controller.run(record())

        failure = caught.exception.cause

        self.assertIs(type(failure), ExecutionFailed)
        self.assertIs(failure.outcome, session.outcome)
        self.assertEqual(8, len(transport.calls))
        rendered = json.dumps(failure_evidence(failure, secrets=()))

        self.assertIn('"outcome_in_memory": true', rendered)
        self.assertNotIn("outcome_retained", rendered)
        self.assertNotIn("PRIVATE", rendered)

        with self.assertRaises(ControllerFailed):
            await controller.settle()

        self.assertFalse(controller.shutdown_ready)
        self.assertTrue(claims.owns_job(scope(), record().input.job_ref))

    async def test_failed_condition_and_later_binding_error_keep_both_receiving_causes(self):
        class LaterFailureSession(_ReportingSession):
            async def prepare(self, _acknowledged, _instructions, *, report_condition):
                try:
                    await report_condition("waiting_capacity")
                except Exception as cause:
                    self.report_failure = cause

                raise ResultRejected("Cannot assemble authored result PRIVATE_BINDING_SECRET")

        transport = _ConditionTransport()

        transport.release.set()

        transport.failure = ExchangeFailed(
            "Cannot receive authored progress acknowledgement",
            primary=OSError(errno.ETIMEDOUT, "PRIVATE_TRANSPORT")
        )

        session = LaterFailureSession()
        session.retirement_failure = OSError(errno.EIO, "PRIVATE_CLEANUP")
        (controller, claims) = self.live_controller(transport, session)

        with self.assertRaises(ControllerFailed) as caught:
            await controller.run(record())

        failure = caught.exception.cause

        self.assertIs(type(failure), ExecutionFailed)
        self.assertIs(failure.cause, session.report_failure)
        rendered = json.dumps(failure_evidence(failure, secrets=("PRIVATE_BINDING_SECRET",)))

        for fact in (
            "ApiFailure",
            "ResultRejected",
            "Cannot assemble authored result",
            "ExchangeFailed",
            '"errno": 110',
            '"errno": 5',
            '"relationship": "context"',
            "independent cleanup",
        ):
            self.assertIn(fact, rendered)

        self.assertIn('"outcome_in_memory": false', rendered)
        self.assertNotIn("outcome_retained", rendered)
        self.assertNotIn("PRIVATE", rendered)
        session.retirement_failure = None

        with self.assertRaises(ControllerFailed):
            await controller.settle()

        # Physical cleanup does not invent a terminal report or release this Job.
        self.assertTrue(controller.shutdown_ready)

        self.assertTrue(claims.owns_job(scope(), record().input.job_ref))

    async def test_session_cleanup_cancellation_keeps_its_nested_owned_reason_for_the_operator(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        ports = SessionPorts()

        report = ModelReportedInputProblem(
            _InputProblemReport("other_input_problem", "model could not identify the source unit")
        )

        previous = PreparationRetirementFailed(
            (("model retirement", OSError(errno.EIO, "PRIVATE_CLEANUP")),),
            operation_failure=report
        )

        interruption = asyncio.CancelledError()
        interruption.__cause__ = previous

        await ports.session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)

        with (
            patch.object(ports.preparation, "retire", side_effect=interruption),
            self.assertRaises(asyncio.CancelledError) as caught,
        ):
            await ports.session.retire()

        self.assertIs(caught.exception, interruption)
        self.assertIs(ports.session.last_retirement_failure.interruption_cause, previous)
        received = failure_evidence(caught.exception, secrets=(), reporting=reporting)
        rendered = json.dumps(received)

        self.assertIn("model could not identify the source unit", rendered)
        self.assertIn('"independently_verified": false', rendered)
        self.assertIn('"errno": 5', rendered)
        self.assertNotIn("PRIVATE", rendered)
        self.assertEqual([], ports.worker.events)
        self.assertFalse(ports.host.confirmed)

    async def test_exhausted_real_endpoints_report_unsent_and_http_failures_without_payloads(self):
        async with (
            TlsPeer("success") as first,
            TlsPeer(
                "success",
                response_status=503,
                response_body=b"PRIVATE_MODEL_BODY",
                response_headers=((b"x-request-id", b"request:second-endpoint"), (b"x-private", b"PRIVATE_HEADER")),
            ) as second,
        ):
            conversation = ToolConversation(
                (chat_endpoint(first, identifier="first", request_bytes=1), chat_endpoint(second, identifier="second")),
                max_turns=2,
                secrets=("PRIVATE_MODEL_KEY",),
            )

            dispatch = AsyncMock()

            with self.assertRaises(ConversationFailed) as caught:
                await conversation.run([{"role": "user", "content": "PRIVATE_JOB"}], [], dispatch)

            await conversation.retire()
            report = failure_evidence(caught.exception, secrets=("PRIVATE_MODEL_KEY",))
            rendered = json.dumps(report)

            for fact in (
                "endpoint_index = 0 failure",
                "endpoint_index = 1 failure",
                '"reason": "request_limit"',
                '"reason": "http_status"',
                '"status": 503',
                "request:second-endpoint",
            ):
                self.assertIn(fact, rendered)

            self.assertNotIn("PRIVATE", rendered)
            self.assertEqual(0, len(first.requests))
            self.assertEqual(1, len(second.requests))
            dispatch.assert_not_awaited()

    def test_chat_reason_and_received_head_survive_body_failure_in_stderr(self):
        exchange = ExchangeFailed(
            "Cannot receive model response",
            primary=TimeoutError("PRIVATE_TIMEOUT"),
            response_head=HttpResponseHead(
                429,
                ((b"x-request-id", b"request:model-head"), (b"x-private", b"PRIVATE_HEADER"))
            ),
        )

        chat = ChatFailed("exchange_failed", "Cannot complete interpreter request", cause=exchange)

        chat.add_note("api_key=PRIVATE_NOTE")
        report = failure_evidence(chat, secrets=())
        rendered = json.dumps(report)

        self.assertIn('"reason": "exchange_failed"', rendered)
        self.assertIn('"status": 429', rendered)
        self.assertIn("request:model-head", rendered)
        self.assertIn("TimeoutError", rendered)
        self.assertNotIn("PRIVATE", rendered)

    def test_complete_model_response_has_correlation_without_its_body_or_other_headers(self):
        chat = ChatFailed(
            "http_status",
            "Model service returned HTTP 503",
            response=HttpResponse(
                503,
                ((b"x-request-id", b"request:model-complete"), (b"x-private", b"PRIVATE_HEADER")),
                b"PRIVATE_BODY"
            ),
        )

        report = failure_evidence(chat, secrets=())
        rendered = json.dumps(report)

        self.assertIn('"reason": "http_status"', rendered)
        self.assertIn('"status": 503', rendered)
        self.assertIn("request:model-complete", rendered)
        self.assertNotIn("PRIVATE", rendered)

    def test_current_transport_head_is_read_at_render_time_and_invalid_ids_are_excluded(self):
        exchange = ExchangeFailed("Cannot finish model I/O")
        chat = ChatFailed("exchange_failed", "Model exchange failed", cause=exchange)

        for (headers, expected) in (
            (((b"x-request-id", b"request:late"),), "request:late"),
            (((b"x-request-id", b"PRIVATE_ONE"), (b"X-Request-ID", b"PRIVATE_TWO")), None),
            (((b"x-request-id", b"PRIVATE bad whitespace"),), None),
            (((b"x-request-id", b"x" * 129),), None),
        ):
            exchange.response_head = HttpResponseHead(429, headers)
            report = failure_evidence(chat, secrets=())
            rendered = json.dumps(report)

            self.assertIn('"status": 429', rendered)

            if expected is not None:
                self.assertIn(expected, rendered)
            else:
                self.assertIsNone(report["request_id"])

            self.assertNotIn("PRIVATE", rendered)

    def test_exhausted_correction_keeps_turn_reason_and_private_parser_diagnostic_through_cleanup(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        rejection = ToolRejected("Cannot prepare selected structure: correct its atom records.")

        rejection.__cause__ = InputRejected(
            "Cannot read selected coordinates",
            diagnostic="atom row 3 is incomplete\n"
                "api_key=PRIVATE_KEY"
        )

        exhausted = ConversationFailed("Interpreter exhausted its turn limit.", correction_failures=((2, rejection),))

        failure = PreparationRetirementFailed(
            (("reader retirement", OSError(errno.EIO, "PRIVATE_CLEANUP")),),
            operation_failure=exhausted
        )

        report = failure_evidence(failure, secrets=(), reporting=reporting)
        rendered = json.dumps(report)

        self.assertIn("turn_index = 2 correction failure", rendered)
        self.assertIn("correct its atom records", rendered)
        self.assertIn("atom row 3 is incomplete", rendered)
        self.assertIn('"errno": 5', rendered)
        self.assertNotIn("PRIVATE", rendered)

    def test_rejected_conformer_reply_retains_identity_without_raw_source_payload(self):
        reply = {
            "kind": "conformers",
            "conformers": [{"request_utf8": "PRIVATE_COORDINATES"}],
            "provenance_utf8": "PRIVATE_PROVENANCE",
            "extra": "PRIVATE_EXTRA",
        }

        with self.assertRaises(WorkerResultRejected) as caught:
            prepared_conformers(reply, b"CCl", 1, seed=17, max_iterations=80, timeout_seconds=1)

        report = failure_evidence(caught.exception, secrets=())
        encoded = caught.exception.diagnostic.encode("utf-8")
        rejected_reply = report["worker_reply"]

        self.assertEqual(hashlib.sha256(encoded).hexdigest(), rejected_reply["diagnostic_sha256"])
        self.assertEqual(len(encoded), rejected_reply["diagnostic_utf8_bytes"])
        self.assertNotIn("PRIVATE", json.dumps(report))
        self.assertNotIn("result_is_list", rejected_reply)

    def test_native_input_diagnostic_survives_independent_cleanup_without_credentials(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        secret = 'configured-key"\\tail'

        diagnostic = (
            "valence rejected\n" + repr(secret) + '\n'
            'api_key="REMOTE_SECRET"\n' + "middle\n" * 3000 + "final valence detail"
        )

        rejected = InputRejected("Cannot generate this structure", diagnostic=diagnostic)

        failed = PreparationRetirementFailed(
            (("reader retirement", OSError(errno.EIO, "PRIVATE_CLEANUP")),),
            operation_failure=rejected
        )

        report = failure_evidence(failed, secrets=(secret,), reporting=reporting)
        rendered = json.dumps(report)

        self.assertIn("valence rejected", rendered)
        self.assertIn("final valence detail", rendered)
        self.assertIn("omitted_characters", rendered)
        self.assertIn("InputRejected", rendered)
        self.assertIn("reader retirement", rendered)
        self.assertIn('"errno": 5', rendered)

        for private in ("configured-key", "REMOTE_SECRET", "PRIVATE_CLEANUP"):
            self.assertNotIn(private, rendered)

    async def test_store_response_refusals_reach_renderer_through_transport_cause(self):
        for file_output in (False, True):
            for refusal in ("status", "header", "encoding"):
                with self.subTest(file_output=file_output, refusal=refusal):
                    (owner, api, _, client) = file_sources()

                    await owner.inspect()

                    headers = (
                        *store_headers(b"geometry"),
                        (b"x-request-id", b"request:store-refusal"),
                        (b"x-private", b"PRIVATE_HEADER"),
                    )

                    # silent-defaults: allow-contract -- Only the status-refusal scenario returns 503; header and encoding refusals use 200 so their own checks select failure.
                    status = 503 if refusal == "status" else 200

                    if refusal == "header":
                        headers = [(name, value) for (name, value) in headers if name != b"content-type"]
                    elif refusal == "encoding":
                        headers += ((b"content-encoding", b"PRIVATE_ENCODING"),)

                    (client.status, client.headers) = (status, headers)

                    with (
                        patch("provider_core.transport.httpcore.AsyncConnectionPool", return_value=client),
                        private_source_directory() as (root, directory),
                    ):
                        with self.assertRaises(UploadFailed) as caught:
                            if file_output:
                                await owner.acquire_file(
                                    api.member.upload_ref,
                                    directory_fd=directory,
                                    retirement_seconds=0.1
                                )
                            else:
                                await owner.acquire(api.member.upload_ref)

                        self.assertEqual([], list(Path(root).iterdir()))

                    failure = caught.exception
                    rendered = json.dumps(failure_evidence(failure, secrets=()))

                    self.assertIsInstance(failure.cause, ExchangeFailed)
                    self.assertEqual(failure.cause.response_head.status, status)
                    self.assertTrue(failure.grant_issued)
                    self.assertIs(owner.last_failure, failure)
                    self.assertIn(f'"status": {status}', rendered)
                    self.assertIn("request:store-refusal", rendered)
                    self.assertIn('"grant_issued": true', rendered)

                    expected = {
                        "status": '"status": 503',
                        "header": "content-type",
                        "encoding": "content-encoding",
                    }[refusal]

                    self.assertIn(expected, rendered)
                    self.assertNotIn("PRIVATE", rendered)

    def test_exact_owned_refusal_reasons_remain_distinct_through_receiving_renderer(self):
        for failure in (
            OwnershipRefused("Attempt claim still owns an operation; settle it before another effect"),
            ExecutionRefused("Exact acknowledgement is not owned by this live Attempt"),
            StartRefused("This live owner already sent its selected START"),
            DeliveryRejected("The durable acknowledgement does not match this selected body"),
            UploadInputRejected("inspect attached Uploads before selecting a source"),
        ):
            with self.subTest(owner=type(failure).__name__):
                report = failure_evidence(failure, secrets=())

                self.assertIn(str(failure), json.dumps(report))

    def test_observed_server_stop_is_not_an_internal_execution_refusal(self):
        stopped = ExecutionStopped(AttemptObservation(ATTEMPT_REF, "job:example", "expired", "closed"))
        report = failure_evidence(stopped, secrets=())
        rendered = json.dumps(report)

        self.assertIn("attempt_state='expired'", rendered)
        self.assertIn("job_state='closed'", rendered)
        self.assertNotIn("ExecutionRefused", rendered)

    def test_result_shape_identity_and_atom_order_reasons_survive_cleanup(self):
        for reason in (
            "Cannot admit scientific result: executed request identity differs from the prepared geometry.",
            "Cannot admit scientific result: observed runtime metadata differs from the admitted runtime.",
            "Cannot admit scientific result: predictions do not match the prepared atom order and elements.",
        ):
            failure = ResultAssemblyFailed({"PRIVATE_RESULT": [1, 2, 3]}, b"PRIVATE_PREPARED_IDENTITY")
            failure.__cause__ = ResultRejected(reason)

            report = failure_evidence(
                PreparationRetirementFailed(
                    (("native cleanup", OSError(errno.EIO, "PRIVATE")),),
                    operation_failure=failure
                ),
                secrets=(),
            )

            rendered = json.dumps(report)

            self.assertIn(reason, rendered)
            self.assertIn('"errno": 5', rendered)
            self.assertNotIn("PRIVATE", rendered)

    async def test_received_result_is_identified_without_retaining_numeric_output_or_repeating_science(self):
        ports = SessionPorts()

        self.addAsyncCleanup(ports.session.retire)

        handle = await ports.session.prepare(
            ports.acknowledged,
            ports.instructions,
            report_condition=unexpected_condition
        )

        # repo-check: allow-tuple-generator -- ResultPlan.finish rejects outcome batches that are not tuples; proof=nmrnet_provider/result.py::ResultPlan.finish.
        result = tuple(ports.worker.outcome(item.request_bytes)[0] for item in ports.batch.conformers)

        result[0]["prediction"]["unit"] = "PRIVATE_UNIT"
        result[0]["provenance"]["PRIVATE_PROVENANCE"] = "PRIVATE_RAW"

        with patch.object(ports.worker, "execute", new=AsyncMock(return_value=result)) as execute:
            with self.assertRaises(ResultAssemblyFailed) as caught:
                await ports.session.execute(handle, report_condition=unexpected_condition)

            failure = PreparationRetirementFailed(
                (("worker cleanup", OSError(errno.EIO, "PRIVATE_CLEANUP")),),
                operation_failure=caught.exception
            )

            report = failure_evidence(failure, secrets=())
            rendered = json.dumps(report)

            for fact in (
                '"complete_payload_in_report": false',
                '"prediction_values_in_report": false',
                '"received_geometry_count": 2',
                '"prediction_row_count": 4',
                result[0]["request_sha256"],
                hashlib.sha256(handle.identity.content).hexdigest(),
                '"errno": 5',
                "ResultRejected",
            ):
                self.assertIn(fact, rendered)

            self.assertNotIn("shift_ppm", rendered)
            self.assertNotIn("PRIVATE", rendered)
            self.assertIn("memory", rendered)

            with self.assertRaises(ValueError):
                await ports.session.execute(handle, report_condition=unexpected_condition)

            execute.assert_awaited_once()

    async def test_unretained_preparation_diagnostic_has_bounded_receiving_evidence_before_prediction(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        ports = SessionPorts()

        self.addAsyncCleanup(ports.session.retire)
        secret = 'configured-key"\\tail'
        diagnostic = "native preparation detail\n" + repr(secret) + "\n" + "middle" * MAX_EVIDENCE_BYTES + "last detail"
        ports.generator.generate.return_value = replace(ports.batch, diagnostic=diagnostic)

        with self.assertRaises(PreparationEvidenceFailed) as caught:
            await ports.session.prepare(ports.acknowledged, ports.instructions, report_condition=unexpected_condition)

        report = failure_evidence(caught.exception, secrets=(secret,), reporting=reporting)
        rendered = json.dumps(report)

        self.assertIn('"complete_payload_in_report": false', rendered)
        self.assertIn("native preparation detail", rendered)
        self.assertIn("last detail", rendered)
        self.assertIn("omitted_characters", rendered)
        self.assertIn("ValueError", rendered)
        self.assertIn("memory", rendered)
        self.assertNotIn("configured-key", rendered)
        self.assertNotIn("coordinates", rendered)
        self.assertLess(len(rendered), 16000)
        self.assertEqual([], ports.worker.events)

    def test_received_result_projection_bounds_malformed_geometry_and_row_metadata(self):
        # repo-check: allow-tuple-generator -- Received-result evidence preserves the original tuple batch after assembly fails; proof=nmrnet_provider/session.py::ResultAssemblyFailed.
        result = tuple(
            {
                "request_sha256": "PRIVATE_HASH",
                "prediction": {"unit": "PRIVATE_UNIT", "predictions": [{"PRIVATE_ROW": [1, 2, 3]}] * 129},
                "provenance": {"PRIVATE_COORDINATES": [[1, 2, 3]]},
            }
            for _ in range(129)
        )

        report = failure_evidence(ResultAssemblyFailed(result, b"PRIVATE_IDENTITY"), secrets=())
        rendered = json.dumps(report)

        self.assertIn('"received_geometry_count": 129', rendered)
        self.assertIn('"omitted_geometry_count": 1', rendered)
        self.assertIn('"prediction_row_count": 129', rendered)
        self.assertIn('"omitted_prediction_row_count": 1', rendered)
        self.assertIn('"inspected_prediction_row_count": 128', rendered)
        self.assertIn('"malformed_inspected_prediction_row_shape_count": 128', rendered)
        self.assertNotIn("PRIVATE", rendered)

    def test_owned_preparation_diagnostic_variants_keep_safe_facts_and_redact_even_valid_digest_secrets(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        secret = "a" * 64
        rejection = ToolRejected("correct the source records")

        rejection.__cause__ = InputRejected("Cannot read source",
            diagnostic="parser detail\n"
            "api_key=REMOTE_KEY")

        document = {
            "input_fingerprint": secret,
            "diagnostic": "preparation detail",
            "generation_failure": {"diagnostic": "generation detail", "provenance_utf8": "PRIVATE_PROVENANCE"},
            "model_report": {"explanation": "model explanation", "interpretation": "PRIVATE_TRANSCRIPT"},
            "preparation_diagnostics": [{"diagnostic": "reader detail", "coordinates": "PRIVATE_COORDINATES"}],
            "interpreter_diagnostics": [{"turn_index": 3, "failure": {"unclassified": "UNCLASSIFIED_GRAPH_CANARY"}}],
            "PRIVATE_UNKNOWN": [1, 2, 3],
        }

        outcome = {"request_sha256": secret, "prediction": {"unit": "ppm", "predictions": []}}

        for failure in (
            PreparationEvidenceFailed(document, preparation_failure=rejection),
            ResultAssemblyFailed((outcome,), None),
        ):
            report = failure_evidence(failure, secrets=(secret,), reporting=reporting)
            rendered = json.dumps(report)

            self.assertIn("[redacted]", rendered)
            self.assertNotIn(secret, rendered)
            self.assertNotIn("PRIVATE", rendered)
            self.assertNotIn("REMOTE_KEY", rendered)

            if type(failure) is PreparationEvidenceFailed:
                for fact in (
                    "preparation detail",
                    "generation detail",
                    "model explanation",
                    "reader detail",
                    "parser detail",
                    "correct the source records",
                    '"turn_index": 3',
                    '"independently_verified": false',
                ):
                    self.assertIn(fact, rendered)

    def test_malformed_preparation_diagnostics_do_not_prevent_other_causes_from_reaching_the_operator(self):
        cyclic = {}
        cyclic["failure"] = cyclic

        document = {
            "scientific_evidence_reservation": {
                "preparation_diagnostics": [None] * 129,
                "interpreter_diagnostics": [{"failure": cyclic}] * 65,
            },
        }

        failure = PreparationEvidenceFailed(document)
        failure.__cause__ = OSError(errno.EIO, "PRIVATE_CAUSE")
        report = failure_evidence(failure, secrets=())
        rendered = json.dumps(report)

        self.assertIn('"preparation_diagnostics_count": 129', rendered)
        self.assertIn('"preparation_diagnostics_omitted_count": 1', rendered)
        self.assertIn('"interpreter_diagnostics_count": 65', rendered)
        self.assertIn('"interpreter_diagnostics_omitted_count": 1', rendered)
        self.assertNotIn("diagnostic_graph_is_json", rendered)
        self.assertNotIn("UNCLASSIFIED_GRAPH_CANARY", rendered)
        self.assertIn('"errno": 5', rendered)
        self.assertNotIn("PRIVATE", rendered)

    def test_scientific_and_model_refusals_keep_useful_private_diagnostics_without_partial_arrays(self):
        reporting = ReportingSettings.from_config(
            {"logging": {"level": "INFO"}, "diagnostics": {"operator": ["public", "operator", "input", "external"]}}
        )

        secret = 'configured-diagnostic-key"\\tail'

        credentials = repr(secret) + ('\n'
            'api_key="REMOTE_SECRET"\n'
            'Bearer REMOTE_TOKEN')

        partial = GeneratedConformers(
            (GeneratedConformer(0, b"PRIVATE_COORDINATES", b"PRIVATE_STEREO"),),
            b'{"requested_count":2,"PRIVATE_PROVENANCE":"not a text diagnostic"}',
            "native embedding budget exhausted\n" + credentials + "\n" + "middle\n" * 2000 + "final embedding detail",
        )

        for (failure, expected, diagnostic) in (
            (ConformerShortfall(partial), "requested 2, RDKit returned 1", "native embedding budget exhausted"),
            (
                ConformerOutputLimit(
                    {
                        "conformers": [{"PRIVATE_COORDINATES": [1, 2, 3]}],
                        "provenance_utf8": "PRIVATE_PROVENANCE",
                        "diagnostic": "native conformer output could not fit\n" + credentials,
                    },
                    2,
                ),
                "complete output exceeds the 2 MiB channel limit",
                "native conformer output could not fit",
            ),
            (
                ModelReportedInputProblem(
                    _InputProblemReport(
                        "source_unit_unclear",
                        "record 2 coordinate unit was not specified\n" + credentials
                    )
                ),
                "Specify angstrom, nm or bohr",
                "record 2 coordinate unit was not specified",
            ),
        ):
            wrapped = PreparationRetirementFailed(
                (("cleanup", OSError(errno.EIO, "PRIVATE_CLEANUP")),),
                operation_failure=failure
            )

            report = failure_evidence(wrapped, secrets=(secret,), reporting=reporting)
            rendered = json.dumps(report)

            self.assertIn(expected, rendered)
            self.assertIn(diagnostic, rendered)
            self.assertIn('"errno": 5', rendered)

            for private in (
                "configured-diagnostic-key",
                "REMOTE_SECRET",
                "REMOTE_TOKEN",
                "PRIVATE_COORDINATES",
                "PRIVATE_STEREO",
                "PRIVATE_PROVENANCE",
                "PRIVATE_CLEANUP",
            ):
                self.assertNotIn(private, rendered)

            if type(failure) is ConformerShortfall:
                self.assertIn("final embedding detail", rendered)
                self.assertIn("omitted_characters", rendered)

            if type(failure) is ModelReportedInputProblem:
                self.assertIn('"independently_verified": false', rendered)

    def test_credential_parser_cause_is_traversed_without_rendering_its_private_text(self):
        failure = CredentialRejected("use the original API-issued document", cause=ValueError("PRIVATE_KEY_PARSER"))
        report = failure_evidence(failure, secrets=())
        rendered = json.dumps(report)

        self.assertIn("original API-issued document", rendered)
        self.assertIn("ValueError", rendered)
        self.assertNotIn("PRIVATE", rendered)

    def test_start_enqueue_and_api_receipt_presence_remain_distinct_without_cleanup_or_deletion_claims(self):
        active = acknowledge_start(record(), admission())

        item = DeliveryOutcome(
            active.start.scope.api_origin,
            active.start.scope.provider_ref,
            active.admission.job_ref,
            ATTEMPT_REF,
            TerminalOperation.FAIL,
            fail_body(ATTEMPT_REF, "input_rejected", "PRIVATE_MESSAGE"),
        )

        for acknowledgement in (None, active):
            failure = StartFailed(
                "Cannot finish live Attempt startup",
                cause=OSError(errno.EIO, "PRIVATE"),
                acknowledgement=acknowledgement,
                api_failure=None,
                settlement_failures=(),
            )

            report = failure_evidence(failure, secrets=())
            owner = report

            self.assertEqual(owner["acknowledgement_received"], acknowledgement is active)

            if acknowledgement is active:
                self.assertEqual("in_progress", owner["observed_attempt_state"])

            self.assertNotIn("PRIVATE", json.dumps(report))

        for acceptance in (None, item.acceptance()):
            failure = ExecutionFailed(
                cause=DeliveryRejected("Cannot confirm the selected terminal handoff"),
                outcome=None,
                api_failure=None,
                cleanup_failures=(),
                attempt=active,
            )

            failure.delivery_acceptance = acceptance
            report = failure_evidence(failure, secrets=())
            owner = report

            self.assertEqual(owner["delivery_acceptance_received"], acceptance is not None)
            self.assertNotIn("api_receipt_received", owner)
            self.assertNotIn("retirement_confirmed", owner)
            self.assertNotIn("PRIVATE", json.dumps(report))

        for received in (False, True):
            failure = DeliveryWorkerFailed(
                cause=DeliveryStorageFailed(
                    "Cannot remove the published queue row",
                    cause=OSError(errno.EIO, "PRIVATE_DISK")
                ),
                api_failure=None,
                cleanup_failures=(OSError(errno.EPIPE, "PRIVATE_CLEANUP"),),
                api_receipt_received=received,
            )

            report = failure_evidence(failure, secrets=())
            owner = report

            self.assertIs(owner["api_receipt_received"], received)
            rendered = json.dumps(report)

            self.assertIn('"errno": 5', rendered)
            self.assertIn('"errno": 32', rendered)
            self.assertNotIn("delivery_acceptance_received", owner)
            self.assertNotIn("queue_row_deleted", owner)
            self.assertNotIn("PRIVATE", rendered)
