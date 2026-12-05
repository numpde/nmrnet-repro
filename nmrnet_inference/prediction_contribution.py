"""Expose NMRNet's ordered request batch as one SDK-owned scientific call."""

from __future__ import annotations

from provider_core.container_guard import require_container

require_container()

import importlib.metadata
import platform
from asyncio import CancelledError
from dataclasses import dataclass
from pathlib import Path

from provider_core.scientific import Contribution, InterruptionSupport, ScientificControl, operation

from .model import ModelCallFailed
from .release import ReleasedPredictionSession, SelectedReleaseModels


@dataclass(frozen=True, slots=True, kw_only=True)
class PredictionBatch:
    """The exact ordered coordinate requests admitted by source preparation."""

    requests: tuple[bytes, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class PredictionRuntime:
    """Observed runtime and dictionary identity returned by the worker itself."""

    python: str
    installed_distributions: dict[str, str]
    prediction_declaration_sha256: str
    dictionary_sha256: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PredictionOutcomes:
    """Complete ordered per-geometry outcomes, including private evidence."""

    outcomes: tuple[dict[str, object], ...]


class PredictionContribution(Contribution):
    """Keep the model owner resident and give each batch its own one-use session."""

    def __init__(self, *, startup):
        super().__init__()

        for name in ("inference.wheelhouse.lock", "unicore-source.json"):
            if (Path("/input") / name).read_bytes() != (Path("/opt/inference") / name).read_bytes():
                raise ValueError(f"Cannot start prediction: embedded {name} differs from its mounted declaration.")

        self.models = SelectedReleaseModels(
            declaration_path=Path(startup["declaration_path"]),
            weight_root=Path(startup["weight_root"]),
            checkpoint_root=Path(startup["checkpoint_root"]),
        )

        self.expected_declaration_sha256 = startup["expected_declaration_sha256"]

    @operation()
    def runtime_identity(self) -> PredictionRuntime:
        self.models.load_dictionary()

        if self.models.declaration_sha256 != self.expected_declaration_sha256:
            raise ValueError("Cannot start prediction: loaded declaration differs from the admitted prediction declaration.")

        return PredictionRuntime(
            python=platform.python_version(),
            installed_distributions={
                name: importlib.metadata.version(name)
                for name in ("torch", "numpy", "scikit-learn", "joblib")
            },
            prediction_declaration_sha256=self.models.declaration_sha256,
            dictionary_sha256=self.models.observed_artifacts()["dictionary"]["sha256"],
        )

    @operation(interruption=InterruptionSupport.COOPERATIVE, retryable_failures=(ModelCallFailed,))
    def predict(self, *, scientific_input: PredictionBatch, control: ScientificControl) -> PredictionOutcomes:
        prediction = ReleasedPredictionSession(self.models)
        handle = prediction.prepare(scientific_input.requests)

        if control.stop_requested:
            raise CancelledError("Prediction stopped after preparation; model execution was not entered.")

        outcomes = prediction.execute(handle)

        return PredictionOutcomes(outcomes=tuple(outcomes))


def construct_prediction(*, startup):
    """Construct the declared prediction contribution for the installed worker."""

    return PredictionContribution(startup=startup)
