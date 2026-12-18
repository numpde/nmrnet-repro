"""Current foreground composition preserves routes, lifetime and safe evidence."""

import asyncio
import errno
import hashlib
import json
import signal
import unittest
from nmr_diagnostics import DiagnosticError, Sensitive, Sensitivity
from dataclasses import fields, replace
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.fakes.attempt_store import admission, record
from tests.fakes.api import response_headers
from tests.fakes.tls_peer import TlsPeer
from tests.integration.nmrnet.interpreter_ports import tool_reply
from tests.integration.nmrnet.prediction_process_worker import open_fixture_prediction
from tests.integration.nmrnet.process_ports import ProcessPeers
from tests.integration.nmrnet.normative.test_nmrnet_runtime import acknowledged_job

from nmrnet_provider import process as provider_process
from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.input_preparation import PreparationRetirementFailed
from nmrnet_provider.interpreter import InputInterpreter
from nmrnet_provider.process import route_provider_config, runtime_facts
from nmrnet_provider.process_reports import failure_evidence
from nmrnet_provider.runtime import capture_interpreter_settings
from nmrnet_provider.worker_protocol import WorkerProtocolError
from provider_core.api import ApiFailure
from provider_core.attempt_record import acknowledge_start
from provider_core.controller import ControllerFailed
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.conversation import ConversationRetirementFailed
from provider_core.execution import ExecutionFailed
from provider_core.interpreter import InterpretationFailed
from provider_core.transport import HttpResponse


class ForegroundProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_session_captures_selected_policy_for_inputs_and_retry_notices(self) -> None:
        """Two real session factories reload policy; the service scheduler is controlled."""

        async with ProcessPeers() as fixture:
            fixture.files.state.mkdir(mode=0o700)
            (prediction, runner) = open_fixture_prediction(fixture.root)
            (execution, artifacts) = runtime_facts(fixture.models, fixture.config)
            constructed = asyncio.get_running_loop().create_future()
            loaded: list[ReportingSettings] = []
            preparations = []
            sessions = []

            def load_reporting() -> ReportingSettings:
                snapshot = ReportingSettings.load(fixture.files.path)

                loaded.append(snapshot)

                return snapshot

            class ObservedService:
                retry_notice = provider_process.JobService.retry_notice
                recovery_notice = provider_process.JobService.recovery_notice

                def __init__(self, **options):
                    self.options = options
                    self.shutdown_ready = False

                    constructed.set_result(self)

                async def serve(self) -> None:
                    await self.options["stopping"].wait()
                    self.shutdown_ready = True

            with (
                patch.object(provider_process, "JobService", ObservedService),
                patch("nmrnet_provider.runtime.InputInterpreter", wraps=InputInterpreter) as interpreters,
            ):
                task = asyncio.create_task(
                    provider_process.run_provider(
                        fixture.config,
                        prediction=prediction,
                        execution_identity=execution,
                        selected_artifacts=artifacts,
                        reporting=ReportingSettings.load(fixture.files.path),
                        load_reporting=load_reporting,
                    )
                )

                try:
                    service = await asyncio.wait_for(asyncio.shield(constructed), 5)
                    offering = service.options["offerings"][0]
                    first = offering.new_session()

                    sessions.append(first)
                    first_preparation = first._new_input_preparation(acknowledged_job("job:reporting-first"))

                    preparations.append(first_preparation)
                    self.assertIs(first._reporting, loaded[0])
                    self.assertIs(first._reporting, first_preparation._reporting)
                    self.assertIs(first._reporting, interpreters.call_args_list[0].args[0].keywords["reporting"])

                    def observation() -> DiagnosticError:
                        external_observation = Sensitive(
                            "ATTEMPT_REPORT_CANARY PRIVATE_MODEL_KEY",
                            Sensitivity.EXTERNAL
                        )

                        return DiagnosticError(t"Upload observation: {external_observation}")

                    with patch.object(provider_process._LOG, "warning") as warning:
                        first_preparation._uploads._recovery.on_retry(observation(), 0.25)

                    self.assertNotIn("ATTEMPT_REPORT_CANARY", warning.call_args.args[1])
                    self.assertNotIn("PRIVATE_MODEL_KEY", warning.call_args.args[1])

                    original = 'operator = ["public", "input", "operator"]'

                    updated = (
                        fixture.files.path
                        .read_text()
                        .replace(
                            original,
                            'operator = ["public", "input", "operator", "external"]',
                            1
                        )
                    )

                    self.assertNotEqual(fixture.files.path.read_text(), updated)
                    fixture.files.write(updated.encode())
                    second = offering.new_session()

                    sessions.append(second)
                    second_preparation = second._new_input_preparation(acknowledged_job("job:reporting-second"))

                    preparations.append(second_preparation)
                    self.assertEqual(2, len(loaded))
                    self.assertIs(second._reporting, loaded[1])
                    self.assertIsNot(first._reporting, second._reporting)
                    self.assertIs(second._reporting, second_preparation._reporting)
                    self.assertIs(second._reporting, interpreters.call_args_list[1].args[0].keywords["reporting"])
                    self.assertEqual("job:reporting-first", first_preparation._uploads.job_ref)
                    self.assertEqual("job:reporting-second", second_preparation._uploads.job_ref)

                    with patch.object(provider_process._LOG, "warning") as warning:
                        second_preparation._uploads._recovery.on_retry(observation(), 0.25)

                    self.assertIn("ATTEMPT_REPORT_CANARY", warning.call_args.args[1])
                    self.assertNotIn("PRIVATE_MODEL_KEY", warning.call_args.args[1])

                    with patch.object(provider_process._LOG, "warning") as warning:
                        first_preparation._uploads._recovery.on_retry(observation(), 0.25)

                    self.assertNotIn("ATTEMPT_REPORT_CANARY", warning.call_args.args[1])
                    fixture.files.write(updated.replace('"external"', '"secret"').encode())

                    with self.assertRaises(ValueError):
                        offering.new_session()

                    self.assertEqual(2, len(loaded))
                    service.options["stopping"].set()
                    self.assertFalse(service.options["execution_stopping"].is_set())
                    self.assertFalse(first_preparation._uploads._recovery.stopping.is_set())
                finally:
                    try:
                        for preparation in reversed(preparations):
                            await preparation.retire()

                        for session in sessions:
                            await session.retire()
                    finally:
                        if constructed.done() and not constructed.cancelled():
                            constructed.result().options["stopping"].set()
                        else:
                            task.cancel()

                        try:
                            await asyncio.wait_for(asyncio.shield(task), 10)
                        finally:
                            runner.close()

    async def test_invalid_reporting_policy_refuses_before_native_or_api_work(self) -> None:
        """The failed policy cannot authorize its own error rendering or a default fallback."""

        async with ProcessPeers() as fixture:
            raw = fixture.files.path.read_bytes()

            for (policy_name, invalid) in (
                ("logging", raw.replace(b'level = "WARNING"', b'level = "PRIVATE_POLICY_CANARY"')),
                ("job_categories", raw.replace(b'job = ["public", "input"]', b'job = ["public", "secret"]')),
            ):
                with self.subTest(policy=policy_name):
                    fixture.files.write(invalid)

                    with (
                        patch.object(provider_process, "ProviderLifetime") as lifetime,
                        patch.object(provider_process, "open_prediction", autospec=True) as prediction,
                        patch.object(provider_process._LOG, "error") as error,
                    ):
                        status = provider_process.main(
                            [
                                "--config",
                                str(fixture.files.path),
                                "--models",
                                str(fixture.models),
                                "--proxy-socket",
                                str(fixture.root / "proxy.sock"),
                                "--check-config",
                            ]
                        )

                    self.assertEqual(1, status)
                    lifetime.assert_not_called()
                    prediction.assert_not_called()
                    self.assertEqual([], fixture.events)
                    error.assert_called_once()
                    self.assertIn("ValueError", error.call_args.args[1])
                    self.assertNotIn("PRIVATE_POLICY_CANARY", error.call_args.args[1])

    async def test_hello_timeout_recovers_in_same_foreground_process(self):
        async with ProcessPeers() as fixture:
            fixture.files.path.write_text(
                fixture.files.path
                .read_text()
                .replace("retry_max_seconds = 30", "retry_max_seconds = 2")
                .replace("hello_seconds = 2", "hello_seconds = 60")
            )

            async def delay_first_hello(request, body):
                response = await fixture.reply(request, body)

                if len(fixture.hello_documents) == 1:
                    await asyncio.sleep(fixture.config.api.http.exchange_seconds + 0.5)

                return response

            fixture.peer.response_factory = delay_first_hello

            fixture.files.state.mkdir(mode=0o700)
            process = await fixture.start()
            original_pid = process.pid

            await asyncio.wait_for(fixture.discovered.wait(), 10)
            self.assertIsNone(process.returncode)
            self.assertEqual(original_pid, process.pid)
            self.assertEqual(["hello", "hello", "jobs"], fixture.events[:3])
            self.assertEqual(fixture.hello_documents[0], fixture.hello_documents[1])
            process.send_signal(signal.SIGTERM)
            (stdout, stderr) = await asyncio.wait_for(asyncio.shield(fixture.output), 5)

            self.assertEqual(0, process.returncode, msg=stderr.decode())
            fixture.assert_lifetime_released()
            self.assertNotIn(b"PRIVATE", stdout + stderr)

    async def test_disallowed_hello_response_stops_without_retry_or_discovery(self):
        async with ProcessPeers() as fixture:
            fixture.peer.response_status = 400
            fixture.peer.response_headers = response_headers(status=400, request_id=b"request:test")

            async def refuse_hello(request, body):
                await fixture.reply(request, body)

                return (
                    json
                    .dumps(
                        {
                            "type": "urn:nmr-api:problem:invalid-request",
                            "title": "Invalid request",
                            "status": 400,
                            "instance": "urn:nmr-api:request:test",
                            "request_id": "request:test",
                            "code": "invalid_request",
                        }
                    )
                    .encode()
                )

            fixture.peer.response_factory = refuse_hello

            fixture.files.state.mkdir(mode=0o700)
            process = await fixture.start()
            (stdout, stderr) = await asyncio.wait_for(asyncio.shield(fixture.output), 5)

            self.assertNotEqual(0, process.returncode)
            self.assertEqual(["hello", "hello"], fixture.events)
            self.assertTrue(fixture.hello_documents[0]["analysis_offerings"])
            self.assertEqual([], fixture.hello_documents[1]["analysis_offerings"])
            self.assertIn(b'"status": 400', stdout + stderr)
            self.assertFalse(fixture.discovered.is_set())
            self.assertNotIn(b"PRIVATE", stdout + stderr)

    async def test_required_process_routes_reach_every_http_role_without_changing_owner_settings(self):
        async with ProcessPeers() as fixture:
            original = fixture.config
            first = original.interpreter.endpoints[0]
            second = replace(first, spec=replace(first.spec, configuration_id="secondary"))
            original = replace(original, interpreter=replace(original.interpreter, endpoints=(first, second)))

            routed = route_provider_config(
                original,
                proxy_socket="/routes/shared.sock",
            )

            pairs = [
                (original.api.http, routed.api.http, "/routes/shared.sock"),
                (original.uploads.http, routed.uploads.http, "/routes/shared.sock"),
            ]

            for (old, new, socket_path) in pairs:
                self.assertEqual(new.proxy_socket, socket_path)

                for name in ("trust", "exchange_seconds", "retirement_seconds"):
                    self.assertIs(getattr(new, name), getattr(old, name))

                transport = new.new_transport()

                self.assertEqual(transport._proxy_socket, socket_path)
                await transport.retire()
                self.assertIsNone(old.proxy_socket)

            for field in fields(original):
                if field.name not in ("api", "interpreter", "uploads"):
                    self.assertIs(getattr(routed, field.name), getattr(original, field.name))

            self.assertIs(routed.api.identity, original.api.identity)
            self.assertIs(routed.uploads.limits, original.uploads.limits)
            self.assertIs(routed.interpreter.policy, original.interpreter.policy)

            with self.assertRaises(ValueError):
                route_provider_config(
                    original,
                    proxy_socket="relative.sock",
                )

            for (old, new) in zip(original.interpreter.endpoints, routed.interpreter.endpoints, strict=True):
                self.assertIs(new.spec, old.spec)
                self.assertIs(new.trust, old.trust)
                self.assertIsNone(old.proxy_socket)
                self.assertEqual("/routes/shared.sock", new.proxy_socket)
                self.assertEqual((new.request_bytes, new.response_bytes), (old.request_bytes, old.response_bytes))

    async def test_actual_service_waits_for_captured_model_cooldown_before_discovery(self):
        async with (
            ProcessPeers() as fixture,
            TlsPeer(
                "success",
                response_status=429,
                response_body=b'{}',
                response_headers=((b"content-type", b"application/json"), (b"retry-after", b"8")),
            ) as model,
        ):
            endpoint = fixture.config.interpreter.endpoints[0]
            endpoint = replace(endpoint, spec=replace(endpoint.spec, url=model.origin + "/chat"), trust=model.trust)

            config = replace(
                fixture.config,
                interpreter=replace(
                    fixture.config.interpreter,
                    endpoints=(endpoint,),
                    policy=dict(fixture.config.interpreter.policy) | {"interpretation_budget_seconds": 3},
                ),
            )

            settings = capture_interpreter_settings(config)
            captured_service = settings.services[0]
            capability = SimpleNamespace(prepare_smiles=AsyncMock(), retain_interpreter_diagnostics=Mock())
            instructions = SimpleNamespace(specification_text="Prepare CCl with two conformers.")
            first = InputInterpreter(settings.new_interpreter, secrets=settings.diagnostic_secrets)

            try:
                with self.assertRaises(InterpretationFailed) as rejected:
                    await first.run(instructions, capability)
            finally:
                await first.retire()

            self.assertGreater(
                captured_service.retry_seconds,
                3,
                msg=json.dumps(failure_evidence(rejected.exception, secrets=settings.diagnostic_secrets)),
            )

            self.assertEqual(429, captured_service.last_failure.response.status)
            self.assertEqual(1, len(model.requests))
            capability.prepare_smiles.assert_not_awaited()

            # Observe construction only: production supplies the real callback,
            # and the inherited SDK service owns every wait and signed request.
            constructed = asyncio.get_running_loop().create_future()

            class ObservedService(provider_process.JobService):
                def __init__(self, **options):
                    super().__init__(**options)
                    constructed.set_result(options["stopping"])

            hello = asyncio.Event()

            async def observe_api(request, body):
                response = await fixture.reply(request, body)

                if fixture.events[-1] == "hello":
                    hello.set()

                return response

            fixture.peer.response_factory = observe_api

            fixture.files.state.mkdir(mode=0o700)
            (prediction, runner) = open_fixture_prediction(fixture.root)
            (execution, artifacts) = runtime_facts(fixture.models, config)

            try:
                with (
                    patch.object(provider_process, "capture_interpreter_settings", return_value=settings),
                    patch.object(
                        provider_process,
                        "JobService",
                        ObservedService,
                    ),
                ):
                    task = asyncio.create_task(
                        provider_process.run_provider(
                            config,
                            prediction=prediction,
                            execution_identity=execution,
                            selected_artifacts=artifacts,
                            reporting=ReportingSettings.load(fixture.files.path),
                            load_reporting=partial(ReportingSettings.load, fixture.files.path),
                        )
                    )

                    try:
                        await asyncio.wait_for(hello.wait(), 3)
                        self.assertTrue(constructed.done())
                        remaining = captured_service.retry_seconds

                        self.assertGreater(remaining, 0.5)

                        with self.assertRaises(TimeoutError):
                            await asyncio.wait_for(fixture.discovered.wait(), min(remaining / 2, 0.5))

                        self.assertEqual(["hello"], fixture.events)
                        await asyncio.wait_for(fixture.discovered.wait(), remaining + 3)
                        self.assertEqual(0, captured_service.retry_seconds)
                    finally:
                        if constructed.done():
                            constructed.result().set()
                        else:
                            task.cancel()

                        await asyncio.wait_for(asyncio.shield(task), 10)

                fixture.assert_lifetime_released()
            finally:
                runner.close()

            model.response_status = 200
            model.response_headers = ((b"content-type", b"application/json"),)
            model.response_body = tool_reply("recovered", "prepare_smiles", {"smiles": "CCl", "requested_count": 2})
            second = InputInterpreter(settings.new_interpreter, secrets=settings.diagnostic_secrets)

            try:
                observation = json.loads(await second.run(instructions, capability))

                self.assertEqual("selected", observation["outcome"])
                self.assertIs(captured_service, settings.services[0])
                self.assertIsNot(first._conversation, second._conversation)
                capability.prepare_smiles.assert_awaited_once_with(smiles="CCl", requested_count=2)
                self.assertIsNone(captured_service.last_failure)
            finally:
                await second.retire()

    async def test_declared_selected_members_exclude_acquisition_metadata(self):
        async with ProcessPeers() as fixture:
            models = json.loads(fixture.models.read_bytes())
            models["dictionary"]["archive"] = {"PRIVATE_ACQUISITION": "PRIVATE_CANARY"}
            models["checkpoint_archive"]["archive"] = {"PRIVATE_ACQUISITION": "PRIVATE_CANARY"}

            fixture.models.write_text(json.dumps(models))
            (execution, selected) = runtime_facts(fixture.models, fixture.config)

            self.assertEqual(
                execution,
                {
                    "startup_configuration_sha256": fixture.config.source_sha256,
                    "prediction_declaration_sha256": hashlib.sha256(fixture.models.read_bytes()).hexdigest(),
                },
            )

            self.assertEqual({"dictionary", "elements"}, set(selected))

            for member in (
                selected["dictionary"],
                *(
                    member
                    for pair in selected["elements"].values()
                    for member in pair.values()
                ),
            ):
                self.assertEqual({"archive_sha256", "member", "size", "sha256"}, set(member))

            self.assertNotIn("PRIVATE", json.dumps((execution, selected)))
            self.assertEqual([], fixture.peer.requests)
            self.assertFalse(fixture.files.state.exists())

    async def test_signed_startup_discovery_and_sigterm_release_the_lifetime(self):
        async with ProcessPeers() as fixture:
            fixture.files.state.mkdir(mode=0o700)
            process = await fixture.start()
            discovered = asyncio.create_task(fixture.discovered.wait())

            try:
                (finished, _pending) = await asyncio.wait(
                    (discovered, fixture.output),
                    timeout=5,
                    return_when=asyncio.FIRST_COMPLETED
                )

                if discovered not in finished:
                    detail = (
                        fixture.output.result()
                        if fixture.output in finished
                        else (b"", b"Foreground did not reach discovery")
                    )

                    self.fail((detail[0] + detail[1]).decode()[-8192:])
            finally:
                discovered.cancel()
                await asyncio.gather(discovered, return_exceptions=True)

            process.send_signal(signal.SIGTERM)
            (stdout, stderr) = await asyncio.wait_for(asyncio.shield(fixture.output), 5)

            self.assertEqual(0, process.returncode, msg=stderr.decode())
            self.assertEqual(["hello", "jobs"], fixture.events[:2])
            self.assertEqual("peaks_from_mol", fixture.hello_documents[0]["analysis_offerings"][0]["analysis_kind_ref"])
            self.assertEqual([], fixture.hello_documents[-1]["analysis_offerings"])
            fixture.assert_lifetime_released()
            self.assertTrue((fixture.root / "events.jsonl").read_text())
            self.assertNotIn(b"PRIVATE", stdout + stderr)


