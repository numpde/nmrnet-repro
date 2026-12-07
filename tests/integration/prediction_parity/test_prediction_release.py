"""Qualify contained released-model predictions on retained fixtures."""

from provider_core.container_guard import require_container

require_container()

import hashlib
import io
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import lmdb
import numpy as np
import sklearn
import torch

from test_prediction_model import (
    EXPECTED_REFERENCE_PACKET_SHA256,
    PARITY_TEST_UNIT,
    load_reference_pickle,
    read_fixture_receipt,
    read_receipted_bytes,
)

from nmrnet_inference import model as prediction_model
from nmrnet_inference import predict
from nmrnet_inference.release import SelectedReleaseModels
from tools import artifacts, baseline_model, baseline_prepare
from prepared_reference import reference_preparation


def reference_requests(test, reference):
    """Keep source labels in the oracle; production requests contain none."""
    receipt_bytes = read_fixture_receipt(Path("/prepared/provenance.json"))
    receipt = reference_preparation(receipt_bytes, reference)
    requests = []

    with tempfile.TemporaryDirectory(prefix="nmrnet-release-fixtures-") as temporary:
        for element in ("H", "C"):
            root = Path("/prepared") / element
            records = reference["elements"][element]["records"]
            retained_records = receipt["elements"][element]["records"]

            test.assertEqual(len(retained_records), len(records))

            for (actual, expected) in zip(retained_records, records, strict=True):
                test.assertEqual({name: actual[name] for name in expected}, expected)

            files = receipt["elements"][element]["files"]
            keys = load_reference_pickle(read_receipted_bytes(root / "valid_dbid.pkl", files["valid_dbid.pkl"]))

            test.assertEqual([key.hex() for key in keys], [record["key_hex"] for record in records])
            database = Path(temporary) / (element + ".lmdb")

            database.write_bytes(read_receipted_bytes(root / "valid.lmdb", files["valid.lmdb"]))

            with (
                lmdb.open(str(database), subdir=False, readonly=True, lock=False) as environment,
                environment.begin() as transaction,
            ):
                test.assertEqual(transaction.stat()["entries"], len(records))

                for (key, expected) in zip(keys, records, strict=True):
                    content = transaction.get(key)

                    test.assertIsNotNone(content)
                    test.assertEqual(hashlib.sha256(content).hexdigest(), expected["raw_sha256"])
                    record = load_reference_pickle(content)

                    requests.append(
                        (
                            element,
                            key.hex(),
                            {
                                "coordinate_unit": "angstrom",
                                "atoms": list(record["atoms"]),
                                "coordinates": np.asarray(record["coordinates"]).tolist(),
                            },
                        )
                    )

    test.assertEqual(len(requests), 4)

    return requests


