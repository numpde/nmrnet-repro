"""Qualify the NMRNet operation through actual SDK workers without model weights."""

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from tests.fakes.runner import RunningSupervisor
from tests.integration.nmrnet.prediction_process_worker import (
    construct_prediction_fixture,
    construct_prediction_from_files_fixture,
)

from nmrnet_inference.prediction_contribution import PredictionBatch, PredictionContribution
from provider_core.execution_setup import ExecutionSettings
from provider_core.process_wire import RemoteScienceError


class PredictionContributionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "events.jsonl").touch()

    def events(self, event):
        return [
            item
            for line in (self.root / "events.jsonl").read_text().splitlines()
            if (item := json.loads(line))["event"] == event
        ]

    async def wait_for(self, path):
        async with asyncio.timeout(5):
            while not path.exists():
                await asyncio.sleep(0.01)

    def prediction(self, scenario, *, constructor=construct_prediction_fixture, expected_declaration_sha256="a" * 64):
        worker = Path(__file__).resolve().parents[1] / "prediction_process_worker.py"
        runner = RunningSupervisor(
            operation_seconds=None, role="prediction", worker_argv=(sys.executable, "-I", "-B", str(worker))
        )
        self.addCleanup(runner.close)
        settings = ExecutionSettings(
            {
                "backend": "process",
                "host": {
                    "input_bytes": 2 * 1024 * 1024,
                    "result_bytes": 2 * 1024 * 1024,
                    "state_values": 1,
                    "progress_records": 1,
                    "initialization_seconds": 5,
                    "retirement_seconds": 5,
                },
                "operation_policy": {
                    "queue_stop_request_seconds": 5,
                    "execution_stop_request_seconds": 5,
                    "cleanup_overdue_flag_seconds": 5,
                    "reject_encoded_input_over_bytes": 2 * 1024 * 1024,
                    "reject_encoded_result_over_bytes": 2 * 1024 * 1024,
                },
                "resource_requirement": [],
                "error_policy": {
                    "max_attempts": 2,
                    "retry_scientific_failures": True,
                    "total_seconds": 10,
                    "backoff_initial_seconds": 0.01,
                    "backoff_max_seconds": 0.01,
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
        self.addAsyncCleanup(call.close)
        return call, runner

    def batch(self):
        first = b'{ "atoms": ["H", "C"], "coordinate_unit": "angstrom", "coordinates": [[1,0,0],[2,0,0]] }'
        second = b'{"coordinate_unit":"angstrom","atoms":["C"],"coordinates":[[3,0,0]]}\n'
        return PredictionBatch(requests=(first, second))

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

    async def test_earlier_completed_geometry_prevents_whole_batch_retry(self):
        prediction, _ = self.prediction("later-geometry")
        await prediction.start()
        with self.assertRaises(RemoteScienceError):
            await prediction(scientific_input=self.batch())
        self.assertEqual(1, len(self.events("start")))
        self.assertEqual(1, len(self.events("prepare")))
        self.assertEqual([1, 2, 3], [item["head"] for item in self.events("head")])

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
            for name in ("inference.lock", "unicore-source.json"):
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
            "production-constructor", constructor=construct_prediction_from_files_fixture,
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
        for fault in ("inference.lock", "unicore-source.json", "dictionary", "declaration"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory)
                (self.root / "events.jsonl").touch()
                declaration_sha256, _ = self.admitted_files()
                if fault in ("inference.lock", "unicore-source.json"):
                    (self.root / "opt/inference" / fault).write_bytes(b"different embedded bytes")
                elif fault == "dictionary":
                    (self.root / "weight/dict.txt").write_bytes(b"C 1\nH 1\nO 1\n")
                else:
                    declaration_sha256 = "f" * 64
                prediction, runner = self.prediction(
                    "production-constructor", constructor=construct_prediction_from_files_fixture,
                    expected_declaration_sha256=declaration_sha256,
                )
                expected = "embedded " + fault if fault in ("inference.lock", "unicore-source.json") else (
                    "sha256" if fault == "dictionary" else "admitted prediction declaration"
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
