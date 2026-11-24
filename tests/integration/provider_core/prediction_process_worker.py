"""Run the installed SDK worker with deterministic scientific dependencies.

Only dictionary, tensor composition, package metadata and neural calculation are
substituted. NMRNet admission, released-session iteration, contribution codecs
and the SDK's process, retry and retirement owners are real.
"""

import importlib.metadata
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from nmrnet_inference import model
from nmrnet_inference.prediction_contribution import PredictionContribution, construct_prediction
from nmrnet_inference.release import ReleasedPredictionSession
from provider_core.process_worker import main
from provider_core.scientific import Contribution


def record(root, event, **facts):
    with (root / "events.jsonl").open("a") as stream:
        stream.write(json.dumps({"event": event, **facts}) + "\n")


class Dictionary:
    symbols = ["<unk>", "H", "C", "O"]
    indices = {symbol: index for index, symbol in enumerate(symbols)}

    def unk(self):
        return 0


class Models:
    declaration_sha256 = "a" * 64

    def __init__(self, root, scenario, generation):
        self.root, self.scenario, self.generation = root, scenario, generation
        self.head = 0
        self.elements = {}

    def load_dictionary(self):
        return Dictionary()

    def load_selected_element(self, element, _dictionary):
        self.head += 1
        self.elements[element] = {"sha256": ("d" if element == "H" else "e") * 64}
        return self, None

    def begin_geometry(self):
        self.elements = {}

    def observed_artifacts(self):
        changed = self.scenario == "changed-runtime" and self.generation > 1
        return {"dictionary": {"sha256": ("c" if changed else "b") * 64}, "elements": self.elements.copy()}

    def observed_warnings(self):
        return [{"category": "FixtureWarning", "message": "private fixture observation"}]


class ObservedPrediction(ReleasedPredictionSession):
    def prepare(self, requests):
        record(self._models.root, "prepare", generation=self._models.generation, requests=[raw.hex() for raw in requests])
        handle = super().prepare(requests)
        if self._models.scenario == "hold-preparation":
            (self._models.root / "prepared").touch()
            deadline = time.monotonic() + 5
            while not (self._models.root / "release").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("Fixture preparation release was not observed")
                time.sleep(0.01)
        return handle

    def execute(self, handle):
        record(self._models.root, "execute", generation=self._models.generation)
        return super().execute(handle)


def construct_prediction_fixture(*, startup):
    root = Path(startup["root"])
    starts = [item for line in (root / "events.jsonl").read_text().splitlines() if (item := json.loads(line))["event"] == "start"]
    generation = len(starts) + 1
    previous_retired = not starts or not Path(f"/proc/{starts[-1]['pid']}").exists()
    record(root, "start", generation=generation, pid=os.getpid(), previous_retired=previous_retired)
    # The fixture grants deterministic loaders; production construction retains
    # its fixed filesystem admission, which this model-free lane cannot qualify
    prediction = PredictionContribution.__new__(PredictionContribution)
    Contribution.__init__(prediction)
    prediction.models = Models(root, startup["scenario"], generation)
    prediction.expected_declaration_sha256 = startup["expected_declaration_sha256"]
    prediction.prediction = ObservedPrediction(prediction.models)
    return prediction


def construct_prediction_from_files_fixture(*, startup):
    read_bytes = Path.read_bytes

    def read_mounted(path):
        if path.parent in (Path("/input"), Path("/opt/inference")):
            path = Path(startup["root"]) / path.relative_to("/")
        return read_bytes(path)

    with patch.object(Path, "read_bytes", read_mounted):
        return construct_prediction(startup=startup)


def compose(request, _dictionary, element):
    return tuple((index, request["coordinates"][index][0]) for index, atom in enumerate(request["atoms"]) if atom == element)


def calculate(composed, models, _scaler):
    record(models.root, "head", generation=models.generation, head=models.head)
    if models.scenario in ("first-head", "changed-runtime", "after-empty-geometry") and models.generation == 1:
        raise model.ModelCallFailed("Fixture first head failed")
    if (models.scenario == "later-head" and models.head == 2) or (models.scenario == "later-geometry" and models.head == 3):
        raise model.ModelCallFailed("Fixture later head failed")
    return tuple((index, 10.0 + coordinate) for index, coordinate in composed)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    with (
        patch.object(importlib.metadata, "version", return_value="fixture-version"),
        patch.object(model, "load_prediction_dictionary_from_bytes", return_value=Dictionary()),
        patch.object(model, "compose_net_input", side_effect=compose),
        patch.object(model, "predict_composed_element", side_effect=calculate),
    ):
        main()