class ReleasedPredictionTests(unittest.TestCase):
    def setUp(self):
        content = read_fixture_receipt(Path("/input/reference-cpu-float32.json"))

        self.assertEqual(hashlib.sha256(content).hexdigest(), EXPECTED_REFERENCE_PACKET_SHA256)
        self.reference = json.loads(content)
        self.reference_identity = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        self.release = artifacts.load_declaration(Path("/input/release.json"))

    def selected_models(self):
        return SelectedReleaseModels(
            declaration_path=Path("/input/prediction-models.json"),
            weight_root=Path("/weight"),
            checkpoint_root=Path("/checkpoints"),
        )

    def assert_loaded_checkpoint_state(self, model, expected, element):
        """Compare actual parameters and persistent buffers, without a tolerance."""
        actual = model.state_dict()

        self.assertEqual(set(actual), set(expected), msg=element + ": state keys differ")

        for (name, tensor) in actual.items():
            label = element + " " + name

            self.assertIsInstance(tensor, torch.Tensor, msg=label)
            self.assertIsInstance(expected[name], torch.Tensor, msg=label)
            self.assertEqual("cpu", tensor.device.type, msg=label)
            self.assertEqual("cpu", expected[name].device.type, msg=label)
            self.assertEqual(tensor.dtype, expected[name].dtype, msg=label)
            self.assertEqual(tensor.shape, expected[name].shape, msg=label)

            self.assertTrue(
                torch.equal(tensor, expected[name]),
                msg=label + ": tensor values differ from verified checkpoint"
            )

    def test_loaded_state_matches_verified_checkpoint_bytes(self):
        """Prove state transfer independently of apparent loading success or predictions."""
        specification = json.loads(read_fixture_receipt(Path("/input/prediction-models.json")))

        self.assertEqual(specification["dictionary"], self.reference["source_artifacts"]["dictionary"])
        archive = self.reference["elements"]["H"]["checkpoint_archive"]

        self.assertEqual(
            specification["checkpoint_archive"],
            {
                "archive": {
                    name: value
                    for (name, value) in archive.items()
                    if name != "sha256"
                },
                "archive_sha256": archive["sha256"],
            },
        )

        loader = self.selected_models()
        dictionary = loader.load_dictionary()
        observed = {}

        for element in ("H", "C"):
            selected = self.reference["elements"][element]

            self.assertEqual(selected["checkpoint_archive"], archive)
            member = selected["artifacts"]["checkpoint"]

            self.assertEqual(specification["elements"][element]["checkpoint"], member)
            content = self.verified_bytes("/checkpoints", "checkpoints.zip", member)
            model = prediction_model.load_prediction_model_from_bytes(content, dictionary)

            # Both paths share the pinned Torch format decoder. The oracle is
            # independent of production's decoder wrapper and state-transfer call.
            expected = torch.load(io.BytesIO(content), map_location="cpu", weights_only=False)["model"]

            self.assert_loaded_checkpoint_state(model, expected, element)
            count = prediction_model.require_cpu_float32_model(model, torch.float32)

            self.assertEqual(count, selected["model"]["parameter_count"])
            self.assertFalse(model.training)
            observed[element] = {"checkpoint": member, "state_entries": len(expected), "parameter_count": count}
            model_type = type(model)

            if element == "H":
                with torch.no_grad():
                    scalar = next(model.parameters()).view(-1)[0]

                    # silent-defaults: allow-contract -- Deliberately change the selected checkpoint scalar to prove mismatched tensor detection.
                    scalar.fill_(1 if scalar.item() == 0 else 0)

                with self.assertRaisesRegex(AssertionError, "tensor values differ"):
                    self.assert_loaded_checkpoint_state(model, expected, element)

                del scalar

            del model

            if element == "H":
                # Apparent success without copying checkpoint weights must fail
                # the same gate on the actual constructed released-model class.
                with mock.patch.object(model_type, "load_state_dict", return_value=None) as transfer:
                    unloaded = prediction_model.load_prediction_model_from_bytes(content, dictionary)

                    transfer.assert_called_once()

                with self.assertRaisesRegex(AssertionError, "tensor values differ"):
                    self.assert_loaded_checkpoint_state(unloaded, expected, element)

                # Clear checkpoint arguments before C, independently of mock-cycle collection.
                transfer.reset_mock()

                del unloaded, transfer

            del expected, content

        sources = (
            "tools/artifacts.py",
            "tools/baseline_prepare.py",
            "tools/baseline_model.py",
            "nmrnet_inference/model.py",
            "nmrnet_inference/predict.py",
            "nmrnet_inference/release.py",
            "tests/integration/prediction_parity/prepared_reference.py",
            "tests/integration/prediction_parity/test_prediction_model.py",
            "tests/integration/prediction_parity/test_prediction_release.py",
            "tools/baseline.sh",
            "hub/tools/inference_native.sh",
            "hub/tools/container_operation.sh",
            "hub/image_build.py",
        )

        execution = baseline_prepare.execution_identity(
            image_id=os.environ["NMRNET_QUALIFICATION_IMAGE_ID"],
            repository_revision=os.environ["NMRNET_QUALIFICATION_REPOSITORY_REVISION"],
            tool_sources=[
                *(
                    (name, Path("/workspace") / name)
                    for name in sources
                    if not name.startswith("hub/")
                ),
                ("hub/tools/inference_native.sh", Path("/bootstrap/tools/inference_native.sh")),
                ("hub/tools/container_operation.sh", Path("/bootstrap/tools/container_operation.sh")),
                ("hub/image_build.py", Path("/bootstrap/hub/image_build.py")),
            ],
        )

        upstream = os.environ["NMRNET_QUALIFICATION_UPSTREAM_REVISION"]

        self.assertEqual(upstream, self.reference["provenance"]["upstream_revision"])

        observation = {
            "scope": "exact released H/C checkpoint state transfer; no forward, capacity or connected-service claim",
            "execution": execution,
            "upstream_revision": upstream,
            "reference_packet": self.reference_identity,
            "dictionary": specification["dictionary"],
            "configuration_files_after_execution": {
                "prediction-models.json": baseline_prepare.file_identity(Path("/input/prediction-models.json")),
                "inference.wheelhouse.lock": baseline_prepare.file_identity(
                    Path("/workspace/requirements/inference.wheelhouse.lock")
                ),
                "unicore-source.json": baseline_prepare.file_identity(
                    Path("/workspace/requirements/unicore-source.json")
                ),
            },
            "runtime": {
                "python": platform.python_version(),
                "torch": torch.__version__,
                "numpy": np.__version__,
                "torch_threads": torch.get_num_threads(),
                "torch_interop_threads": torch.get_num_interop_threads(),
            },
            "heads": observed,
            "negative_controls": [
                "altered actual H parameter",
                "actual H class load_state_dict returns without copying",
            ],
            "resources": self.assert_observed_container_budget(),
        }

        sys.stdout.write(
            "NMRNET_LOADED_STATE_OBSERVATION " + json.dumps(observation, sort_keys=True, allow_nan=False) + "\n"
        )

        sys.stdout.flush()

    def test_declared_production_members_are_the_qualified_reference_bytes(self):
        specification = json.loads(read_fixture_receipt(Path("/input/prediction-models.json")))

        self.assertEqual(specification["dictionary"], self.reference["source_artifacts"]["dictionary"])
        archive = dict(self.reference["elements"]["H"]["checkpoint_archive"])
        digest = archive.pop("sha256")

        self.assertEqual(specification["checkpoint_archive"], {"archive": archive, "archive_sha256": digest})

        for element in ("H", "C"):
            expected = self.reference["elements"][element]

            self.assertEqual(expected["checkpoint_archive"], self.reference["elements"]["H"]["checkpoint_archive"])

            self.assertEqual(
                specification["elements"][element],
                {
                    role: expected["artifacts"][role]
                    for role in ("checkpoint", "scaler")
                },
            )

        for (archive_name, members) in (
            ("weight.zip", [specification["dictionary"]]),
            ("checkpoints.zip", [
                member
                for head in specification["elements"].values()
                for member in head.values()
            ]),
        ):
            selection_name = {"weight.zip": "weight.selection.json", "checkpoints.zip": "checkpoints.selection.json"}[
                archive_name
            ]

            selection = json.loads(read_fixture_receipt(Path("/input") / selection_name))

            self.assertTrue(all((member["member"] in selection["members"]) for member in members))
            self.assertLessEqual(sum(member["size"] for member in members), selection["max_bytes"])

    def test_composed_requests_match_reference_and_cover_all_atoms_on_reuse(self):
        requests = reference_requests(self, self.reference)
        loader = self.selected_models()
        outputs = {}
        observations = []
        observed = set()

        for (fixture_element, key, request) in [*requests, *reversed(requests)]:
            raw = json.dumps(request, allow_nan=False).encode()
            result = predict.predict_request(raw, loader.load_dictionary, loader.load_selected_element)

            self.assertEqual("ppm", result["unit"])
            predictions = result["predictions"]

            self.assertEqual(
                [
                    item["atom_index"]
                    for item in predictions
                ],
                [
                    index
                    for (index, atom) in enumerate(request["atoms"])
                    if atom in ("H", "C")
                ],
            )

            self.assertTrue(all((item["element"] == request["atoms"][item["atom_index"]]) for item in predictions))
            values = {item["atom_index"]: item["shift_ppm"] for item in predictions}
            fixture_id = (fixture_element, key)

            if fixture_id in outputs:
                self.assertEqual(result, outputs[fixture_id])
            else:
                source_record = next(
                    record
                    for record in self.reference["elements"][fixture_element]["records"]
                    if record["key_hex"] == key
                )

                observations.append(
                    {
                        "source_element": fixture_element,
                        "source_key_hex": key,
                        "source_record_sha256": source_record["raw_sha256"],
                        "request": {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()},
                        "atom_count": len(request["atoms"]),
                        "eligible_atom_indices_by_element": {
                            element: [
                                index
                                for (index, atom) in enumerate(request["atoms"])
                                if atom == element
                            ]
                            for element in ("H", "C")
                        },
                        "result": result,
                    }
                )

            outputs[fixture_id] = result

            for expected in self.reference["elements"][fixture_element]["predictions"]:
                if expected["key_hex"] == key:
                    self.assertEqual(values[expected["atom_index"]], expected["prediction_ppm"])
                    observed.add((fixture_element, key, expected["atom_index"]))

        population = {
            (element, item["key_hex"], item["atom_index"])
            for element in ("H", "C")
            for item in self.reference["elements"][element]["predictions"]
        }

        self.assertEqual(64, len(population))
        self.assertEqual(observed, population)
        self.assertEqual({"H": "angstrom", "C": "angstrom"}, predict.QUALIFIED_MODEL_COORDINATE_UNITS)
        self.print_fixture_observation(observations, self.assert_observed_container_budget(), loader._selection())

    def print_fixture_observation(self, observations, resources, effective_selection):
        """Emit evidence only; retain it publicly only after the whole lane passes."""

        sources = (
            "tools/artifacts.py",
            "tools/baseline_prepare.py",
            "tools/baseline_model.py",
            "nmrnet_inference/model.py",
            "nmrnet_inference/predict.py",
            "nmrnet_inference/release.py",
            "tests/integration/prediction_parity/prepared_reference.py",
            "tests/integration/prediction_parity/test_prediction_model.py",
            "tests/integration/prediction_parity/test_prediction_release.py",
            "tools/baseline.sh",
            "hub/tools/inference_native.sh",
            "hub/tools/container_operation.sh",
            "hub/image_build.py",
        )

        execution = baseline_prepare.execution_identity(
            image_id=os.environ["NMRNET_QUALIFICATION_IMAGE_ID"],
            repository_revision=os.environ["NMRNET_QUALIFICATION_REPOSITORY_REVISION"],
            tool_sources=[
                *(
                    (name, Path("/workspace") / name)
                    for name in sources
                    if not name.startswith("hub/")
                ),
                ("hub/tools/inference_native.sh", Path("/bootstrap/tools/inference_native.sh")),
                ("hub/tools/container_operation.sh", Path("/bootstrap/tools/container_operation.sh")),
                ("hub/image_build.py", Path("/bootstrap/hub/image_build.py")),
            ],
        )

        self.assertEqual(
            os.environ["NMRNET_QUALIFICATION_UPSTREAM_REVISION"],
            self.reference["provenance"]["upstream_revision"]
        )

        observation = {
            "scope": "Contained real-model predictions on retained validation fixtures under the adopted angstrom input contract.",
            "fixture_payload_included": False,
            "fixture_payload_limitation": "Source-artifact licence is NOASSERTION; coordinates are omitted. Reproduction requires the authenticated public release archive and matching prepared receipt recorded in the reference packet.",
            "whole_lane_success_required": True,
            "coordinate_unit": "angstrom",
            "production_coordinate_units": dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS),
            "execution": execution,
            "source_identity_scope": "Mounted files hashed after composed execution; repository_revision is caller-reported parent HEAD.",
            "upstream_revision": os.environ["NMRNET_QUALIFICATION_UPSTREAM_REVISION"],
            "runtime": {
                "python": platform.python_version(),
                "torch": torch.__version__,
                "numpy": np.__version__,
                "sklearn": sklearn.__version__,
                "torch_threads": torch.get_num_threads(),
                "torch_interop_threads": torch.get_num_interop_threads(),
            },
            "resources": resources,
            "resource_observation_scope": "Cumulative cgroup peak immediately after the composed fixture/reuse test; later tests may increase it.",
            "reference_packet": self.reference_identity,
            "effective_model_selection": effective_selection,
            "prepared_receipt": baseline_prepare.file_identity(Path("/prepared/provenance.json")),
            "configuration_files_after_execution": {
                "prediction-models.json": baseline_prepare.file_identity(Path("/input/prediction-models.json")),
                "inference.wheelhouse.lock": baseline_prepare.file_identity(
                    Path("/workspace/requirements/inference.wheelhouse.lock")
                ),
                "unicore-source.json": baseline_prepare.file_identity(
                    Path("/workspace/requirements/unicore-source.json")
                ),
            },
            "numerical_policy": {"atol": 0, "rtol": 0, "historical_overlap_positions": 64},
            "repeat_order": "four source fixtures followed by their reverse order; each repeated result is equal",
            "fixtures": observations,
        }

        # Finish this stdout record before unittest can write its status to
        # stderr; Docker multiplexes both streams into the retained lane log.
        sys.stdout.write(
            "NMRNET_FIXTURE_OBSERVATION " + json.dumps(observation, sort_keys=True, allow_nan=False) + "\n"
        )

        sys.stdout.flush()

    def test_real_h_success_followed_by_c_loader_failure_returns_no_result(self):
        request = reference_requests(self, self.reference)[0][2]
        sentinel = "private-molecular-request-sentinel-002"
        request["coordinate_unit"] = sentinel

        self.assertIn("H", request["atoms"])
        self.assertIn("C", request["atoms"])
        loader = self.selected_models()
        load_element = loader.load_selected_element
        events = []
        failure = RuntimeError("Cannot load selected C model: restore the verified release files.")
        cause = ValueError("injected private request detail: " + sentinel)

        def fail_c_after_h(element, dictionary):
            events.append(element)

            if element == "C":
                raise failure from cause

            return load_element(element, dictionary)

        run_element = prediction_model.predict_element

        def observe_prediction(*args):
            result = run_element(*args)

            events.append("H predicted")

            return result

        (stdout, stderr) = (io.StringIO(), io.StringIO())
        raw = json.dumps(request).encode()

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": sentinel, "C": sentinel}),
            mock.patch.object(prediction_model, "predict_element", side_effect=observe_prediction),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            self.assertRaises(RuntimeError) as raised,
        ):
            predict.predict_request(raw, loader.load_dictionary, fail_c_after_h)

        self.assertIs(raised.exception, failure)
        self.assertIs(raised.exception.__cause__, cause)
        self.assertIn(sentinel, str(cause))
        self.assertNotIn(sentinel, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn(raw.decode(), stdout.getvalue() + stderr.getvalue())
        self.assertEqual(events, ["H", "H predicted", "C"])

    def verified_bytes(self, root, archive_name, expected):
        archive = next(item for item in self.release["files"] if item["name"] == archive_name)

        selection_name = {"weight.zip": "weight.selection.json", "checkpoints.zip": "checkpoints.selection.json"}[
            archive_name
        ]

        selection = json.loads(read_fixture_receipt(Path("/input") / selection_name))

        self.assertIn(expected["member"], selection["members"])
        self.assertLessEqual(expected["size"], selection["max_bytes"])

        (content, identity) = baseline_prepare.verified_member_bytes(
            Path(root),
            archive,
            {"members": [expected["member"]], "max_bytes": expected["size"]}
        )

        self.assertEqual(
            {
                key: identity[key]
                for key in ("member", "size", "sha256")
            },
            {
                key: expected[key]
                for key in ("member", "size", "sha256")
            },
        )

        return content

    def assert_baseline_configuration(self, model, element):
        """Compare real model args with the independently parsed upstream invocation."""
        expected = self.reference["elements"][element]
        paths = {role: (Path("/checkpoints") / item["member"]) for (role, item) in expected["artifacts"].items()}

        argv = baseline_model.inference_argv(
            Path("/prepared"),
            element,
            paths,
            {"max_atoms": 128, "max_tokens": 130},
            Path("/tmp"),
            baseline_model.installed_user_directory(),
        )

        # Uni-Core rejects registering a user module already imported outside its
        # own importer. Resolve the independent upstream CLI in a fresh process,
        # just as the baseline script does; all execution stays in this container.
        program = """
import json
import sys
from pathlib import Path
from unicore import options
output = Path(sys.argv.pop(1))
parser = options.get_validation_parser()
parser.add_argument('--subset_name', type=str)
options.add_model_args(parser)
args = options.parse_args_and_arch(parser, input_args=sys.argv[1:])
output.write_text(json.dumps(vars(args), allow_nan=False))
"""

        with tempfile.TemporaryDirectory(prefix="nmrnet-model-config-") as temporary:
            output = Path(temporary) / "args.json"

            result = subprocess.run(
                [sys.executable, "-B", "-c", program, str(output), *argv],
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(0, result.returncode, msg=result.stdout + result.stderr)
            resolved_args = json.loads(read_fixture_receipt(output))

        for (name, value) in vars(model.args).items():
            self.assertEqual(value, resolved_args[name], msg=name)

        self.assertEqual(
            prediction_model.require_cpu_float32_model(model, torch.float32),
            expected["model"]["parameter_count"]
        )

        self.assertFalse(model.training)

    def assert_synthetic_capacity(self, model, dictionary, scaler, element):
        """Exercise tensor capacity only; these artificial coordinates prove no chemistry."""

        with mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {element: PARITY_TEST_UNIT}):
            for count in (1, predict.MAX_ATOMS):
                request = {
                    "coordinate_unit": PARITY_TEST_UNIT,
                    "atoms": [element] * count,
                    "coordinates": [
                        [index * 0.1, 0.0, 0.0]
                        for index in range(count)
                    ],
                }

                with self.subTest(element=element, synthetic_atom_count=count):
                    predictions = prediction_model.predict_element(request, element, model, dictionary, scaler)

                    self.assertEqual([index for (index, _value) in predictions], list(range(count)))

            absent = {"coordinate_unit": PARITY_TEST_UNIT, "atoms": ["O"], "coordinates": [[0.0, 0.0, 0.0]]}

            self.assertEqual((), prediction_model.predict_element(absent, element, model, dictionary, scaler))

    def assert_observed_container_budget(self):
        facts = {
            name: (Path("/sys/fs/cgroup") / name).read_text().strip()
            for name in ("cpu.max", "memory.max", "memory.peak", "memory.swap.max", "pids.max")
        }

        self.assertEqual("200000 100000", facts["cpu.max"])
        self.assertEqual(facts["memory.max"], str(4 * 1024**3))
        self.assertEqual("0", facts["memory.swap.max"])
        self.assertEqual("64", facts["pids.max"])
        self.assertGreater(int(facts["memory.peak"]), 0)
        self.assertLessEqual(int(facts["memory.peak"]), int(facts["memory.max"]))
        message = "Observed release-model qualification resources: " + json.dumps(facts, sort_keys=True)

        sys.stdout.write(message)
        sys.stdout.write("\n")

        return facts

    def test_real_models_match_all_64_reference_positions_without_task_setup(self):
        requests = reference_requests(self, self.reference)

        dictionary_bytes = self.verified_bytes(
            "/weight",
            "weight.zip",
            self.reference["source_artifacts"]["dictionary"]
        )

        dictionary = prediction_model.load_prediction_dictionary_from_bytes(dictionary_bytes)

        self.assertEqual(dictionary.symbols, self.reference["dictionary"]["symbols"])
        self.assertEqual(30, dictionary.indices["[MASK]"])
        observed = set()

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": "angstrom"}),
            mock.patch("unicore.tasks.setup_task", side_effect=AssertionError("prediction must not set up a task")),
            mock.patch(
                "uninmr.tasks.uninmr.UniNMRTask.__init__",
                side_effect=AssertionError("prediction must not construct a task"),
            ),
        ):
            for element in ("H", "C"):
                expected = self.reference["elements"][element]
                checkpoint = self.verified_bytes("/checkpoints", "checkpoints.zip", expected["artifacts"]["checkpoint"])
                model = prediction_model.load_prediction_model_from_bytes(checkpoint, dictionary)

                del checkpoint

                scaler = prediction_model.load_scaler_from_bytes(
                    self.verified_bytes("/checkpoints", "checkpoints.zip", expected["artifacts"]["scaler"])
                )

                self.assert_baseline_configuration(model, element)
                repeated_outputs = {}

                for (fixture_element, key, request) in [*requests, *reversed(requests)]:
                    with self.subTest(model=element, fixture=fixture_element, key=key):
                        predictions = dict(
                            prediction_model.predict_element(request, element, model, dictionary, scaler)
                        )

                        self.assertEqual(
                            list(predictions),
                            [
                                index
                                for (index, atom) in enumerate(request["atoms"])
                                if atom == element
                            ],
                        )

                        fixture_id = (fixture_element, key)

                        if fixture_id in repeated_outputs:
                            self.assertEqual(predictions, repeated_outputs[fixture_id])
                        else:
                            repeated_outputs[fixture_id] = predictions

                        if fixture_element == element:
                            for item in expected["predictions"]:
                                if item["key_hex"] == key:
                                    self.assertEqual(predictions[item["atom_index"]], item["prediction_ppm"])
                                    observed.add((element, key, item["atom_index"]))

                self.assert_synthetic_capacity(model, dictionary, scaler, element)
                del model, scaler

        population = {
            (element, item["key_hex"], item["atom_index"])
            for element in ("H", "C")
            for item in self.reference["elements"][element]["predictions"]
        }

        self.assertEqual(64, len(population))
        self.assertEqual(observed, population)
        self.assert_observed_container_budget()
