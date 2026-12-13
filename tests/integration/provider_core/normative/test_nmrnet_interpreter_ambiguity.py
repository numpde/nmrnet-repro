"""Scripted probe mechanics are separate from a selected real-model decision."""

import asyncio
import json
import signal
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from interpreter_ambiguity import _run_signalled, admit_selection, batch_budget, load_cases, run_batch
from tests.integration.nmrnet.ambiguity_ports import format_carrier, scripted_carrier, selected_files, settings

from provider_core.chat_process import SupervisedChatTransport


class InterpreterAmbiguityProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_signal_cancels_original_operation_and_repeated_signal_preserves_cleanup(self):
        (entered, cleaning, release) = (asyncio.Event(), asyncio.Event(), asyncio.Event())
        callbacks = {}
        previous = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}

        async def operation():
            entered.set()

            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()

        def install(number, handler):
            callbacks[number] = handler

            return previous[number]

        with (
            patch("provider_core.process_signals.signal.signal", side_effect=install) as restore,
        ):
            task = asyncio.create_task(_run_signalled(operation()))

            await entered.wait()
            callbacks[signal.SIGTERM](signal.SIGTERM, None)
            await cleaning.wait()
            callbacks[signal.SIGINT](signal.SIGINT, None)
            self.assertEqual(1, task.cancelling())
            self.assertFalse(task.done())
            release.set()

            with self.assertRaises(asyncio.CancelledError):
                await task

            self.assertEqual({call.args for call in restore.call_args_list[-2:]}, set(previous.items()))

    def test_configuration_admission_uses_the_provider_endpoint_and_clock_policies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = selected_files(root)

            (selected, profile) = admit_selection(
                files.path,
                proxy_socket="/fixture/interpreter.sock",
                probe="ambiguity"
            )

            self.assertEqual(
                (selected.policy['interpretation_budget_seconds'], selected.endpoints[0].retirement_seconds),
                (45, 5),
            )

            self.assertEqual("PRIVATE_PROBE_KEY", selected.endpoints[0].spec.api_key)
            self.assertEqual("/fixture/interpreter.sock", selected.endpoints[0].proxy_socket)
            self.assertEqual("https://model.example/chat", selected.endpoints[0].spec.url)
            self.assertEqual(260, profile["process_seconds"])
            self.assertEqual(280, profile["host_seconds"])
            self.assertEqual(64, len(profile["configuration_sha256"]))
            self.assertNotIn("PRIVATE_PROBE_KEY", json.dumps(profile))
            self.assertFalse((root / "unmounted/model.key").exists())

    def test_deadline_covers_every_exchange_close_and_final_retirement(self):
        with tempfile.TemporaryDirectory() as directory:
            selected = settings(Path(directory))

            self.assertEqual({"process_seconds": 260, "host_seconds": 280}, batch_budget(selected, probe="ambiguity"))

    async def test_fixed_batch_records_attributed_categories_without_preparation_or_transcripts(self):
        cases = load_cases(Path("/workspace/tests/fixtures/preparation/interpreter_ambiguity.json"), probe="ambiguity")
        carriers = [scripted_carrier(case) for case in cases]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"

            output.mkdir(mode=0o700)
            selected = settings(root)
            endpoint = replace(selected.endpoints[0], error_response_bytes=2048)
            selected = replace(selected, endpoints=(endpoint,))

            with (
                patch("provider_core.chat.ChatEndpoint", side_effect=carriers) as endpoint_constructor,
                patch("provider_core.chat.SupervisedChatTransport", wraps=SupervisedChatTransport) as transport,
            ):
                result = await run_batch(
                    selected,
                    cases,
                    output=output,
                    configuration_sha256="a" * 64,
                    probe="ambiguity"
                )

            self.assertEqual(4, transport.call_count)

            self.assertEqual(
                {"/fixture/interpreter.sock"},
                {
                    call.kwargs["proxy_socket"]
                    for call in transport.call_args_list
                }
            )

            self.assertEqual(
                {2048},
                {
                    call.kwargs['error_response_bytes']
                    for call in endpoint_constructor.call_args_list
                }
            )

            self.assertEqual(result, 0)
            summary = json.loads((output / "result.json").read_bytes())

            self.assertFalse(summary["authenticated_api_jobs"])
            self.assertEqual(4, summary["cases_passed"])
            self.assertEqual("input_problem_decisions", summary["evidence_scope"])

            for (case, carrier) in zip(cases, carriers, strict=True):
                observed = json.loads((output / (case["id"] + ".json")).read_bytes())

                self.assertEqual(observed["issue"], case["expected_issue"])
                self.assertEqual(observed["expected_issue"], case["expected_issue"])
                self.assertEqual([], observed["preparation_attempts"])
                self.assertEqual("model_reported_input_problem", observed["interpretation"]["outcome"])
                self.assertFalse(observed["independently_verified"])
                self.assertNotIn("PRIVATE_PROBE_KEY", json.dumps(observed))
                self.assertNotIn("DISTINCT_REPORT_CANARY", json.dumps(observed))
                self.assertNotIn("messages", observed)
                carrier.retire.assert_awaited()

                # silent-defaults: allow-contract -- Attached cases inspect their Upload and source before reporting; cases without attachments report in one turn.
                self.assertEqual(carrier.complete.await_count, 3 if case["attachment"] else 1)

                if case["attachment"]:
                    messages = carrier.complete.await_args.args[0]

                    content = next(
                        message["content"]
                        for message in messages
                        if message.get("tool_call_id") == "source"
                    )

                    self.assertEqual(
                        json.loads(content)["value"],
                        {
                            "job_ref": "job:ambiguity-" + case["id"],
                            "upload_ref": "upload:sha256:" + "1" * 64,
                            "byte_length": 512,
                            "content_hash": "sha256:" + "2" * 64,
                            "container": "direct",
                            "members": [],
                        },
                    )

                    self.assertEqual(0, observed["interpretation"]["corrections"])


class InterpreterFormatChoiceProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_three_choices_use_production_tools_and_capture_arguments_without_preparation(self):
        cases = load_cases(Path("/workspace/tests/fixtures/preparation/interpreter_formats.json"), probe="formats")
        changes = {"mol": {}, "pdb": {"alternate_location": "A", "member": None}, "mol2": {}}
        carriers = [format_carrier(case, changes=changes[case["id"]]) for case in cases]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"

            output.mkdir(mode=0o700)
            selected = settings(root)

            with patch("provider_core.chat.ChatEndpoint", side_effect=carriers):
                result = await run_batch(selected, cases, output=output, configuration_sha256="a" * 64, probe="formats")

            self.assertEqual(result, 0)
            summary = json.loads((output / "result.json").read_bytes())

            self.assertEqual(3, summary["cases_passed"])
            self.assertEqual("prepare_upload_arguments", summary["evidence_scope"])
            self.assertFalse(summary["scientific_work_performed"])

            for (case, carrier) in zip(cases, carriers, strict=True):
                observed = json.loads((output / (case["id"] + ".json")).read_bytes())
                arguments = json.loads(observed["tool_arguments_json"])

                self.assertEqual(arguments["source_format"], case["source_format"])
                self.assertEqual(arguments["selection"], case["selection"])

                if case["id"] == "pdb":
                    self.assertEqual("A", arguments["alternate_location"])
                    self.assertIsNone(arguments["member"])

                self.assertEqual("angstrom", arguments["source_unit"])
                self.assertEqual(3, observed["interpretation"]["visits"][-1]["turns_started"])
                self.assertTrue(observed["passed"])
                self.assertFalse(observed["scientific_preparation_performed"])
                self.assertNotIn("messages", observed)
                self.assertNotIn("PRIVATE_PROBE_KEY", json.dumps(observed))
                carrier.retire.assert_awaited()
                self.assertEqual(3, carrier.complete.await_count)

    def test_three_case_budget_and_admission_profile_cannot_be_mistaken_for_ambiguity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = selected_files(root)
            (selected, profile) = admit_selection(files.path, proxy_socket="/fixture/interpreter.sock", probe="formats")

            self.assertEqual({"process_seconds": 210, "host_seconds": 230}, batch_budget(selected, probe="formats"))
            self.assertEqual("formats", profile["probe"])
            self.assertEqual(3, profile["case_count"])
