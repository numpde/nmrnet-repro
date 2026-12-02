"""Current foreground composition preserves routes, lifetime and safe evidence."""

import asyncio
import errno
import hashlib
import json
import signal
import unittest
from dataclasses import fields, replace

from tests.fakes.attempt_store import admission, record
from tests.integration.nmrnet.process_ports import ProcessPeers

from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.input_preparation import PreparationRetirementFailed
from nmrnet_provider.process import route_provider_config, runtime_facts
from nmrnet_provider.process_reports import failure_evidence
from nmrnet_provider.worker_protocol import WorkerProtocolError
from provider_core.api import ApiFailure
from provider_core.attempt_record import acknowledge_start
from provider_core.controller import ControllerFailed
from provider_core.conversation import ConversationRetirementFailed
from provider_core.execution import ExecutionFailed
from provider_core.transport import HttpResponse


class ForegroundProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_required_process_routes_reach_every_http_role_without_changing_owner_settings(self):
        async with ProcessPeers() as fixture:
            original = fixture.config
            first = original.interpreter.endpoints[0]
            second = replace(first, spec=replace(first.spec, configuration_id="secondary"))
            original = replace(original, interpreter=replace(original.interpreter, endpoints=(first, second)))
            routed = route_provider_config(
                original, api="/routes/api.sock", interpreter="/routes/model.sock", store="/routes/store.sock"
            )
            pairs = [
                (original.api.http, routed.api.http, "/routes/api.sock"),
                (original.uploads.http, routed.uploads.http, "/routes/store.sock"),
            ]
            for old, new, socket_path in pairs:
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
            self.assertEqual(routed.interpreter.timeout_seconds, original.interpreter.timeout_seconds)
            with self.assertRaises(ValueError):
                route_provider_config(original, api="/routes/api.sock", interpreter="relative.sock", store="/routes/store.sock")
            for old, new in zip(original.interpreter.endpoints, routed.interpreter.endpoints, strict=True):
                self.assertIs(new.spec, old.spec)
                self.assertIs(new.trust, old.trust)
                self.assertIsNone(old.proxy_socket)
                self.assertEqual("/routes/model.sock", new.proxy_socket)
                self.assertEqual((new.request_bytes, new.response_bytes), (old.request_bytes, old.response_bytes))

    async def test_declared_selected_members_exclude_acquisition_metadata(self):
        async with ProcessPeers() as fixture:
            models = json.loads(fixture.models.read_bytes())
            models["dictionary"]["archive"] = {"PRIVATE_ACQUISITION": "PRIVATE_CANARY"}
            models["checkpoint_archive"]["archive"] = {"PRIVATE_ACQUISITION": "PRIVATE_CANARY"}
            fixture.models.write_text(json.dumps(models))
            execution, selected = runtime_facts(fixture.models, fixture.config)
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
                *(member for pair in selected["elements"].values() for member in pair.values()),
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
                finished, _pending = await asyncio.wait(
                    (discovered, fixture.output), timeout=5, return_when=asyncio.FIRST_COMPLETED
                )
                if discovered not in finished:
                    detail = (
                        fixture.output.result() if fixture.output in finished else (b"", b"Foreground did not reach discovery")
                    )
                    self.fail((detail[0] + detail[1]).decode()[-8192:])
            finally:
                discovered.cancel()
                await asyncio.gather(discovered, return_exceptions=True)
            process.send_signal(signal.SIGTERM)
            stdout, stderr = await asyncio.wait_for(asyncio.shield(fixture.output), 5)
            self.assertEqual(0, process.returncode, msg=stderr.decode())
            self.assertEqual(["hello", "jobs"], fixture.events[:2])
            self.assertEqual(fixture.hello_documents[0]["analysis_offerings"][0]["analysis_kind_ref"], "peaks_from_mol")
            self.assertEqual(fixture.hello_documents[-1]["analysis_offerings"], [])
            fixture.assert_lifetime_released()
            self.assertTrue((fixture.root / "events.jsonl").read_text())
            self.assertNotIn(b"PRIVATE", stdout + stderr)


class ProcessDiagnosticTests(unittest.TestCase):
    def test_reviewed_protocol_and_input_causes_remain_actionable_after_cleanup_failure(self):
        for cause in (
            WorkerProtocolError("Scientific reply belongs to another worker allocation"),
            InputRejected("Cannot read coordinates at line 4: x, y and z must be numbers"),
        ):
            failure = PreparationRetirementFailed((("source", OSError(errno.EIO, "PRIVATE cleanup")),), operation_failure=cause)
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
            503, ((b"x-request-id", b"request:operator-proof"), (b"x-private", b"PRIVATE_HEADER")), b"PRIVATE_BODY"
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
