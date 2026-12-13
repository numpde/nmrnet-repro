"""Current source clients retain SDK processes and distinguish source refusals.

The table/XYZ readers are real; the operational-failure case injects only the
native reader exception. No molecular model or external interpreter runs here.
"""

import json
import hashlib
from io import BytesIO
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import DEFAULT, AsyncMock, Mock
from zipfile import ZIP_STORED, ZipFile

from nmr_diagnostics import Sensitivity, render

from tests.fakes.runner import RunningSupervisor
from tests.fakes.uploads import UPLOAD_REF
from tests.integration.nmrnet.smiles_ports import InputPorts, SessionPorts

from nmrnet_provider.geometry_client import GeometryClient
from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.source_call import NativePolicy, execution_settings
from provider_core.conversation_errors import ToolRejected
from provider_core.analysis import AnalysisFailure
from provider_core.diagnostic_reporting import AttemptDiagnostic, ReportingSettings
from provider_core.interpreter import InterpretationInputRejected
from provider_core.process_wire import decoded_error_evidence
from provider_core.uploads import VerifiedUpload


class SourceCallTests(unittest.IsolatedAsyncioTestCase):
    def test_policy_host_timeout_reaches_the_sdk_execution_settings(self):
        policy = NativePolicy(5, 5, 5, control_exchange_seconds=3.5)

        self.assertEqual(3.5, execution_settings(policy, 5).host["control_exchange_seconds"])

    def runner(self, *, fail_read=False):
        bootstrap = "from provider_core.process_worker import main\n"

        if fail_read:
            bootstrap += (
                "from unittest.mock import patch\n"
                "with patch('nmrnet_provider.source_contribution.read_records', side_effect=OSError(5, 'private native read failure')):\n"
                "    main()\n"
            )
        else:
            bootstrap += "main()\n"

        runner = RunningSupervisor(role="reader", worker_argv=(sys.executable, "-c", bootstrap))

        self.addCleanup(runner.close)

        return runner

    def client(self, runner):
        permission = Mock()
        client = GeometryClient(
            policy=NativePolicy(5, 5, 5), require_execution=permission,
            max_members=4096, max_listing_bytes=16384,
        )

        # These are fixture-owned SDK endpoints, replacing only deployment paths.
        client.runner = {
            **client.runner,
            "socket": str(runner.socket_path),
            "lease_file": str(runner.endpoint / ".owner-session.lock"),
        }

        self.addAsyncCleanup(client.retire)

        return (client, permission)

    async def test_two_one_use_calls_keep_exact_atom_order_and_retire_before_replacement(self):
        runner = self.runner()

        for (source, coordinates) in (
            (
            b"H 0 0 0\n"
            b"C 1.09 0 0\n",
            [1.09, 0, 0]
        ),
            (
                b"C 0 0 0\n"
            b"H 0 1.09 0\n",
                [0, 1.09, 0]
            )
        ):
            (client, permission) = self.client(runner)
            (geometry,) = await client.read(source, source_format="table", source_unit="angstrom", selection=None)
            packet = json.loads(geometry.request_bytes)

            self.assertEqual(packet["atoms"], [row.split()[0].decode() for row in source.splitlines()])
            self.assertEqual(packet["coordinates"][1], coordinates)
            self.assertEqual((1, 2), geometry.source_positions)
            self.assertGreaterEqual(permission.call_count, 1)
            await client.retire()
            self.assertTrue(client.call.host.retired)
            self.assertEqual([], list(runner.scratch.iterdir()))

        self.assertNotIn("rdkit", sys.modules)
        self.assertNotIn("torch", sys.modules)

    async def test_expected_source_rejection_is_correctable_after_sdk_retirement(self):
        runner = self.runner()
        (client, _permission) = self.client(runner)

        with self.assertRaises(ToolRejected):
            await client.read(
                b"invalid private geometry",
                source_format="table",
                source_unit="angstrom",
                selection=None
            )

        await client.retire()
        self.assertTrue(client.call.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_archive_refusal_keeps_original_typed_reader_diagnostic_without_source_permission(self) -> None:
        """A native refusal keeps its type and locations without granting input disclosure."""

        runner = self.runner()
        (client, _permission) = self.client(runner)

        with self.assertRaises(ToolRejected) as caught:
            await client.inspect_upload(b"PK\x03\x04PRIVATE_TRUNCATED_ARCHIVE")

        diagnostic = caught.exception.retained_diagnostic()
        operator_text = render(diagnostic, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.OPERATOR}))

        self.assertEqual("InputReadError", diagnostic.error_type)
        self.assertIn("nmr_input", operator_text)
        self.assertEqual(frozenset(), caught.exception.input_origins)
        self.assertNotIn("PRIVATE_TRUNCATED_ARCHIVE", operator_text)

        await client.retire()

        self.assertTrue(client.call.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_selected_job_upload_keeps_native_facts_for_correction_and_terminal_failure(self) -> None:
        """The native reader is real; acquisition and exhausted interpretation are controlled ports."""

        await self.selected_upload_failure(fail_worker_retirement=False, fail_chooser_retirement=False)

    async def test_known_source_refusal_survives_worker_and_chooser_cleanup_failure(self) -> None:
        """Cleanup retries retain the same source refusal and never start prediction."""

        for fail_chooser in (False, True):
            with self.subTest(chooser_retirement_fails=fail_chooser):
                await self.selected_upload_failure(fail_worker_retirement=True, fail_chooser_retirement=fail_chooser)

    async def selected_upload_failure(self, *, fail_worker_retirement: bool, fail_chooser_retirement: bool) -> None:
        ports = SessionPorts()

        reporting = ReportingSettings.from_config(
            {
                "logging": {"level": "WARNING"},
                "diagnostics": {
                    "operator": ["public", "input", "operator", "external"],
                    "job": ["public", "input"],
                },
            }
        )

        stream = BytesIO()
        member_name = "SOURCE_FACT_CURRENT_JOB-PRIVATE_MODEL_KEY.xyz"

        with ZipFile(stream, "w", compression=ZIP_STORED) as writer:
            writer.writestr("existing.xyz",
                b"1\n"
                b"Authored oxygen\n"
                b"O 0 0 0\n")

        source = stream.getvalue()

        ports.uploads.acquire.return_value = VerifiedUpload(
            ports.instructions.job_ref,
            UPLOAD_REF,
            len(source),
            "sha256:" + hashlib.sha256(source).hexdigest(),
            source,
        )

        runner = self.runner()
        (client, _permission) = self.client(runner)
        corrections = []
        chooser_retire = AsyncMock()

        if fail_worker_retirement:
            client.retire = AsyncMock(
                wraps=client.retire,
                side_effect=[RuntimeError("Worker cleanup refused once"), DEFAULT]
            )

        if fail_chooser_retirement:
            chooser_retire.side_effect = [RuntimeError("Chooser cleanup refused once"), None]

        async def choose(_instructions, capability):
            try:
                await capability.prepare_upload(
                    UPLOAD_REF,
                    member=member_name,
                    source_format="xyz",
                    source_unit="angstrom",
                    selection=(1,),
                )
            except ToolRejected as refusal:
                corrections.append(refusal)
                raise InterpretationInputRejected("The fixture exhausted its interpretation choices.") from refusal

        owner = ports.owner(
            choose,
            allocate_reader=Mock(return_value=client),
            diagnostic_secrets=("PRIVATE_MODEL_KEY",),
            chooser=SimpleNamespace(run=choose, retire=chooser_retire),
            reporting=reporting,
        )

        session = ports.make_session(owner, reporting=reporting)

        self.addAsyncCleanup(session.retire)

        outcome = await session.prepare(
            ports.acknowledged,
            ports.instructions,
            report_condition=SimpleNamespace(require_execution=lambda: None),
        )

        self.assertIsInstance(outcome, AnalysisFailure)
        self.assertEqual(0 if fail_worker_retirement else 1, len(corrections))

        if corrections:
            correction = corrections[0]

            feedback = render(
                correction.retained_diagnostic(),
                allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT}),
                origins=correction.input_origins,
            )

            self.assertIn("SOURCE_FACT_CURRENT_JOB", feedback)
            self.assertNotIn("PRIVATE_MODEL_KEY", feedback)

        self.assertEqual(1, len(outcome.input_diagnostics))

        terminal = AttemptDiagnostic(
            ports.acknowledged,
            outcome.error,
            reporting=outcome.reporting,
            input_diagnostics=outcome.input_diagnostics,
        ).job_text(ports.acknowledged, outcome_summary=outcome.message)

        self.assertIn("SOURCE_FACT_CURRENT_JOB", terminal)
        self.assertNotIn("PRIVATE_MODEL_KEY", terminal)
        self.assertNotIn(b"PRIVATE_MODEL_KEY", outcome.evidence.content)
        self.assertEqual([], ports.worker.events)

        if fail_worker_retirement:
            self.assertFalse(client.call.host.retired)
            self.assertIn("Worker cleanup refused once", render(outcome.error, allowed=frozenset(Sensitivity)))

        if fail_chooser_retirement:
            self.assertIn("Chooser cleanup refused once", render(outcome.error, allowed=frozenset(Sensitivity)))

        await session.retire()

        self.assertTrue(client.call.host.retired)

    async def test_native_operational_failure_is_not_model_feedback_or_scientific_submission(self):
        runner = self.runner(fail_read=True)
        (client, _permission) = self.client(runner)
        ports = InputPorts()

        async def choose(_instructions, capability):
            await capability.prepare_upload(UPLOAD_REF, source_format="xyz", source_unit="angstrom", selection=(1,))

        owner = ports.owner(choose, allocate_reader=Mock(return_value=client))

        self.addAsyncCleanup(owner.retire)

        with self.assertRaises(OSError) as caught:
            await owner.prepare(ports.instructions, require_execution=lambda: None)

        remote = decoded_error_evidence(caught.exception)

        self.assertEqual("builtins.OSError", remote.original_type)
        self.assertEqual("[Errno 5] private native read failure", remote.message)
        self.assertIsNone(owner._candidate)
        self.assertNotIsInstance(caught.exception, InputRejected)
        ports.allocate_generator.assert_not_called()
        self.assertTrue(client.call.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))
