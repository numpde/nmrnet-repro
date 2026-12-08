"""Prove bounded, dependency-light admission of one coordinate request."""

from provider_core.container_guard import require_container

require_container()

import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
import warnings
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from nmrnet_inference import model as prediction_model
from nmrnet_inference import predict
from nmrnet_inference.release import ReleasedPredictionSession, SelectedReleaseModels


def encoded_request(**changes):
    request = {
        "coordinate_unit": "angstrom",
        "atoms": ["C", "H"],
        "coordinates": [[0.0, 0.0, 0.0], [1.09, 0.0, 0.0]],
    }

    request.update(changes)

    return json.dumps(request, separators=(",", ":")).encode()


class PredictionDictionary:
    def __init__(self):
        self.symbols = ["<s>", "<pad>", "</s>", "<unk>", "C", "H", "O", "N"]
        self.indices = {symbol: index for (index, symbol) in enumerate(self.symbols)} | {"Xe": 3}

    def unk(self):
        return 3


class PredictionInputTests(unittest.TestCase):
    def test_only_model_call_exception_is_marked_as_computation_failure(self):
        torch = mock.Mock()
        torch.no_grad.return_value = nullcontext()
        composed = prediction_model.ComposedNetInput({}, (0,))
        cause = RuntimeError("private model cause")
        model = mock.Mock(side_effect=cause)

        with mock.patch.dict(sys.modules, {"torch": torch, "numpy": mock.Mock()}):
            with self.assertRaises(prediction_model.ModelCallFailed) as caught:
                prediction_model.predict_composed_element(composed, model, mock.Mock())

            self.assertIs(caught.exception.__cause__, cause)
            model.eval.side_effect = ValueError("evaluation setup failed")

            with self.assertRaisesRegex(ValueError, "evaluation setup failed"):
                prediction_model.predict_composed_element(composed, model, mock.Mock())

            model.eval.side_effect = None
            malformed = prediction_model.ComposedNetInput({1: "invalid keyword"}, (0,))

            with self.assertRaises(TypeError):
                prediction_model.predict_composed_element(malformed, model, mock.Mock())

            model.side_effect = None
            model.return_value = None

            with self.assertRaisesRegex(ValueError, "non-empty tuple"):
                prediction_model.predict_composed_element(composed, model, mock.Mock())

    def parse(self, raw):
        return predict.parse_request(raw)

    def test_parser_preserves_caller_unit_for_model_admission(self):
        with mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "nm", "C": "nm"}):
            parsed = self.parse(encoded_request(coordinate_unit="nm"))

        # Parsing preserves the declared unit and does not rescale coordinates;
        # request admission checks it against both qualified model heads.
        self.assertEqual("nm", parsed["coordinate_unit"])

        self.assertEqual(1.090000033378601, parsed["coordinates"][1][0])

    def test_request_admission_requires_units_for_every_present_model_head(self):
        cases = (
            (["H"], {"H": None, "C": "angstrom"}, "H"),
            (["C"], {"H": "angstrom", "C": None}, "C"),
            (["C", "H"], {"H": "angstrom", "C": None}, "C"),
        )

        for (atoms, qualified_units, unqualified_element) in cases:
            raw = encoded_request(
                coordinate_unit="angstrom",
                atoms=atoms,
                coordinates=[[0.0, 0.0, 0.0]] * len(atoms),
            )

            with (
                mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, qualified_units),
                self.assertRaisesRegex(
                    RuntimeError,
                    f"{unqualified_element} prediction: model coordinate unit has not been qualified",
                ),
            ):
                self.parse(raw)

        raw = encoded_request(coordinate_unit="angstrom")

        with mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": "angstrom"}):
            self.assertEqual("angstrom", self.parse(raw)["coordinate_unit"])

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "nm", "C": "nm"}),
            self.assertRaisesRegex(ValueError, "coordinate_unit does not match the qualified model unit"),
        ):
            self.parse(raw)

    def test_context_atoms_do_not_select_heads_or_hide_a_present_head(self):
        context_only = encoded_request(atoms=["N"], coordinates=[[0.0, 0.0, 0.0]])

        self.assertEqual(["N"], self.parse(context_only)["atoms"])

        carbon_with_context = encoded_request(atoms=["C", "N"], coordinates=[[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]])

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": None}),
            self.assertRaisesRegex(RuntimeError, "C prediction: model coordinate unit has not been qualified"),
        ):
            self.parse(carbon_with_context)

    def test_different_head_units_only_admit_matching_single_head_requests(self):
        with mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": "nm"}):
            hydrogen = encoded_request(coordinate_unit="angstrom", atoms=["H"], coordinates=[[0.0, 0.0, 0.0]])
            carbon = encoded_request(coordinate_unit="nm", atoms=["C"], coordinates=[[0.0, 0.0, 0.0]])

            self.assertEqual("angstrom", self.parse(hydrogen)["coordinate_unit"])
            self.assertEqual("nm", self.parse(carbon)["coordinate_unit"])

            combined = encoded_request(coordinate_unit="angstrom")

            with self.assertRaisesRegex(
                ValueError,
                "C prediction: coordinate_unit does not match the qualified model unit"
            ):
                self.parse(combined)

    def test_non_angstrom_model_input_blocks_tensor_composition(self):
        request = {"coordinate_unit": "angstrom"}

        self.assertEqual({"H": "angstrom", "C": "angstrom"}, predict.QUALIFIED_MODEL_COORDINATE_UNITS)
        request["coordinate_unit"] = "nm"

        for element in ("H", "C"):
            with self.subTest(element=element), self.assertRaisesRegex(ValueError, "does not match"):
                prediction_model.compose_net_input(request, object(), element)

    def test_composition_requires_exact_qualified_unit_and_allows_any_unit_label(self):
        request = {"coordinate_unit": "nm", "atoms": [], "coordinates": []}

        with mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "nm", "C": None}):
            with self.assertRaisesRegex(ValueError, "1 through 128 symbols"):
                prediction_model.compose_net_input(request, object(), "H")

            with self.assertRaisesRegex(RuntimeError, "C prediction: model coordinate unit has not been qualified"):
                prediction_model.compose_net_input(request, object(), "C")

            request["coordinate_unit"] = "angstrom"

            with self.assertRaisesRegex(
                ValueError,
                "H prediction: coordinate_unit does not match the qualified model unit"
            ):
                prediction_model.compose_net_input(request, object(), "H")

    def test_valid_request_preserves_atom_order_and_float32_coordinates(self):
        raw = encoded_request()

        with mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": "angstrom"}):
            parsed = self.parse(raw)

        self.assertEqual(["C", "H"], parsed["atoms"])
        self.assertEqual(1.090000033378601, parsed["coordinates"][1][0])

    def test_parser_accepts_exact_byte_limit_and_refuses_one_more_byte(self):
        raw = encoded_request()
        at_limit = raw + b" " * (predict.MAX_INPUT_BYTES - len(raw))

        self.assertEqual(self.parse(raw), self.parse(at_limit))

        with self.assertRaisesRegex(ValueError, "1 MiB byte limit"):
            self.parse(at_limit + b" ")

    def test_bad_json_and_duplicate_keys_are_rejected_without_echoing_input(self):
        for raw in (b"not-json", b'{"coordinate_unit":"angstrom","atoms":["C"],"atoms":["H"],"coordinates":[[0,0,0]]}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError) as raised:
                self.parse(raw)

            self.assertNotIn(raw.decode(errors="replace"), str(raised.exception))

    def test_json_syntax_error_reports_location_without_echoing_request(self):
        private_value = b"PRIVATE_JSON_VALUE_87d1"
        raw = b'{"private":"' + private_value + b'", invalid}'

        with self.assertRaisesRegex(ValueError, "JSON syntax is invalid at line") as raised:
            self.parse(raw)

        error = raised.exception
        rendered = "".join(traceback.format_exception(error))
        expected_column = raw.index(b"invalid") + 1

        self.assertIn(f"line 1, column {expected_column}:", str(error))
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertNotIn(private_value.decode(), rendered)

    def test_invalid_utf8_reports_byte_position_without_echoing_request(self):
        private_value = b"PRIVATE_UTF8_VALUE_1c9f"
        raw = b'{"private":"' + private_value + b'","value":"\xff"}'

        with self.assertRaisesRegex(ValueError, "not UTF-8 encoded JSON") as raised:
            self.parse(raw)

        error = raised.exception
        rendered = "".join(traceback.format_exception(error))
        expected_position = raw.index(b"\xff")

        self.assertIn(f"invalid byte at position {expected_position}.", str(error))
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertNotIn(private_value.decode(), rendered)

    def test_deeply_nested_unit_is_rejected_before_coordinate_work(self):
        nested = b"[" * 10000 + b"0" + b"]" * 10000
        raw = b'{"coordinate_unit":' + nested + b',"atoms":["C"],"coordinates":[[0,0,0]]}'

        with self.assertRaisesRegex(ValueError, "coordinate_unit"):
            self.parse(raw)

    def test_integer_digit_limit_has_an_input_diagnostic(self):
        raw = b'{"coordinate_unit":"angstrom","atoms":["C"],"coordinates":[[' + b"9" * 5000 + b",0,0]]}"

        with self.assertRaisesRegex(ValueError, "integer literal exceeds the supported digit limit"):
            self.parse(raw)

    def test_request_requires_exact_fields_and_nonempty_unit_text(self):
        valid = json.loads(encoded_request())

        cases = (
            ({"atoms": valid["atoms"], "coordinates": valid["coordinates"]}, "coordinate_unit"),
            ({**valid, "labels": [1.0]}, "only coordinate_unit"),
            ({**valid, "coordinate_unit": ""}, "coordinate_unit"),
            ([valid], "top-level JSON value"),
        )

        for (value, message) in cases:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                self.parse(json.dumps(value).encode())

    def test_atom_count_and_coordinate_rows_are_bounded_before_conversion(self):
        for atoms in ([], ["C"] * (predict.MAX_ATOMS + 1)):
            with self.subTest(atom_count=len(atoms)), self.assertRaisesRegex(ValueError, "1 through 128"):
                self.parse(encoded_request(atoms=atoms, coordinates=[[0, 0, 0]] * len(atoms)))

        for (atoms, coordinates) in ((["C"], []), (["C"], [[0, 0]]), (["C"], [[0, 0, 0, 0]])):
            with self.subTest(coordinates=coordinates), self.assertRaises(ValueError):
                self.parse(encoded_request(atoms=atoms, coordinates=coordinates))

    def test_special_token_spellings_booleans_nonfinite_and_float32_overflow_reject(self):
        for atom in ("[MASK]", "<s>"):
            with self.subTest(atom=atom), self.assertRaisesRegex(ValueError, "element-symbol"):
                self.parse(encoded_request(atoms=[atom], coordinates=[[0, 0, 0]]))

        for coordinate in (True, float("nan"), float("inf"), 3.5e38, 10**1000):
            with self.subTest(coordinate=type(coordinate).__name__), self.assertRaises(ValueError):
                self.parse(encoded_request(atoms=["C"], coordinates=[[coordinate, 0, 0]]))

        for raw in (b"NaN", b"Infinity", b"-Infinity", b"1e400"):
            invalid = encoded_request().replace(b"0.0", raw, 1)

            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "finite"):
                self.parse(invalid)

    def test_fresh_import_and_admission_need_no_torch_or_unicore(self):
        script = """
import sys
class BlockScientificImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'torch' or fullname.startswith('torch.') or fullname == 'unicore' or fullname.startswith('unicore.'):
            raise AssertionError('scientific dependency imported during request admission: ' + fullname)
sys.meta_path.insert(0, BlockScientificImports())
from nmrnet_inference.predict import parse_request
from nmrnet_inference.predict import QUALIFIED_MODEL_COORDINATE_UNITS
QUALIFIED_MODEL_COORDINATE_UNITS['C'] = 'angstrom'
parse_request(b'{"coordinate_unit":"angstrom","atoms":["C"],"coordinates":[[0,0,0]]}')
"""

        environment = os.environ.copy()

        # silent-defaults: allow-pop-default -- Remove an inherited container marker so the child import exercises rejection outside the maintained launcher.
        environment.pop("PROVIDER_CORE_IN_CONTAINER", None)

        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path.cwd(),
            env=environment,
            text=True,
            capture_output=True,
            check=False
        )

        self.assertNotEqual(0, result.returncode)
        self.assertIn("contained launcher", result.stderr)

        environment["PROVIDER_CORE_IN_CONTAINER"] = "1"

        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path.cwd(),
            env=environment,
            text=True,
            capture_output=True,
            check=False
        )

        self.assertEqual(0, result.returncode, msg=result.stderr)

    def test_non_angstrom_request_rejects_before_any_model_artifact_load(self):
        load_dictionary = mock.Mock()
        load_element = mock.Mock()

        cases = (
            (["H"], "nm"),
            (["C"], "nm"),
            (["C", "H"], "nm"),
        )

        for (atoms, unit) in cases:
            with self.subTest(atoms=atoms, unit=unit):
                raw = encoded_request(
                    atoms=atoms,
                    coordinates=[[0.0, 0.0, 0.0]] * len(atoms),
                    coordinate_unit=unit,
                )

                with self.assertRaisesRegex(ValueError, "does not match the qualified model unit"):
                    predict.predict_request(raw, load_dictionary, load_element)

        with self.assertRaisesRegex(ValueError, "JSON syntax is invalid"):
            predict.predict_request(b"{", load_dictionary, load_element)

        load_dictionary.assert_not_called()
        load_element.assert_not_called()

    def test_context_only_request_does_not_load_an_absent_prediction_head(self):
        load_dictionary = mock.Mock(return_value=PredictionDictionary())
        load_element = mock.Mock()
        raw = encoded_request(atoms=["O"], coordinates=[[0.0, 0.0, 0.0]])

        result = predict.predict_request(raw, load_dictionary, load_element)

        self.assertEqual({"unit": "ppm", "predictions": []}, result)
        load_dictionary.assert_called_once_with()
        load_element.assert_not_called()

    def test_unknown_dictionary_atom_rejects_before_any_model_artifact_load(self):
        load_dictionary = mock.Mock(return_value=PredictionDictionary())
        load_element = mock.Mock()
        raw = encoded_request(atoms=["C", "Xe"], coordinates=[[0, 0, 0], [1, 0, 0]])

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"C": "angstrom"}),
            self.assertRaisesRegex(ValueError, "no dedicated token.*input index 1"),
        ):
            predict.predict_request(raw, load_dictionary, load_element)

        load_dictionary.assert_called_once_with()
        load_element.assert_not_called()

    def test_present_heads_load_sequentially_and_merge_by_original_atom_index(self):
        raw = encoded_request(
            atoms=["H", "C", "O", "H"],
            coordinates=[[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]],
        )

        events = []
        dictionary = PredictionDictionary()

        def load_dictionary():
            events.append(("dictionary",))

            return dictionary

        def load_element(element, loaded_dictionary):
            events.append(("load", element))
            self.assertIs(dictionary, loaded_dictionary)

            return (element, f"{element}-scaler")

        def run_element(request, element, model, dictionary, scaler):
            events.append(("predict", element))
            self.assertEqual((element, dictionary, f"{element}-scaler"), (model, dictionary, scaler))
            indices = [index for (index, atom) in enumerate(request["atoms"]) if atom == element]

            # repo-check: allow-tuple-generator -- This prediction port preserves the real predictor's immutable atom-indexed row result; proof=nmrnet_inference/model.py::predict_composed_element.
            return tuple((index, float(index + 1)) for index in indices)

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": "angstrom"}),
            mock.patch.object(prediction_model, "predict_element", side_effect=run_element),
        ):
            result = predict.predict_request(raw, load_dictionary, load_element)

        self.assertEqual(
            [
                {"atom_index": 0, "element": "H", "shift_ppm": 1.0},
                {"atom_index": 1, "element": "C", "shift_ppm": 2.0},
                {"atom_index": 3, "element": "H", "shift_ppm": 4.0},
            ],
            result["predictions"],
        )

        self.assertEqual(
            [("dictionary",), ("load", "H"), ("predict", "H"), ("load", "C"), ("predict", "C")],
            events,
        )

    def test_later_head_failure_does_not_return_earlier_head_predictions(self):
        raw = encoded_request()
        calls = []
        dictionary = PredictionDictionary()

        def load_dictionary():
            calls.append(("dictionary",))

            return dictionary

        def load_element(element, loaded_dictionary):
            self.assertIs(dictionary, loaded_dictionary)
            calls.append(("load", element))

            return (element, object())

        def run_element(_request, element, _model, _dictionary, _scaler):
            calls.append(("predict", element))

            if element == "C":
                raise RuntimeError("injected C model failure")

            return ((1, 2.0),)

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": "angstrom"}),
            mock.patch.object(prediction_model, "predict_element", side_effect=run_element),
            self.assertRaisesRegex(RuntimeError, "injected C model failure"),
        ):
            predict.predict_request(raw, load_dictionary, load_element)

        self.assertEqual(
            [("dictionary",), ("load", "H"), ("predict", "H"), ("load", "C"), ("predict", "C")],
            calls,
        )


