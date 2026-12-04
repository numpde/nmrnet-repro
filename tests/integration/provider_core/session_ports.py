"""Explicit coordinate-only preparation for scientific session tests.

The tests choose output settings independently of verified scientific JSON. This
port runs no interpreter and owns no source transports or native resources.
"""

from types import SimpleNamespace

from nmrnet_inference.prediction_contribution import PredictionOutcomes
from nmrnet_provider.input_geometry import prepare_json
from nmrnet_provider.prepared_input import DEFAULT_OUTPUT, PreparedJobInput


class CoordinateJsonPreparation:
    interpreter_diagnostics = None
    input_diagnostics = ()

    # silent-defaults: allow-contract -- Omission uses the shared fixture output settings; explicit settings are forwarded unchanged.
    def __init__(self, *, output=DEFAULT_OUTPUT):
        self.output = output

    async def prepare(self, instructions, *, require_execution):
        require_execution()

        return PreparedJobInput(
            (prepare_json(instructions.specification_bytes),),
            "direct_coordinate_json",
            output=self.output
        )

    async def retire(self):
        pass


class RecordingPredictionCall:
    """Recording science and retirement behind the SDK call's public interface."""

    def __init__(self, acquire):
        self.acquire = acquire
        self.worker = self.retirement = None
        self.closed = False

    @classmethod
    def from_started(cls, worker, retirement):
        """Lend an already-started recording model to Job-only session tests."""
        call = cls(None)
        (call.worker, call.retirement) = (worker, retirement)
        call.runtime_identity = SimpleNamespace(**worker.runtime)

        return call

    async def start(self):
        (self.worker, self.retirement, runtime) = await self.acquire()
        self.runtime_identity = SimpleNamespace(**runtime)

        if self.closed:
            raise RuntimeError("Scientific retirement started before startup completed")

        return self

    async def __call__(self, *, scientific_input, require_execution):
        require_execution()
        handle = await self.worker.prepare(scientific_input.requests)

        if self.closed:
            raise ValueError("Scientific retirement prevents model execution")

        require_execution()

        return PredictionOutcomes(outcomes=await self.worker.execute(handle))

    async def close(self):
        self.closed = True

        if self.retirement is not None:
            failures = await self.retirement.retire_channel(self.worker)

            if failures:
                raise BaseExceptionGroup("Recording prediction retirement failed", [cause for (_, cause) in failures])
