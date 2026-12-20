"""Qualify the NMRNet operation through actual SDK workers without model weights."""

import asyncio
import errno
import hashlib
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.fakes.attempt_store import admission, record
from tests.fakes.execution import unexpected_condition
from tests.fakes.job_input import facts, response
from tests.fakes.runner import RunningSupervisor
from tests.integration.nmrnet.prediction_process_worker import (
    construct_prediction_fixture,
    construct_prediction_from_files_fixture,
    selected_artifacts,
)
from tests.integration.nmrnet.session_ports import CoordinateJsonPreparation

from nmrnet_inference.prediction_contribution import PredictionBatch, PredictionContribution
from nmrnet_provider.input_geometry import prepare_json
from nmrnet_provider.prepared_input import PreparedJobInput
from nmrnet_provider.process_reports import failure_evidence
from nmrnet_provider.session import NMRNetSession
from provider_core.attempt_record import acknowledge_start
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.execution import ExecutionStopped
from provider_core.execution_setup import ExecutionSettings
from provider_core.hosting import CleanupObservation, Failure
from provider_core.process_wire import RemoteScienceError, decoded_error_evidence
from provider_core.validation.upstream.nmr.v1.job_input import verify_job_input


class PredictionContributionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "events.jsonl").touch()
        self.operator_reporting = ReportingSettings.from_config({
            "logging": {"level": "INFO"},
            "diagnostics": {"operator": ["public", "input", "operator", "external"]},
        })

    def events(self, event):
        return [
            item for line in (self.root / "events.jsonl").read_text().splitlines() if (item := json.loads(line))["event"] == event
        ]

    async def wait_for(self, path):
        async with asyncio.timeout(5):
            while not path.exists():
                await asyncio.sleep(0.01)

    # silent-defaults: allow-contract -- Ordinary cases use the deterministic constructor/declaration and production ten-second grace; stop witnesses explicitly shorten grace only.
    def prediction(
        self, scenario, *, constructor=construct_prediction_fixture, expected_declaration_sha256="a" * 64, stop_grace=10
    ):
        worker = Path(__file__).resolve().parents[1] / "prediction_process_worker.py"
        runner = RunningSupervisor(
            operation_seconds=None, role="prediction", worker_argv=(sys.executable, "-I", "-B", str(worker))
        )
        self.addCleanup(runner.close)
        operation_policy = {
            "queue_stop_request_seconds": 5,
            "execution_stop_request_seconds": 5,
            "execution_stop_grace_seconds": stop_grace,
            "cleanup_overdue_flag_seconds": 5,
            "reject_encoded_input_over_bytes": 2 * 1024 * 1024,
            "reject_encoded_result_over_bytes": 2 * 1024 * 1024,
        }
        settings = ExecutionSettings(
            {
                "backend": "process",
                "host": {
                    "input_bytes": 2 * 1024 * 1024,
                    "result_bytes": 2 * 1024 * 1024,
                    "state_values": 1,
                    "progress_records": 1,
                    "initialization_seconds": 5,
                    # silent-defaults: allow-contract -- Uncooperative-child witnesses shorten only fixture retirement; production allocation budgets are asserted in native-factory tests.
                    "retirement_seconds": 0.2 if scenario.startswith("uncooperative") else 5,
                },
                "operation_policy": operation_policy,
                "resource_requirement": [],
                "error_policy": {
                    "max_attempts": 2,
                    "retry_scientific_failures": True,
                    # silent-defaults: allow-contract -- Only the deadline witness uses a budget shorter than its deliberate backoff; other scenarios allow ordinary process startup.
                    "total_seconds": 0.2 if scenario == "expired-backoff" else 10,
                    # silent-defaults: allow-contract -- The deadline scenario deliberately cannot reach replacement; ordinary retry witnesses avoid an unnecessary one-second delay.
                    "backoff_initial_seconds": 1 if scenario in ("expired-backoff", "permission-backoff") else 0.01,
                    # silent-defaults: allow-contract -- Keep the same deterministic backoff ceiling for each scenario's two-attempt policy.
                    "backoff_max_seconds": 1 if scenario in ("expired-backoff", "permission-backoff") else 0.01,
                },
            }
        )
        call = settings.open_process_call(
            runner={
                "socket": str(runner.socket_path),
                "lease_file": str(runner.endpoint / ".owner-session.lock"),
                "role": "prediction",
                "startup_seconds": 5,
                "retirement_seconds": 5,
            },
            contribution_type=PredictionContribution,
            constructor=constructor,
            startup={
                "root": str(self.root),
                "scenario": scenario,
                "expected_declaration_sha256": expected_declaration_sha256,
                "declaration_path": str(self.root / "models.json"),
                "weight_root": str(self.root / "weight"),
                "checkpoint_root": str(self.root / "checkpoints"),
            },
            method=PredictionContribution.predict,
            identity_method=PredictionContribution.runtime_identity,
        )
        if scenario == "uncooperative-cleanup":

            async def observe_held_cleanup():
                with self.assertRaises(OSError) as failure:
                    await call.close()
                self.assertEqual(errno.EIO, failure.exception.errno)
                self.assertFalse(call.host.retired)

            self.addAsyncCleanup(observe_held_cleanup)
        elif scenario == "uncooperative":

            async def observe_forced_retirement():
                with self.assertRaises(ExceptionGroup):
                    await call.close()
                self.assertTrue(call.host.retired)

            self.addAsyncCleanup(observe_forced_retirement)
        elif scenario in ("first-head-cleanup", "later-geometry-cleanup"):

            async def observe_failed_cleanup():
                try:
                    await call.close()
                except ExceptionGroup as failure:
                    self.assertIn("Fixture independent cleanup failed", json.dumps(failure_evidence(failure, secrets=(), reporting=self.operator_reporting)))
                self.assertTrue(call.host.retired)

            self.addAsyncCleanup(observe_failed_cleanup)
        else:
            self.addAsyncCleanup(call.close)
        return call, runner

    def batch(self):
        first = b'{ "atoms": ["H", "C"], "coordinate_unit": "angstrom", "coordinates": [[1,0,0],[2,0,0]] }'
        second = b'{"coordinate_unit":"angstrom","atoms":["C"],"coordinates":[[3,0,0]]}\n'
        return PredictionBatch(requests=(first, second))

    async def test_early_session_cancellation_retires_uncooperative_model_without_replay(self):
        prediction, runner = self.prediction("uncooperative", stop_grace=0.15)
        session, acknowledged, instructions = await self.scientific_session(prediction)
        prepared = await session.prepare(acknowledged, instructions, report_condition=unexpected_condition)
        invocation = asyncio.create_task(session.execute(prepared, report_condition=unexpected_condition))
        await self.wait_for(self.root / "model-entered")
        invocation.cancel()
        completed, _ = await asyncio.wait({invocation}, timeout=3)
        self.assertIn(invocation, completed, msg="Cancellation must use stop grace, not wait for the five-second execution allowance")
        with self.assertRaises(BaseExceptionGroup) as caught:
            await invocation
        rendered = json.dumps(failure_evidence(caught.exception, secrets=()))
        self.assertIn("CancelledError", rendered)
        self.assertIn("ExecutionStopGraceExpired", rendered)
        self.assertTrue(prediction.closed)
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual([1], [event["head"] for event in self.events("head")])
        self.assertEqual([[instructions.specification_bytes.hex()]], [event["requests"] for event in self.events("prepare")])

    async def test_failed_grace_retirement_retains_exact_admitted_batch_and_blocks_redispatch(self):
        prediction, _ = self.prediction("uncooperative-cleanup", stop_grace=0.15)
        batch = self.batch()

        class BatchPreparation(CoordinateJsonPreparation):
            async def prepare(self, _instructions, *, require_execution):
                require_execution()
                return PreparedJobInput(
                    # repo-check: allow-tuple-generator -- This fixture admits the complete ordered two-geometry batch before session execution.
                    tuple(prepare_json(raw) for raw in batch.requests),
                    "direct_coordinate_json",
                    output=self.output,
                )

        session, acknowledged, instructions = await self.scientific_session(
            prediction, input_preparation=BatchPreparation()
        )
        prepared = await session.prepare(acknowledged, instructions, report_condition=unexpected_condition)
        cleanup_error = OSError(errno.EIO, "NMRNet fixture retirement failed")

        async def failed_retirement():
            return CleanupObservation(0, False, False, (Failure("cleanup", cleanup_error),))

        with patch.object(prediction.host, "_shutdown", side_effect=failed_retirement):
            invocation = asyncio.create_task(session.execute(prepared, report_condition=unexpected_condition))
            await self.wait_for(self.root / "model-entered")
            invocation.cancel()
            completed, _ = await asyncio.wait({invocation}, timeout=3)
            self.assertIn(invocation, completed)
            with self.assertRaises(BaseExceptionGroup) as caught:
                await invocation
        rendered = json.dumps(failure_evidence(caught.exception, secrets=()))
        self.assertIn("CancelledError", rendered)
        self.assertIn("ExecutionStopGraceExpired", rendered)
        self.assertIn('"errno": 5', rendered)
        self.assertNotIn("AnalysisOutcomeUnresolved", rendered)
        self.assertTrue(prediction.closed)
        self.assertFalse(prediction.host.retired)
        analysis = prediction.host.active_analysis
        self.assertIsNotNone(analysis)
        self.assertEqual(1, len(analysis.operations))
        operation = next(iter(analysis.operations.values()))
        codec = prediction.host.hosted.call(method=PredictionContribution.predict).input_codec
        self.assertEqual(batch, codec.decode(operation.invocation.payload))
        with self.assertRaises(RuntimeError):
            await prediction(scientific_input=batch)
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual([1], [event["head"] for event in self.events("head")])
        self.assertEqual([[raw.hex() for raw in batch.requests]], [event["requests"] for event in self.events("prepare")])

    async def test_first_head_failure_replaces_worker_and_preserves_exact_batch_and_outcomes(self):
        prediction, runner = self.prediction("first-head")
        await prediction.start()
        batch = self.batch()
        permissions = []
        result = await prediction(scientific_input=batch, require_execution=lambda: permissions.append(True))
        self.assertEqual(2, len(self.events("start")))
        self.assertTrue(self.events("start")[1]["previous_retired"])
        self.assertEqual([[raw.hex() for raw in batch.requests]] * 2, [event["requests"] for event in self.events("prepare")])
        self.assertEqual(
            [hashlib.sha256(raw).hexdigest() for raw in batch.requests],
            [item["request_sha256"] for item in result.outcomes],
        )
        self.assertEqual([11.0, 12.0], [row["shift_ppm"] for row in result.outcomes[0]["prediction"]["predictions"]])
        self.assertTrue(result.outcomes[0]["provenance"]["artifacts"]["elements"])
        self.assertEqual("fixture-version", result.outcomes[0]["provenance"]["runtime"]["installed_distributions"]["torch"])
        self.assertEqual("FixtureWarning", result.outcomes[0]["private_warnings"][0]["category"])
        self.assertGreaterEqual(len(permissions), 2)
        await prediction.close()
        await prediction.close()
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_completed_head_prevents_whole_batch_retry(self):
        prediction, _ = self.prediction("later-head")
        await prediction.start()
        with self.assertRaises(RemoteScienceError):
            await prediction(scientific_input=self.batch())
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual(1, len(self.events("prepare")))
        self.assertEqual([1, 2], [item["head"] for item in self.events("head")])

    async def scientific_session(self, prediction, *, input_preparation=None):
        await prediction.start()
        raw = self.batch().requests[0]
        instructions = verify_job_input(response(raw), feed=facts(raw))
        acknowledged = acknowledge_start(replace(record(), input=instructions.identity), admission())
        if input_preparation is None:
            input_preparation = CoordinateJsonPreparation()
        session = NMRNetSession(
            prediction=prediction,
            execution_identity={"image_id": "fixture"},
            selected_artifacts=selected_artifacts(),
            new_input_preparation=lambda _job_ref: input_preparation,
        )
        self.addAsyncCleanup(session.retire)
        return session, acknowledged, instructions

    async def test_session_prepares_predicts_and_assembles_result_through_sdk_worker(self):
        prediction, runner = self.prediction("success")
        session, acknowledged, instructions = await self.scientific_session(prediction)
        prepared = await session.prepare(acknowledged, instructions, report_condition=unexpected_condition)
        result = await session.execute(prepared, report_condition=unexpected_condition)
        self.assertIn(b"11", result.result.content)
        self.assertNotIn(b"private fixture observation", result.result.content)
        self.assertIn(b"private fixture observation", result.evidence.content)
        self.assertEqual([[instructions.specification_bytes.hex()]], [event["requests"] for event in self.events("prepare")])
        await session.retire()
        self.assertFalse(prediction.closed)
        self.assertFalse(prediction.host.retired)
        await prediction.close()
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_stop_during_provider_startup_keeps_sdk_custody_and_blocks_model_entry(self):
        prediction, runner = self.prediction("hold-startup")
        task = asyncio.create_task(prediction.start())
        try:
            await self.wait_for(self.root / "starting")
            task.cancel()
        finally:
            (self.root / "release").touch()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await prediction.close()
        await prediction.close()
        self.assertEqual([], self.events("prepare"))
        self.assertEqual([], self.events("head"))
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_invocation_budget_expiry_during_backoff_prevents_replacement_and_settles_cleanup(self):
        prediction, runner = self.prediction("expired-backoff")
        await prediction.start()
        with self.assertRaises(TimeoutError):
            await prediction(scientific_input=self.batch())
        await prediction.close()
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual([1], [item["head"] for item in self.events("head")])
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_earlier_completed_geometry_prevents_whole_batch_retry(self):
        prediction, _ = self.prediction("later-geometry")
        await prediction.start()
        with self.assertRaises(RemoteScienceError):
            await prediction(scientific_input=self.batch())
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual(1, len(self.events("prepare")))
        self.assertEqual([1, 2, 3], [item["head"] for item in self.events("head")])

    async def test_session_revoked_during_backoff_never_starts_replacement(self):
        prediction, runner = self.prediction("permission-backoff")
        session, acknowledged, instructions = await self.scientific_session(prediction)
        prepared = await session.prepare(acknowledged, instructions, report_condition=unexpected_condition)
        stopped = ExecutionStopped(SimpleNamespace(state="expired", job_state="closed"))
        revoked = False

        def require_execution():
            if revoked:
                raise stopped

        execution = asyncio.create_task(
            session.execute(prepared, report_condition=SimpleNamespace(require_execution=require_execution))
        )
        try:
            async with asyncio.timeout(5):
                while not prediction.host.retired:
                    await asyncio.sleep(0.01)
            revoked = True
            with self.assertRaises(ExecutionStopped) as caught:
                await execution
            self.assertIs(stopped, caught.exception)
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
        await session.retire()
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual(1, len(self.events("prepare")))
        self.assertEqual([1], [item["head"] for item in self.events("head")])
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_partial_work_evidence_reaches_protected_report_without_replay(self):
        prediction, _ = self.prediction("later-geometry")
        await prediction.start()
        batch = self.batch()
        with self.assertRaises(RemoteScienceError) as caught:
            await prediction(scientific_input=batch)
        remote = decoded_error_evidence(caught.exception)
        self.assertFalse(remote.notes_omitted)
        evidence = json.loads(remote.notes[0])
        self.assertEqual(2, evidence["failed_geometry"])
        self.assertEqual(1, evidence["completed_geometries"])
        self.assertEqual([hashlib.sha256(batch.requests[0]).hexdigest()], json.loads(remote.notes[1])["completed_request_sha256"])
        self.assertEqual(selected_artifacts(), evidence["artifacts"])
        report = json.dumps(failure_evidence(caught.exception, secrets=(), reporting=self.operator_reporting))
        self.assertIn(remote.notes[0], json.loads(report)["notes"])
        self.assertIn("ModelCallFailedAfterPartialWork", report)
        self.assertIn("Fixture later head failed", report)
        self.assertNotIn("coordinates", report)
        excluded = failure_evidence(caught.exception, secrets=(), reporting=ReportingSettings())

        self.assertNotIn('"notes":', json.dumps(excluded))
        self.assertNotIn("Fixture later head failed", json.dumps(excluded))
        self.assertEqual("nmrnet_inference.model.ModelCallFailedAfterPartialWork", excluded["remote_type"])
        self.assertTrue(excluded["remote_frames"])
        self.assertTrue(excluded["relationships"])
        self.assertEqual(1, len(self.events("start")))

    async def test_exhausted_first_head_retry_retains_failure_classification_and_evidence(self):
        prediction, _ = self.prediction("always-first-head")
        await prediction.start()
        with self.assertRaises(RemoteScienceError) as caught:
            await prediction(scientific_input=self.batch())
        remote = decoded_error_evidence(caught.exception)
        self.assertEqual("nmrnet_inference.model.ModelCallFailed", remote.original_type)
        self.assertEqual(0, json.loads(remote.notes[0])["completed_geometries"])
        report = json.dumps(failure_evidence(caught.exception, secrets=("PRIVATE_FAILURE_NOTE_KEY",), reporting=self.operator_reporting))
        self.assertIn("Fixture first head failed", report)
        self.assertNotIn("PRIVATE_FAILURE_NOTE_KEY", report)
        self.assertIn("[redacted]", report)
        self.assertEqual(2, len(self.events("start")))
        self.assertTrue(self.events("start")[1]["previous_retired"])

    async def test_maximum_batch_preserves_all_scientific_evidence_and_marks_excess_diagnostics(self):
        for scenario, expected_failure in (("late-batch", RemoteScienceError), ("late-batch-extra-notes", RuntimeError)):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory)
                (self.root / "events.jsonl").touch()
                prediction, _ = self.prediction(scenario)
                await prediction.start()
                batch = PredictionBatch(
                    # repo-check: allow-tuple-generator -- The scientific boundary admits a tuple of 16 distinct byte requests; their order is the omission/replay witness.
                    requests=tuple(
                        json.dumps(
                            {"coordinate_unit": "angstrom", "atoms": ["H", "C"], "coordinates": [[i, 0, 0], [i, 1, 0]]}
                        ).encode()
                        for i in range(16)
                    )
                )
                with self.assertRaises(expected_failure) as caught:
                    await prediction(scientific_input=batch)
                self.assertIs(type(caught.exception), expected_failure)
                remote = decoded_error_evidence(caught.exception)
                self.assertEqual(scenario == "late-batch-extra-notes", remote.notes_omitted)
                self.assertEqual(8 if remote.notes_omitted else 2, len(remote.notes))
                self.assertTrue(all(len(note) <= 2048 for note in remote.notes))
                summary = json.loads(remote.notes[0])
                self.assertEqual(16, summary["failed_geometry"])
                self.assertEqual(15, summary["completed_geometries"])
                self.assertEqual(selected_artifacts(), summary["artifacts"])
                retained = [digest for note in remote.notes[1:2] for digest in json.loads(note)["completed_request_sha256"]]
                self.assertEqual([hashlib.sha256(raw).hexdigest() for raw in batch.requests[:15]], retained)
                report = failure_evidence(caught.exception, secrets=(), reporting=self.operator_reporting)
                self.assertEqual(list(remote.notes), report["notes"])
                rendered = json.dumps(report)
                self.assertEqual(scenario == "late-batch-extra-notes", '"notes_omitted": true' in rendered)
                self.assertIn("Fixture final geometry failed", rendered)
                if scenario == "late-batch-extra-notes":
                    self.assertIn("Fixture original nested cause", rendered)
                self.assertNotIn("coordinates", rendered)
                self.assertEqual(1, len(self.events("start")))
                self.assertEqual(32, len(self.events("head")))
                await prediction.close()

    async def test_later_geometry_failure_and_independent_retirement_reach_one_protected_report(self):
        prediction, runner = self.prediction("later-geometry-cleanup")
        await prediction.start()
        batch = self.batch()
        with self.assertRaises(RemoteScienceError) as science:
            await prediction(scientific_input=batch)
        with self.assertRaises(ExceptionGroup) as cleanup:
            await prediction.close()
        report = failure_evidence(
            ExceptionGroup("Prediction and independent retirement failed", [science.exception, cleanup.exception]),
            secrets=(),
            reporting=self.operator_reporting,
        )
        rendered = json.dumps(report)
        self.assertIn("Fixture later head failed", rendered)
        self.assertIn("Fixture independent cleanup failed", rendered)
        self.assertEqual("ExceptionGroup", report["exception_type"])
        self.assertEqual([edge["relationship"] for edge in report["relationships"]], ["group member", "group member"])
        self.assertIn(hashlib.sha256(batch.requests[0]).hexdigest(), rendered)
        summary = json.loads(decoded_error_evidence(science.exception).notes[0])
        self.assertEqual(2, summary["failed_geometry"])
        self.assertEqual(1, summary["completed_geometries"])
        self.assertEqual(selected_artifacts(), summary["artifacts"])
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual([1, 2, 3], [event["head"] for event in self.events("head")])
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_failed_cleanup_prevents_retry_and_preserves_independent_failures(self):
        prediction, _ = self.prediction("first-head-cleanup")
        await prediction.start()
        with self.assertRaises(Exception) as caught:
            await prediction(scientific_input=self.batch())
        report = json.dumps(failure_evidence(caught.exception, secrets=(), reporting=self.operator_reporting))
        self.assertIn("Fixture first head failed", report)
        self.assertIn("Fixture independent cleanup failed", report)
        self.assertEqual(1, len(self.events("start")))

    async def test_completed_empty_geometry_prevents_whole_batch_retry(self):
        prediction, _ = self.prediction("after-empty-geometry")
        await prediction.start()
        empty = b'{"coordinate_unit":"angstrom","atoms":["O"],"coordinates":[[0,0,0]]}'
        batch = PredictionBatch(requests=(empty, self.batch().requests[0]))
        with self.assertRaises(RemoteScienceError):
            await prediction(scientific_input=batch)
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual(1, len(self.events("prepare")))
        self.assertEqual([1], [item["head"] for item in self.events("head")])

    async def test_changed_replacement_dictionary_prevents_redispatch(self):
        prediction, _ = self.prediction("changed-runtime")
        await prediction.start()
        with self.assertRaises(ValueError):
            await prediction(scientific_input=self.batch())
        self.assertEqual(2, len(self.events("start")))
        self.assertEqual(1, len(self.events("prepare")))

    def admitted_files(self):
        for directory in ("input", "opt/inference"):
            target = self.root / directory
            target.mkdir(parents=True)
            for name in ("inference.wheelhouse.lock", "unicore-source.json"):
                (target / name).write_bytes(b"admitted " + name.encode())
        weight = self.root / "weight"
        weight.mkdir()
        content = b"H 1\nC 1\nO 1\n"
        (weight / "dict.txt").write_bytes(content)
        archive = {"archive": {"name": "weight.zip"}, "archive_sha256": "b" * 64}
        member = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        (weight / "provenance.json").write_text(json.dumps({**archive, "members": {"dict.txt": member}}))
        declaration = {"dictionary": {**archive, **member, "member": "dict.txt"}, "elements": {}}
        raw = json.dumps(declaration).encode()
        (self.root / "models.json").write_bytes(raw)
        return hashlib.sha256(raw).hexdigest(), member["sha256"]

    async def test_production_constructor_admits_exact_files_and_observes_verified_dictionary(self):
        declaration_sha256, dictionary_sha256 = self.admitted_files()
        prediction, runner = self.prediction(
            "production-constructor",
            constructor=construct_prediction_from_files_fixture,
            expected_declaration_sha256=declaration_sha256,
        )
        await prediction.start()
        runtime = prediction.runtime_identity
        self.assertEqual(declaration_sha256, runtime.prediction_declaration_sha256)
        self.assertEqual(dictionary_sha256, runtime.dictionary_sha256)
        self.assertEqual({"torch", "numpy", "scikit-learn", "joblib"}, set(runtime.installed_distributions))
        self.assertTrue(all(value == "fixture-version" for value in runtime.installed_distributions.values()))
        await prediction.close()
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_production_startup_refusal_keeps_cleanup_and_never_enters_models(self):
        for fault in ("inference.wheelhouse.lock", "unicore-source.json", "dictionary", "declaration"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory)
                (self.root / "events.jsonl").touch()
                declaration_sha256, _ = self.admitted_files()
                if fault in ("inference.wheelhouse.lock", "unicore-source.json"):
                    (self.root / "opt/inference" / fault).write_bytes(b"different embedded bytes")
                elif fault == "dictionary":
                    (self.root / "weight/dict.txt").write_bytes(b"C 1\nH 1\nO 1\n")
                else:
                    declaration_sha256 = "f" * 64
                prediction, runner = self.prediction(
                    "production-constructor",
                    constructor=construct_prediction_from_files_fixture,
                    expected_declaration_sha256=declaration_sha256,
                )
                # silent-defaults: allow-contract -- Each injected admission fault has a distinct scientific diagnostic; this chooses the assertion for that explicit case.
                expected = (
                    "embedded " + fault
                    if fault in ("inference.wheelhouse.lock", "unicore-source.json")
                    else ("sha256" if fault == "dictionary" else "admitted prediction declaration")
                )
                with self.assertRaisesRegex(ValueError, expected):
                    await prediction.start()
                self.assertEqual([], self.events("head"))
                await prediction.close()
                await prediction.close()
                self.assertTrue(prediction.host.retired)
                self.assertEqual([], list(runner.scratch.iterdir()))

    async def test_cancellation_during_scientific_preparation_prevents_model_entry_and_settles_cleanup(self):
        prediction, runner = self.prediction("hold-preparation")
        await prediction.start()
        task = asyncio.create_task(prediction(scientific_input=self.batch()))
        try:
            await self.wait_for(self.root / "prepared")
            analysis = prediction.host.active_analysis
            analysis.request_stop()
            # Observe the SDK's actual remote close before releasing preparation
            await analysis.close().observe(after=None, wait_seconds=0)
            task.cancel()
        finally:
            (self.root / "release").touch()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await prediction.close()
        self.assertEqual([], self.events("execute"))
        self.assertEqual([], self.events("head"))
        self.assertEqual(1, len(self.events("start")))
        self.assertTrue(prediction.host.retired)
        self.assertEqual([], list(runner.scratch.iterdir()))