class PredictionSessionTests(unittest.TestCase):
    def test_all_batch_requests_are_parsed_before_dictionary_or_model_loading(self):
        dictionary = mock.Mock(return_value=PredictionDictionary())
        loader = mock.Mock()
        session = predict.PredictionSession(dictionary, loader)

        with self.assertRaisesRegex(ValueError, "JSON") as failure:
            session.prepare((encoded_request(), b"{"))

        self.assertIn("geometry-2", failure.exception.__notes__[-1])
        dictionary.assert_not_called()
        loader.assert_not_called()

    def test_later_batch_dictionary_rejection_prevents_every_model_load(self):
        dictionary = mock.Mock(return_value=PredictionDictionary())
        loader = mock.Mock()
        session = predict.PredictionSession(dictionary, loader)

        with mock.patch.object(prediction_model, "compose_net_input", return_value=object()):
            old = session.prepare((encoded_request(),))

            with self.assertRaisesRegex(ValueError, "no dedicated token") as failure:
                session.prepare((encoded_request(), encoded_request(atoms=["Xe"], coordinates=[[0, 0, 0]])))

        self.assertIn("geometry-2", failure.exception.__notes__[-1])

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(old)

        loader.assert_not_called()
        self.assertEqual(2, dictionary.call_count)

    def test_batch_handle_is_consumed_before_advancing_ordered_private_predictions(self):
        dictionary = mock.Mock(return_value=PredictionDictionary())
        loader = mock.Mock(return_value=(object(), object()))
        session = predict.PredictionSession(dictionary, loader)
        raw = (encoded_request(), encoded_request(atoms=["C"], coordinates=[[0, 0, 0]]))

        with mock.patch.object(prediction_model, "compose_net_input", return_value=object()) as compose:
            handle = session.prepare(raw)

        self.assertEqual(1, dictionary.call_count)
        self.assertEqual(3, compose.call_count)
        iterator = session.execute(handle)

        loader.assert_not_called()

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(handle)

        with mock.patch.object(
            prediction_model,
            "predict_composed_element",
            side_effect=[((1, 1.2),), ((0, 42.5),), ((0, 43.5),)]
        ):
            results = tuple(iterator)

        self.assertEqual(["H", "C", "C"], [call.args[0] for call in loader.call_args_list])
        self.assertEqual([42.5, 1.2], [row["shift_ppm"] for row in results[0]["predictions"]])
        self.assertEqual([43.5], [row["shift_ppm"] for row in results[1]["predictions"]])

    def test_later_head_failure_consumes_handle_and_returns_no_partial_result(self):
        loader = mock.Mock(return_value=(object(), object()))
        session = predict.PredictionSession(PredictionDictionary, loader)

        with mock.patch.object(prediction_model, "compose_net_input", return_value=object()):
            handle = session.prepare((encoded_request(),))

        cause = prediction_model.ModelCallFailed("C head failed after H")

        with (
            mock.patch.object(prediction_model, "predict_composed_element", side_effect=[((1, 2.0),), cause]),
            self.assertRaises(prediction_model.ModelCallFailedAfterPartialWork) as caught,
        ):
            tuple(session.execute(handle))

        self.assertIs(caught.exception.__cause__, cause)
        self.assertEqual(1, caught.exception.completed_heads)
        self.assertEqual(0, caught.exception.completed_geometries)

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(handle)

        self.assertEqual(2, loader.call_count)

    def test_partial_work_failure_retains_accumulated_counts_and_original_cause(self):
        for (first_atoms, first_predictions, completed_heads) in ((["H"], ((0, 1.0),), 1), (["O"], None, 0)):
            with self.subTest(first_atoms=first_atoms):
                session = predict.PredictionSession(PredictionDictionary, lambda *_: (object(), object()))
                raw = (encoded_request(atoms=first_atoms, coordinates=[[0, 0, 0]]), encoded_request())

                with mock.patch.object(prediction_model, "compose_net_input", return_value=object()):
                    handle = session.prepare(raw)

                cause = prediction_model.ModelCallFailed("later geometry model failure")

                # silent-defaults: allow-contract -- A headless geometry has no model call; only a completed head consumes the first deterministic response.
                effects = [cause] if first_predictions is None else [first_predictions, cause]

                with mock.patch.object(prediction_model, "predict_composed_element", side_effect=effects):
                    results = session.execute(handle)

                    next(results)

                    with self.assertRaises(prediction_model.ModelCallFailedAfterPartialWork) as raised:
                        next(results)

                self.assertIs(raised.exception.__cause__, cause)
                self.assertEqual(completed_heads, raised.exception.completed_heads)
                self.assertEqual(1, raised.exception.completed_geometries)

    def test_prepared_handle_cannot_move_between_prediction_sessions(self):
        first = predict.PredictionSession(PredictionDictionary, mock.Mock(return_value=(object(), object())))
        second = predict.PredictionSession(PredictionDictionary, mock.Mock(return_value=(object(), object())))

        with mock.patch.object(prediction_model, "compose_net_input", return_value=object()):
            first_handle = first.prepare((encoded_request(),))
            second_handle = second.prepare((encoded_request(),))

        with self.assertRaisesRegex(ValueError, "current prepared"):
            second.execute(first_handle)

        with mock.patch.object(prediction_model, "predict_composed_element", return_value=((0, 42.5),)):
            first_result = tuple(first.execute(first_handle))
            second_result = tuple(second.execute(second_handle))

        self.assertEqual(1, len(first_result))
        self.assertEqual(1, len(second_result))

    def test_preparation_owns_current_handle_and_loads_no_model(self):
        dictionary = PredictionDictionary()
        loader = mock.Mock(return_value=(object(), object()))
        session = predict.PredictionSession(mock.Mock(return_value=dictionary), loader)

        with mock.patch.object(prediction_model, "compose_net_input", return_value=object()) as compose:
            first = session.prepare((encoded_request(),))
            second = session.prepare((encoded_request(),))

        loader.assert_not_called()
        self.assertEqual(4, compose.call_count)

        for invalid in (None, object(), first):
            with self.assertRaisesRegex(ValueError, "current prepared"):
                session.execute(invalid)

        with mock.patch.object(prediction_model, "predict_composed_element", return_value=()):
            self.assertEqual(({"unit": "ppm", "predictions": []},), tuple(session.execute(second)))

        self.assertEqual(2, loader.call_count)

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(second)

        with self.assertRaisesRegex(ValueError, "already entered execution"):
            session.prepare((encoded_request(),))

    def test_rejected_new_preparation_discards_old_handle_before_any_model_load(self):
        loader = mock.Mock()
        session = predict.PredictionSession(PredictionDictionary, loader)

        with mock.patch.object(prediction_model, "compose_net_input", return_value=object()):
            handle = session.prepare((encoded_request(),))

        with self.assertRaisesRegex(ValueError, "no dedicated token"):
            session.prepare((encoded_request(atoms=["Xe"], coordinates=[[0, 0, 0]]),))

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(handle)

        loader.assert_not_called()

    def test_tensor_admission_failure_occurs_before_handle_or_model_loading(self):
        loader = mock.Mock()
        session = predict.PredictionSession(PredictionDictionary, loader)
        cause = ValueError("centered coordinates overflow")

        with (
            mock.patch.object(prediction_model, "compose_net_input", side_effect=cause),
            self.assertRaises(ValueError) as caught,
        ):
            session.prepare((encoded_request(),))

        self.assertIs(caught.exception, cause)

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(None)

        loader.assert_not_called()

    def test_loader_failure_consumes_handle_without_replacing_original_cause(self):
        cause = RuntimeError("private-model-cause")
        loader = mock.Mock(side_effect=cause)
        session = predict.PredictionSession(PredictionDictionary, loader)

        with mock.patch.object(prediction_model, "compose_net_input", return_value=object()):
            handle = session.prepare((encoded_request(),))

        with self.assertRaises(RuntimeError) as caught:
            tuple(session.execute(handle))

        self.assertIs(caught.exception, cause)

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(handle)

        loader.assert_called_once()


