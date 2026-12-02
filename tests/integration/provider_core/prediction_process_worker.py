"""Run the installed SDK worker with deterministic scientific dependencies.

Only dictionary, tensor composition, package metadata and neural calculation are
substituted. NMRNet admission, released-session iteration, contribution codecs
and the SDK's process, retry and retirement owners are real.
"""

import importlib.metadata
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

from nmrnet_inference import model, prediction_contribution
from nmrnet_inference.prediction_contribution import PredictionContribution, construct_prediction
from nmrnet_inference.release import ReleasedPredictionSession
from provider_core.process_worker import main
from provider_core.scientific import Contribution


def record(root, event, **facts):
    with (root / "events.jsonl").open("a") as stream:
        stream.write(json.dumps({"event": event, "pid": os.getpid(), **facts}) + "\n")


class Dictionary:
    def __init__(self):
        self.symbols = ["<unk>", "H", "C", "O"]
        self.indices = {symbol: index for index, symbol in enumerate(self.symbols)}

    def unk(self):
        return 0


class Models:
    declaration_sha256 = "a" * 64

    def __init__(self, root, scenario, generation):
        self.root, self.scenario, self.generation = root, scenario, generation
        self.head = 0
        self.elements = {}

    def load_dictionary(self):
        if self.scenario == "hold-startup":
            (self.root / "starting").touch()
            deadline = time.monotonic() + 5
            while not (self.root / "release").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("Fixture startup release was not observed")
                time.sleep(0.01)
        return Dictionary()

    def load_selected_element(self, element, _dictionary):
        self.head += 1
        self.elements[element] = selected_artifacts()["elements"][element]
        return self, None

    def begin_geometry(self):
        self.elements = {}

    def observed_artifacts(self):
        changed = self.scenario == "changed-runtime" and self.generation > 1
        dictionary = selected_artifacts()["dictionary"]
        if changed:
            dictionary["sha256"] = "c" * 64
        return {"dictionary": dictionary, "elements": self.elements.copy()}

    def observed_warnings(self):
        return [
            {
                "category": "FixtureWarning",
                "message": "private fixture observation",
                "filename": "fixture.py",
                "lineno": 1,
                "head": head,
                "versions": None,
            }
            for head in self.elements
        ]


def selected_artifacts():
    member = {"archive_sha256": "a" * 64, "member": "fixture", "size": 1, "sha256": "b" * 64}
    return {
        "dictionary": {**member, "member": "weight/dict.txt"},
        "elements": {
            head: {
                role: {**member, "member": f"checkpoints/{head}/" + "fixture_" * 22 + role} for role in ("checkpoint", "scaler")
            }
            for head in ("H", "C")
        },
    }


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
    return prediction


def construct_prediction_from_files_fixture(*, startup):
    read_bytes = Path.read_bytes

    def read_mounted(path):
        if path.parent in (Path("/input"), Path("/opt/inference")):
            path = Path(startup["root"]) / path.relative_to("/")
        return read_bytes(path)

    with patch.object(Path, "read_bytes", read_mounted):
        return construct_prediction(startup=startup)


def open_fixture_prediction(root):
    """Return an unstarted real SDK call and its fixture-owned runner."""
    from tests.fakes.runner import RunningSupervisor

    from nmrnet_provider.source_call import NativePolicy, execution_settings

    runner = RunningSupervisor(
        operation_seconds=None, role="prediction", worker_argv=(sys.executable, "-I", "-B", str(Path(__file__).resolve()))
    )
    settings = execution_settings(NativePolicy(5, 5, 5), 5)
    call = settings.open_process_call(
        runner={
            "socket": str(runner.socket_path),
            "lease_file": str(runner.endpoint / ".owner-session.lock"),
            "role": "prediction",
            "startup_seconds": 5,
            "retirement_seconds": 5,
        },
        contribution_type=PredictionContribution,
        constructor=construct_prediction_fixture,
        startup={"root": str(root), "scenario": "success", "expected_declaration_sha256": "a" * 64},
        method=PredictionContribution.predict,
        identity_method=PredictionContribution.runtime_identity,
    )
    return call, runner


def compose(request, _dictionary, element):
    return [(index, request["coordinates"][index][0]) for index, atom in enumerate(request["atoms"]) if atom == element]


def calculate(composed, models, _scaler):
    record(models.root, "head", generation=models.generation, head=models.head)
    if models.scenario.startswith("uncooperative"):
        (models.root / "model-entered").touch()
        while True:
            time.sleep(0.01)
    if (
        models.scenario in ("first-head", "changed-runtime", "after-empty-geometry", "expired-backoff", "permission-backoff")
        and models.generation == 1
    ):
        raise model.ModelCallFailed("Fixture first head failed")
    if (models.scenario == "later-head" and models.head == 2) or (
        models.scenario in ("later-geometry", "later-geometry-cleanup") and models.head == 3
    ):
        raise model.ModelCallFailed("Fixture later head failed")
    if models.scenario in ("always-first-head", "first-head-cleanup"):
        failure = model.ModelCallFailed("Fixture first head failed")
        failure.add_note("api_key=PRIVATE_FAILURE_NOTE_KEY")
        raise failure
    if models.scenario in ("late-batch", "late-batch-extra-notes") and models.head == 256:
        if models.scenario == "late-batch-extra-notes":
            failure = RuntimeError("Fixture final geometry failed")
            for index in range(12):
                failure.add_note(f"Extra model diagnostic {index}")
            raise failure from ValueError("Fixture original nested cause")
        raise model.ModelCallFailed("Fixture final geometry failed")
    return [(index, 10.0 + coordinate) for index, coordinate in composed]


def close_prediction(self) -> None:
    if getattr(getattr(self, "models", None), "scenario", None) in ("first-head-cleanup", "later-geometry-cleanup"):
        raise RuntimeError("Fixture independent cleanup failed")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    with (
        patch.object(importlib.metadata, "version", return_value="fixture-version"),
        patch.object(model, "load_prediction_dictionary_from_bytes", return_value=Dictionary()),
        patch.object(model, "compose_net_input", side_effect=compose),
        patch.object(model, "predict_composed_element", side_effect=calculate),
        patch.object(prediction_contribution, "ReleasedPredictionSession", ObservedPrediction),
        patch.object(PredictionContribution, "close", close_prediction),
    ):
        main()
