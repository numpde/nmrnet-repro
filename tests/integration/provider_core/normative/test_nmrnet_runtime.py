"""Application composition supplies real SDK owners with the selected policies."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch, sentinel

from tests.fakes.attempt_store import record
from tests.fakes.attempts import retained_start, start_response
from tests.integration.nmrnet.config_ports import ConfigFiles

from nmrnet_inference.prediction_contribution import PredictionContribution, construct_prediction
from nmrnet_provider import config as config_module
from nmrnet_provider.config import load_provider_config
from nmrnet_provider.geometry_client import GeometryClient
from nmrnet_provider.interpreter import InputInterpreter
from nmrnet_provider.runtime import capture_interpreter_settings, new_input_preparation, open_prediction
from nmrnet_provider.runtime_logging import reporting_settings
from nmrnet_provider.smiles_client import SmilesClient
from provider_core.execution_setup import ExecutionSettings
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.attempt_record import AcknowledgedAttempt, acknowledge_start
from provider_core.uploads import JobUploads
from provider_core.validation.upstream.nmr.v1.attempt_response import read_start


def acknowledged_job(job_ref: str) -> AcknowledgedAttempt:
    pending = record()
    start = replace(pending, input=replace(pending.input, job_ref=job_ref), body=retained_start(job_ref=job_ref))

    admitted = read_start(
        start_response(job_ref=job_ref),
        job_ref=job_ref,
        analysis_kind_ref=start.analysis_kind_ref,
        provider_ref=start.scope.provider_ref,
    )

    return acknowledge_start(start, admitted)


class ConfiguredRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_interpreter_policy_and_transport_use_the_same_captured_revision(self):
        with tempfile.TemporaryDirectory() as temporary:
            files = ConfigFiles(temporary)
            selected = files.raw

            changes = {
                'interpretation_budget_seconds = 6': 'interpretation_budget_seconds = 7',
                'reject_combined_messages_and_tools_over_bytes = 65536': 'reject_combined_messages_and_tools_over_bytes = 4096',
                'end_model_visit_after_turns = 12': 'end_model_visit_after_turns = 4',
                'end_model_visit_after_rejections = 3': 'end_model_visit_after_rejections = 2',
                'total_http_attempts_per_turn = 2': 'total_http_attempts_per_turn = 3',
                'connection_timeout_seconds = 10': 'connection_timeout_seconds = 0.25',
                'retain_history_up_to_bytes = 1048576': 'retain_history_up_to_bytes = 8192',
                'retain_history_up_to_records = 48': 'retain_history_up_to_records = 8',
                'retirement_seconds = 5': 'retirement_seconds = 2',
                'request_bytes = 65536': 'request_bytes = 8192',
                'response_bytes = 262144': 'response_bytes = 4096',
                'error_response_bytes = 262144': 'error_response_bytes = 2048',
            }

            for (previous, replacement) in changes.items():
                selected = selected.replace(f'\n'
                    f'{previous}\n'.encode(),
                    f'\n'
                    f'{replacement}\n'.encode())

            files.write(selected)
            config = load_provider_config(files.path)
            captured = config_module.ConfigurationSnapshot.from_toml(selected).document['interpreter']

            files.write(b'PRIVATE broken replacement')
            files.key.unlink()

            with patch('nmrnet_provider.runtime.InterpreterSettings', wraps=InterpreterSettings) as configure:
                settings = capture_interpreter_settings(config)

            self.assertEqual(captured['policy'], configure.call_args.kwargs['policy'])
            self.assertEqual(('PRIVATE_MODEL_KEY',), settings.diagnostic_secrets)

            for endpoint in config.interpreter.endpoints:
                for (limit_name, limit_value) in captured['transport'].items():
                    self.assertEqual(limit_value, getattr(endpoint, limit_name))

    async def test_each_job_reuses_captured_services_with_its_own_input_owners(self):
        with tempfile.TemporaryDirectory() as temporary:
            files = ConfigFiles(temporary)

            files.write(files.raw.replace(b'recovery_attempts = 3', b'recovery_attempts = 5'))
            config = load_provider_config(files.path)
            settings = capture_interpreter_settings(config)
            reporting = reporting_settings("DEBUG")
            stopping = asyncio.Event()
            first_attempt = acknowledged_job("job:first")
            second_attempt = acknowledged_job("job:second")

            with (
                patch("nmrnet_provider.runtime.InputInterpreter", wraps=InputInterpreter) as interpreters,
                patch("nmrnet_provider.runtime.JobUploads", wraps=JobUploads) as uploads,
            ):
                first = new_input_preparation(
                    config,
                    first_attempt,
                    stopping=stopping,
                    interpreter_settings=settings,
                    on_notice=lambda *_: None,
                    reporting=reporting,
                )

                second = new_input_preparation(
                    config,
                    second_attempt,
                    stopping=stopping,
                    interpreter_settings=settings,
                    on_notice=lambda *_: None,
                    reporting=reporting,
                )

            try:
                self.assertIsNot(first, second)
                self.assertIsNot(first._chooser, second._chooser)
                self.assertIsNot(first._chooser._conversation, second._chooser._conversation)
                self.assertEqual(2, interpreters.call_count)

                for call in interpreters.call_args_list:
                    self.assertIs(call.args[0].func.__self__, settings)
                    self.assertIs(call.args[0].keywords["reporting"], reporting)
                    self.assertEqual(("PRIVATE_MODEL_KEY",), call.kwargs["secrets"])

                self.assertEqual([call.args[0] for call in uploads.call_args_list], ["job:first", "job:second"])

                for call in uploads.call_args_list:
                    self.assertIs(call.kwargs["limits"], config.uploads.limits)
                    self.assertEqual(5, call.kwargs["recovery"].maximum_attempts)
                    self.assertEqual(call.kwargs["store_origin"], config.uploads.store_origin)
                    self.assertIs(call.kwargs["api"].identity, config.api.identity)

                self.assertIsNot(first._transports[0][1], second._transports[0][1])
                self.assertIsNot(first._transports[1][1], second._transports[1][1])

                for owner in (first, second):
                    self.assertIs(owner._allocate_reader.func, GeometryClient)
                    self.assertIs(owner._allocate_generator.func, SmilesClient)
                    self.assertIs(owner._allocate_reader.keywords["policy"], config.service.native)
                    self.assertIs(owner._allocate_generator.keywords["policy"], config.service.native)
                    self.assertIs(owner._allocate_reader.keywords["reporting"], reporting)
                    self.assertIs(owner._allocate_generator.keywords["reporting"], reporting)
            finally:
                await first.retire()
                await second.retire()

    def test_model_call_uses_selected_declaration_and_production_sdk_ports(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = load_provider_config(ConfigFiles(temporary).path)

            with patch.object(
                ExecutionSettings,
                "open_process_call",
                autospec=True,
                return_value=sentinel.call
            ) as opened:
                reporting = reporting_settings("INFO")
                result = open_prediction(config, declaration_sha256="a" * 64, reporting=reporting)

            self.assertIs(result, sentinel.call)
            fields = opened.call_args.kwargs

            self.assertIs(fields["load_reporting"](), reporting)

            self.assertIs(fields["contribution_type"], PredictionContribution)
            self.assertIs(fields["constructor"], construct_prediction)
            self.assertIs(fields["method"], PredictionContribution.predict)
            self.assertIs(fields["identity_method"], PredictionContribution.runtime_identity)

            self.assertEqual(
                fields["startup"],
                {
                    "declaration_path": "/input/prediction-models.json",
                    "weight_root": "/weight",
                    "checkpoint_root": "/checkpoints",
                    "expected_declaration_sha256": "a" * 64,
                },
            )

            self.assertEqual("/native/prediction/runner.sock", fields["runner"]["socket"])
            self.assertEqual("/native/prediction/.owner-session.lock", fields["runner"]["lease_file"])
            self.assertEqual("prediction", fields["runner"]["role"])
            self.assertEqual(fields["runner"]["startup_seconds"], config.service.native.phase_seconds)
            self.assertEqual(fields["runner"]["retirement_seconds"], config.service.native.allocation_seconds)