class SelectedReleaseTests(unittest.TestCase):
    def test_released_batch_scopes_actual_loaded_heads_and_warning_emissions(self):
        raw = (
            encoded_request(),
            encoded_request(atoms=["C"], coordinates=[[0, 0, 0]]),
            encoded_request(atoms=["O"], coordinates=[[0, 0, 0]]),
        )

        session = ReleasedPredictionSession(self.loader)

        def decode(_content):
            warnings.warn("PRIVATE_SCALER_WARNING", UserWarning, stacklevel=1)

            return object()

        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("default")

            with (
                mock.patch.object(
                    prediction_model,
                    "load_prediction_dictionary_from_bytes",
                    return_value=PredictionDictionary()
                ) as dictionary,
                mock.patch.object(prediction_model, "compose_net_input", return_value=object()),
                mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
                mock.patch.object(prediction_model, "load_scaler_from_bytes", side_effect=decode),
                mock.patch.object(
                    prediction_model,
                    "predict_composed_element",
                    side_effect=[((1, 1.2),), ((0, 42.5),), ((0, 43.5),)]
                ),
                mock.patch("nmrnet_inference.release.importlib.metadata.version", return_value="fixture"),
            ):
                handle = session.prepare(raw)
                outcomes = session.execute(handle)

        self.assertIs(type(outcomes), tuple)
        self.assertEqual(1, dictionary.call_count)

        self.assertEqual(
            [
                hashlib.sha256(item).hexdigest()
                for item in raw
            ],
            [
                item["request_sha256"]
                for item in outcomes
            ]
        )

        self.assertEqual(
            [{"H", "C"}, {"C"}, set()],
            [
                set(item["provenance"]["artifacts"]["elements"])
                for item in outcomes
            ]
        )

        self.assertEqual(1, len(emitted))
        self.assertEqual([1, 0, 0], [len(item["private_warnings"]) for item in outcomes])
        self.assertEqual([], outcomes[2]["prediction"]["predictions"])

    def test_later_batch_failure_keeps_original_cause_and_completed_input_identity(self):
        session = ReleasedPredictionSession(self.loader)

        raw = (
            encoded_request(atoms=["H"], coordinates=[[0, 0, 0]]),
            encoded_request(atoms=["C"], coordinates=[[0, 0, 0]]),
        )

        cause = RuntimeError("PRIVATE_SECOND_GEOMETRY_FAILURE")

        with (
            mock.patch.object(
                prediction_model,
                "load_prediction_dictionary_from_bytes",
                return_value=PredictionDictionary()
            ),
            mock.patch.object(prediction_model, "compose_net_input", return_value=object()),
            mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
            mock.patch.object(prediction_model, "load_scaler_from_bytes", return_value=object()),
            mock.patch.object(prediction_model, "predict_composed_element", side_effect=[((0, 1.2),), cause]),
            mock.patch("nmrnet_inference.release.importlib.metadata.version", return_value="fixture"),
        ):
            handle = session.prepare(raw)

            with self.assertRaises(RuntimeError) as failure:
                session.execute(handle)

        self.assertIs(cause, failure.exception)
        evidence = json.loads(cause.__notes__[0])

        self.assertEqual(2, evidence["failed_geometry"])
        self.assertEqual(1, evidence["completed_geometries"])

        self.assertEqual(
            [hashlib.sha256(raw[0]).hexdigest()],
            json.loads(cause.__notes__[1])["completed_request_sha256"]
        )

        self.assertNotIn("shift_ppm", " ".join(cause.__notes__))

        with self.assertRaisesRegex(ValueError, "current prepared"):
            session.execute(handle)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.declaration = self.root / "models.json"

        self.specification = {
            "checkpoint_archive": {"archive": {"name": "checkpoints.zip"}, "archive_sha256": "a" * 64},
            "elements": {},
        }

        self.receipts = {}

        dictionary_source = {"archive": {"name": "weight.zip"}, "archive_sha256": "b" * 64}

        dictionary = self.add_member("weight",
            dictionary_source,
            "weight/dict.txt",
            b"C 1\n"
            b"H 1\n"
            b"O 1\n")

        self.specification["dictionary"] = {**dictionary_source, **dictionary}

        for element in ("H", "C"):
            self.specification["elements"][element] = {
                role: self.add_member(
                    "checkpoints",
                    self.specification["checkpoint_archive"],
                    f"{element}/{role}",
                    (element + role).encode(),
                )
                for role in ("checkpoint", "scaler")
            }

        self.declaration.write_text(json.dumps(self.specification))

        self.loader = SelectedReleaseModels(
            declaration_path=self.declaration,
            weight_root=self.root / "weight",
            checkpoint_root=self.root / "checkpoints",
        )

    def add_member(self, tree, source, name, content):
        root = self.root / tree
        path = root / name

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        identity = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}

        if tree not in self.receipts:
            self.receipts[tree] = {**source, "members": {}}

        self.receipts[tree]["members"][name] = identity

        (root / "provenance.json").write_text(json.dumps(self.receipts[tree]))

        return {"member": name, **identity}

    def test_declaration_digest_identifies_the_exact_cached_selection(self):
        original = self.declaration.read_bytes()
        selected = self.loader._selection()

        self.assertEqual(self.loader.declaration_sha256, hashlib.sha256(original).hexdigest())
        self.declaration.write_text("{}")
        self.assertIs(self.loader._selection(), selected)
        self.assertEqual(self.loader.declaration_sha256, hashlib.sha256(original).hexdigest())

        replacement = SelectedReleaseModels(
            declaration_path=self.declaration,
            weight_root=self.root / "weight",
            checkpoint_root=self.root / "checkpoints",
        )

        replacement._selection()
        self.assertNotEqual(replacement.declaration_sha256, self.loader.declaration_sha256)

    def test_bad_or_non_angstrom_request_never_reads_the_declaration(self):
        self.declaration.unlink()

        for (raw, error) in (
            (b"{", ValueError),
            (encoded_request(coordinate_unit="nm"), ValueError),
        ):
            with self.subTest(raw=raw), self.assertRaises(error):
                predict.predict_request(raw, self.loader.load_dictionary, self.loader.load_selected_element)

    def test_dictionary_admission_still_precedes_model_loading(self):
        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom", "C": "angstrom"}),
            mock.patch.object(
                prediction_model,
                "load_prediction_dictionary_from_bytes",
                return_value=PredictionDictionary()
            ),
            mock.patch.object(prediction_model, "load_prediction_model_from_bytes") as decoder,
            self.assertRaisesRegex(ValueError, "no dedicated token"),
        ):
            predict.predict_request(
                encoded_request(atoms=["H", "Xe"]),
                self.loader.load_dictionary,
                self.loader.load_selected_element
            )

        decoder.assert_not_called()

    def test_altered_member_and_matching_receipt_cannot_replace_declared_bytes(self):
        for (tree, role, name) in (
            ("weight", "dictionary", "weight/dict.txt"),
            ("checkpoints", "checkpoint", "H/checkpoint"),
            ("checkpoints", "scaler", "H/scaler"),
        ):
            with self.subTest(role=role):
                source = self.receipts[tree]
                original = (self.root / tree / name).read_bytes()

                self.add_member(tree, source, name, b"!" + original[1:])

                with (
                    mock.patch.object(prediction_model, "load_prediction_dictionary_from_bytes") as dictionary_decoder,
                    mock.patch.object(prediction_model, "load_prediction_model_from_bytes") as model_decoder,
                    mock.patch.object(prediction_model, "load_scaler_from_bytes") as scaler_decoder,
                    self.assertRaisesRegex(ValueError, "sha256 differs from the declared prediction model"),
                ):
                    if tree == "weight":
                        self.loader.load_dictionary()
                    else:
                        self.loader.load_selected_element("H", PredictionDictionary())

                dictionary_decoder.assert_not_called()
                model_decoder.assert_not_called()
                scaler_decoder.assert_not_called()
                self.add_member(tree, source, name, original)

    def test_archive_digest_mismatch_prevents_decoding(self):
        self.receipts["checkpoints"]["archive_sha256"] = "c" * 64

        (self.root / "checkpoints/provenance.json").write_text(json.dumps(self.receipts["checkpoints"]))

        with (
            mock.patch.object(prediction_model, "load_prediction_model_from_bytes") as decoder,
            self.assertRaisesRegex(ValueError, "archive SHA-256 differs"),
        ):
            self.loader.load_selected_element("C", PredictionDictionary())

        decoder.assert_not_called()

    def test_declaration_is_bounded_and_cannot_be_a_symlink(self):
        self.declaration.write_bytes(b" " * (64 * 1024 + 1))

        with self.assertRaisesRegex(ValueError, "64 KiB byte limit"):
            self.loader.load_dictionary()

        target = self.root / "other.json"

        self.declaration.rename(target)
        self.declaration.symlink_to(target)

        with self.assertRaises(OSError):
            self.loader.load_dictionary()

    def test_single_head_decodes_only_its_pair_and_preserves_decoder_failure(self):
        error = RuntimeError("injected H decoder failure")

        with (
            mock.patch.dict(predict.QUALIFIED_MODEL_COORDINATE_UNITS, {"H": "angstrom"}),
            mock.patch.object(
                prediction_model,
                "load_prediction_dictionary_from_bytes",
                return_value=PredictionDictionary()
            ),
            mock.patch.object(prediction_model, "load_prediction_model_from_bytes", side_effect=error) as decoder,
            mock.patch.object(prediction_model, "load_scaler_from_bytes") as scaler_decoder,
            self.assertRaises(RuntimeError) as raised,
        ):
            predict.predict_request(
                encoded_request(atoms=["H", "O"]),
                self.loader.load_dictionary,
                self.loader.load_selected_element
            )

        self.assertIs(raised.exception, error)
        self.assertEqual(b"Hcheckpoint", decoder.call_args.args[0])
        scaler_decoder.assert_not_called()

    def test_observed_artifacts_are_decoded_members_not_the_whole_selection(self):
        self.assertEqual({"dictionary": None, "elements": {}}, self.loader.observed_artifacts())

        with (
            mock.patch.object(
                prediction_model,
                "load_prediction_dictionary_from_bytes",
                return_value=PredictionDictionary()
            ),
            mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
            mock.patch.object(prediction_model, "load_scaler_from_bytes", return_value=object()),
        ):
            dictionary = self.loader.load_dictionary()

            self.loader.load_selected_element("H", dictionary)

        observed = self.loader.observed_artifacts()

        self.assertEqual(observed["dictionary"]["sha256"], self.specification["dictionary"]["sha256"])
        self.assertEqual({"H"}, set(observed["elements"]))
        self.assertEqual(observed["elements"]["H"]["checkpoint"]["archive_sha256"], "a" * 64)

        self.assertEqual(
            observed["elements"]["H"]["scaler"]["sha256"],
            self.specification["elements"]["H"]["scaler"]["sha256"]
        )

        observed["elements"]["H"]["scaler"]["sha256"] = "changed"

        self.assertNotEqual(self.loader.observed_artifacts()["elements"]["H"]["scaler"]["sha256"], "changed")

    def test_failed_scaler_decode_does_not_report_a_loaded_pair(self):
        failure = RuntimeError("scaler decode failed")

        with (
            mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
            mock.patch.object(prediction_model, "load_scaler_from_bytes", side_effect=failure),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.loader.load_selected_element("C", PredictionDictionary())

        self.assertIs(raised.exception, failure)
        self.assertEqual({}, self.loader.observed_artifacts()["elements"])

    def test_scaler_warning_is_retained_and_emitted_without_overriding_policy(self):
        def decode(_content):
            warnings.warn("scaler compatibility observation", UserWarning, stacklevel=2)

            return object()

        for (policy, expected_count) in (("always", 1), ("ignore", 0)):
            with self.subTest(policy=policy), warnings.catch_warnings(record=True) as emitted:
                warnings.simplefilter(policy)
                hook = warnings.showwarning
                before = len(self.loader.observed_warnings())

                with (
                    mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
                    mock.patch.object(prediction_model, "load_scaler_from_bytes", side_effect=decode),
                ):
                    self.loader.load_selected_element("H", PredictionDictionary())

                self.assertIs(warnings.showwarning, hook)
                self.assertEqual(len(emitted), expected_count)
                observed = self.loader.observed_warnings()

                self.assertEqual(len(observed) - before, expected_count)

                if expected_count:
                    self.assertEqual("scaler compatibility observation", observed[-1]["message"])
                    self.assertEqual("builtins.UserWarning", observed[-1]["category"])
                    self.assertEqual("H", observed[-1]["head"])
                    self.assertIsNone(observed[-1]["versions"])
                    observed[-1]["message"] = "changed"

                    self.assertNotEqual(self.loader.observed_warnings()[-1]["message"], "changed")

    def test_warning_as_error_restores_hook_and_does_not_report_loaded_pair(self):
        warning = UserWarning("decoder warning promoted to failure")

        def decode(_content):
            warnings.warn(warning, stacklevel=2)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            hook = warnings.showwarning

            with (
                mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
                mock.patch.object(prediction_model, "load_scaler_from_bytes", side_effect=decode),
                self.assertRaises(UserWarning) as raised,
            ):
                self.loader.load_selected_element("C", PredictionDictionary())

            self.assertIs(raised.exception, warning)
            self.assertIs(warnings.showwarning, hook)

        self.assertEqual({}, self.loader.observed_artifacts()["elements"])
        self.assertEqual([], self.loader.observed_warnings())

    def test_scaler_versions_are_captured_from_attributes_not_message_text(self):
        warning_type = type("InconsistentVersionWarning", (UserWarning,), {"__module__": "sklearn.exceptions"})
        warning = warning_type("private unstructured prose")
        warning.original_sklearn_version = "1.5.2"
        warning.current_sklearn_version = "1.8.0"

        def decode(_content):
            warnings.warn(warning, stacklevel=2)

            return object()

        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")

            with (
                mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
                mock.patch.object(prediction_model, "load_scaler_from_bytes", side_effect=decode),
            ):
                self.loader.load_selected_element("C", PredictionDictionary())

        observed = self.loader.observed_warnings()

        self.assertEqual("C", observed[0]["head"])
        self.assertEqual({"original": "1.5.2", "current": "1.8.0"}, observed[0]["versions"])
        self.assertEqual("private unstructured prose", observed[0]["message"])

    def test_default_warning_suppression_survives_repeated_loads(self):
        def decode(_content):
            warnings.warn("same scaler warning", UserWarning, stacklevel=1)

            return object()

        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("default")

            with (
                mock.patch.object(prediction_model, "load_prediction_model_from_bytes", return_value=object()),
                mock.patch.object(prediction_model, "load_scaler_from_bytes", side_effect=decode),
            ):
                for element in ("H", "C"):
                    self.loader.load_selected_element(element, PredictionDictionary())

        self.assertEqual(1, len(emitted))
        self.assertEqual(1, len(self.loader.observed_warnings()))

    def test_missing_runtime_metadata_cannot_enter_model_execution(self):
        session = ReleasedPredictionSession(self.loader)
        failure = importlib.metadata.PackageNotFoundError("fixture missing distribution")

        with (
            mock.patch.object(
                prediction_model,
                "load_prediction_dictionary_from_bytes",
                return_value=PredictionDictionary()
            ),
            mock.patch.object(prediction_model, "compose_net_input", return_value=object()),
            mock.patch.object(prediction_model, "load_prediction_model_from_bytes") as decoder,
            mock.patch("nmrnet_inference.release.importlib.metadata.version", side_effect=failure),
            self.assertRaises(importlib.metadata.PackageNotFoundError) as raised,
        ):
            session.prepare((encoded_request(),))

        self.assertIs(raised.exception, failure)
        decoder.assert_not_called()

        with self.assertRaisesRegex(ValueError, "current prepared input"):
            session.execute(object())


if __name__ == "__main__":
    unittest.main()