class ProcessDiagnosticTests(unittest.TestCase):
    def test_reviewed_protocol_and_input_causes_remain_actionable_after_cleanup_failure(self):
        for cause in (
            WorkerProtocolError("Scientific reply belongs to another worker allocation"),
            InputRejected("Cannot read coordinates at line 4: x, y and z must be numbers"),
        ):
            failure = PreparationRetirementFailed(
                (("source", OSError(errno.EIO, "PRIVATE cleanup")),),
                operation_failure=cause
            )

            report = json.dumps(failure_evidence(failure, secrets=()))

            self.assertIn(str(cause), report)
            self.assertNotIn("PRIVATE", report)

    def test_interpreter_endpoint_index_and_replaced_interruption_cause_remain_visible(self):
        previous = OSError(errno.ECONNRESET, "PRIVATE prior reason")
        cancelled = asyncio.CancelledError("PRIVATE cancellation")
        conversation = ConversationRetirementFailed(((0, cancelled),), cause=cancelled)
        conversation.interruption_cause = previous
        cancelled.__cause__ = conversation
        preparation = PreparationRetirementFailed((("interpreter", cancelled),), operation_failure=conversation)
        preparation.interruption_cause = previous
        report = json.dumps(failure_evidence(preparation, secrets=()))

        self.assertIn("endpoint_index = 0 cleanup", report)
        self.assertIn('"errno": 104', report)
        self.assertIn("interruption cause", report)
        self.assertNotIn("PRIVATE", report)

    def test_nested_lifecycle_api_and_independent_cleanup_survive_with_correlation_and_effects(self):
        response = HttpResponse(
            503,
            ((b"x-request-id", b"request:operator-proof"), (b"x-private", b"PRIVATE_HEADER")),
            b"PRIVATE_BODY"
        )

        api = ApiFailure("read live Attempt inventory", "API returned HTTP 503", response=response)
        api.attempt_mutation_may_have_committed = True
        api.cause = OSError(errno.ECONNRESET, "PRIVATE transport cause")

        api.add_note("api_key=PRIVATE_NOTE")

        primary = ExecutionFailed(
            cause=api,
            outcome=None,
            api_failure=api,
            cleanup_failures=(),
            attempt=acknowledge_start(record(), admission()),
        )

        cleanup = OSError(errno.EIO, "PRIVATE_CLEANUP", "/PRIVATE_PATH")
        controller = ControllerFailed(primary, (cleanup,))
        rendered = json.dumps(failure_evidence(ExceptionGroup("Attempt work", [controller]), secrets=()))

        for useful in (
            "ControllerFailed",
            "ExecutionFailed",
            "ApiFailure",
            "request:operator-proof",
            '"status": 503',
            '"attempt_mutation_may_have_committed": true',
            '"errno": 5',
        ):
            self.assertIn(useful, rendered)

        self.assertNotIn("PRIVATE", rendered)
        self.assertIn('"errno": 104', rendered)
