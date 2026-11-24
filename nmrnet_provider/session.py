"""Bind one admitted Job's prepared geometries to science and confirmed retirement.

The protocol owner is provider_core.analysis.AnalysisSession. Core owns current
server observations, execution entry, terminal choice and delivery handoff.
This binding owns prepared scientific input and result admission; the SDK owns
worker startup, recovery and retirement.
The required preparation owner supplies admitted sources and owns their cleanup.
"""

from tools.container_guard import require_container

require_container()

import asyncio
import copy
import hashlib
import json
from dataclasses import dataclass
from enum import Enum, auto

from nmrnet_inference.prediction_contribution import PredictionBatch
from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.input_preparation import PreparationRetirementFailed
from nmrnet_provider.native_session import NativeWorkerExited
from nmrnet_provider.prepared_input import GeneratedJobInput, PreparedJobInput
from nmrnet_provider.result import RESULT_SCHEMA_ID, ResultCapacityExceeded, ResultPlan
from provider_core.analysis import (
    AnalysisFailure,
    AnalysisOutcomeUnresolved,
    AnalysisSuccess,
    ObservedWorkerCrash,
    PreparedAnalysis,
)
from provider_core.attempt_record import AcknowledgedAttempt, LocalExecutionPhase, ProtectedEvidence
from provider_core.execution import ExecutionStopped
from provider_core.validation.upstream.nmr.v1.job_input import VerifiedJobInput


class ResultAssemblyFailed(RuntimeError):
    """Keep the raw reply in memory; process reports retain only metadata."""

    def __init__(self, worker_result, prepared_identity):
        super().__init__(
            "Cannot assemble the scientific result; the full worker reply remains only in memory. "
            "The process report contains partial metadata and the underlying cause."
        )
        self.worker_result = worker_result
        self.prepared_identity = prepared_identity


class PreparationEvidenceFailed(RuntimeError):
    """Keep unadmitted evidence in memory for a bounded private process report."""

    def __init__(self, document, *, preparation_failure=None):
        super().__init__(
            "Cannot retain preparation evidence before prediction; its full payload remains only in memory. "
            "The process report contains partial diagnostic evidence and the underlying cause."
        )
        self.document = document
        self.preparation_failure = preparation_failure


class SessionRetirementFailed(RuntimeError):
    """Safe context with ordered private failures from independent cleanup owners."""

    def __init__(self, failures):
        super().__init__("Scientific retirement is unconfirmed; preserve the allocation and all private cleanup failures.")
        self.failures = tuple(failures)
        self.cause = self.failures[0][1]
        self.interruption_cause = None


class _Phase(Enum):
    NEW = auto()
    PREPARING = auto()
    PREPARED = auto()
    EXECUTING = auto()
    FINISHED = auto()
    RETIRING = auto()
    RETIRED = auto()


def _evidence(document):
    return ProtectedEvidence(
        "nmrnet.scientific_evidence.v1",
        json.dumps(document, allow_nan=False, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"),
    )


def _scientific_evidence_document(outcomes, identity):
    document = {
        "geometries": [
            {key: item[key] for key in ("request_sha256", "prediction", "provenance", "private_warnings")} for item in outcomes
        ]
    }
    for key in ("preparation_diagnostics", "interpreter_diagnostics"):
        if key in identity:
            document[key] = identity[key]
    return document


def _unrounded_prediction(prediction):
    # ResultPlan already admitted every raw number. Keep its exact binary64
    # value, without the potentially 309-character spelling of a Python int.
    return {
        "unit": prediction["unit"],
        "predictions": [{**row, "shift_ppm": float(row["shift_ppm"])} for row in prediction["predictions"]],
    }


def _preparation_diagnostics(prepared):
    """Project private observations without source text, coordinates or stereo."""
    if type(prepared) is GeneratedJobInput:
        return [
            {
                "source_sha256": prepared.source.source_sha256,
                "provenance_sha256": hashlib.sha256(prepared.generated.provenance).hexdigest(),
                "diagnostic": prepared.generated.diagnostic,
            }
        ]
    return [
        {
            "geometry_id": f"geometry-{index}",
            "source_sha256": geometry.source_sha256,
            "source_record_number": geometry.source_record_number,
            "diagnostic": geometry.diagnostic,
        }
        for index, geometry in enumerate(prepared.geometries, 1)
        if geometry.diagnostic is not None
    ]


def _prepared_identity(plan, prepared, interpreter_diagnostics):
    document = json.loads(plan.prepared_identity)
    diagnostics = _preparation_diagnostics(prepared)
    if diagnostics:
        document["preparation_diagnostics"] = diagnostics
    if interpreter_diagnostics is not None:
        document["interpreter_diagnostics"] = json.loads(interpreter_diagnostics)
    try:
        # Carry these observations in the prepared evidence owned by the live
        # Attempt; core applies its existing evidence limit.
        return ProtectedEvidence(
            "nmrnet.prepared_input.v1",
            json.dumps(document, allow_nan=False, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"),
        )
    except Exception as cause:
        raise PreparationEvidenceFailed(document) from cause


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedExecution:
    handle: PreparedAnalysis
    requests: tuple[bytes, ...]
    plan: ResultPlan


class NMRNetSession:
    """A single-use session created before preparation acquires worker resources.

    Composition supplies an unstarted SDK prediction owner, started only after
    input succeeds. Its runtime evidence is captured at startup. Metadata is copied
    so later caller mutation cannot alter result planning. This object has no API
    credentials or publication authority.
    """

    def __init__(
        self,
        *,
        prediction,
        execution_identity,
        selected_artifacts,
        input_preparation,
    ):
        self._prediction = prediction
        self._input_preparation = input_preparation
        self._acknowledged = None
        self._facts = copy.deepcopy(
            {
                "execution_identity": execution_identity,
                "selected_artifacts": selected_artifacts,
            }
        )
        self._phase = _Phase.NEW
        self._prepared = None
        self.last_retirement_failure = None

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if self._phase is not _Phase.NEW:
            raise ValueError("Scientific session already accepted preparation or retirement; create a new session.")
        self._phase = _Phase.PREPARING
        if (
            type(acknowledged) is not AcknowledgedAttempt
            or type(instructions) is not VerifiedJobInput
            or acknowledged.local_phase is not LocalExecutionPhase.NOT_ENTERED
            or acknowledged.admission.state != "in_progress"
            or acknowledged.start.input != instructions.identity
        ):
            raise ValueError("Scientific preparation requires the active unexecuted Attempt and its exact verified input.")
        self._acknowledged = acknowledged
        try:
            prepared = await self._input_preparation.prepare(instructions, require_execution=report_condition.require_execution)
        except (NativeWorkerExited, PreparationRetirementFailed) as cause:
            original = cause
            while type(original) is PreparationRetirementFailed:
                original = original.operation_failure
            if type(original) is not NativeWorkerExited:
                raise
            raise self._worker_crash(original, cause=cause) from None
        # silent-defaults: allow-exception-outcome -- Route invalid user input through _failed_preparation; evidence failures still propagate.
        except InputRejected as cause:
            return self._failed_preparation(cause, instructions)
        if self._phase is not _Phase.PREPARING:
            raise ValueError("Input preparation finished after retirement began; scientific dispatch is blocked.")
        if type(prepared) not in (PreparedJobInput, GeneratedJobInput):
            raise TypeError("Scientific preparation requires the input owner's frozen supplied or generated geometry collection.")
        report_condition.require_execution()
        await self._prediction.start()
        if self._phase is not _Phase.PREPARING:
            raise ValueError("Scientific startup finished after retirement began; prediction dispatch is blocked.")
        runtime = self._prediction.runtime_identity
        self._facts["runtime_expectations"] = {
            "python": runtime.python,
            "installed_distributions": runtime.installed_distributions,
        }
        try:
            plan = ResultPlan(
                prepared,
                job_ref=instructions.job_ref,
                execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
                input_fingerprint=instructions.identity.input_fingerprint,
                **self._facts,
            )
        # silent-defaults: allow-exception-outcome -- Route result capacity refusal through _failed_preparation; evidence failures still propagate.
        except ResultCapacityExceeded as cause:
            return self._failed_preparation(cause, instructions)
        diagnostics = self._input_preparation.interpreter_diagnostics
        handle = PreparedAnalysis(_prepared_identity(plan, prepared, diagnostics))
        reservation = _scientific_evidence_document(plan.scientific_evidence_reservation(), json.loads(handle.identity.content))
        try:
            _evidence(reservation)
        except Exception as cause:
            raise PreparationEvidenceFailed({"scientific_evidence_reservation": reservation}) from cause
        # Core binds this identity to the live Attempt before execute(). Keep
        # the admitted bytes here so the worker receives that same preparation.
        if type(prepared) is GeneratedJobInput:
            # repo-check: allow-tuple-generator -- PredictionBatch requires a tuple of exact bytes; retain the generated batch for execution; proof=tests/integration/provider_core/normative/test_nmrnet_smiles_session.py::SmilesSessionTests.test_generated_batch_keeps_order_and_diagnostics_through_one_prediction_path
            requests = tuple(item.request_bytes for item in prepared.generated.conformers)
        else:
            # repo-check: allow-tuple-generator -- PredictionBatch requires a tuple of exact bytes; retain the supplied batch for execution; proof=tests/integration/provider_core/test_nmrnet_session.py::NMRNetSessionTests.test_preparation_owner_supplies_one_ordered_batch_and_retires_with_session
            requests = tuple(geometry.request_bytes for geometry in prepared.geometries)
        self._prepared = _PreparedExecution(handle, requests, plan)
        self._phase = _Phase.PREPARED
        return handle

    def _failed_preparation(self, cause, instructions):
        if self._phase is not _Phase.PREPARING:
            raise ValueError("Preparation failure arrived after retirement began; it cannot become a Job outcome.") from cause
        self._phase = _Phase.FINISHED
        document = {"input_fingerprint": instructions.identity.input_fingerprint}
        try:
            if self._input_preparation.interpreter_diagnostics is not None:
                document["interpreter_diagnostics"] = json.loads(self._input_preparation.interpreter_diagnostics)
            if isinstance(cause, ResultCapacityExceeded):
                code = "result_size_limit"
            else:
                code = "invalid_input"
                document.update(preparation_failure=str(cause), diagnostic=cause.diagnostic)
            evidence = _evidence(document)
        except Exception as evidence_failure:
            # Retain the original typed failure too: a capacity/encoding error
            # must not erase its complete private observations or partial batch.
            raise PreparationEvidenceFailed(document, preparation_failure=cause) from evidence_failure
        return AnalysisFailure(code, str(cause), evidence)

    async def execute(self, handle, *, report_condition):
        """Run the prepared batch with configured retry and preserve operator failures."""
        if self._phase is not _Phase.PREPARED or handle is not self._prepared.handle:
            raise ValueError("Scientific execution requires this session's current prepared handle.")
        prepared = self._prepared
        self._prepared = None
        self._phase = _Phase.EXECUTING
        try:
            result = await self._prediction(
                scientific_input=PredictionBatch(requests=prepared.requests),
                require_execution=report_condition.require_execution,
            )
            result = result.outcomes
        except ExecutionStopped:
            raise
        except Exception as cause:
            # A worker exception establishes no reviewed public scientific
            # failure; retain the Attempt and its original SDK evidence
            raise AnalysisOutcomeUnresolved("NMRNet did not return a complete prediction result") from cause
        try:
            if self._phase is not _Phase.EXECUTING:
                raise ValueError("Scientific result arrived after retirement began; it cannot be accepted.")
            content = prepared.plan.finish(result)
            document = _scientific_evidence_document(
                ({**item, "prediction": _unrounded_prediction(item["prediction"])} for item in result),
                json.loads(prepared.handle.identity.content),
            )
            evidence = _evidence(document)
        except Exception as cause:
            # The model already returned. Keep that exact outcome if assembly or
            # evidence capacity fails; core must not rerun science to recover it.
            raise ResultAssemblyFailed(result, prepared.handle.identity) from cause
        self._phase = _Phase.FINISHED
        return AnalysisSuccess(RESULT_SCHEMA_ID, content, evidence)

    def _worker_crash(self, failure, *, cause):
        if self._phase is not _Phase.PREPARING:
            raise ValueError("Native source exit arrived outside active input preparation.") from failure
        runner = failure.runner
        return ObservedWorkerCrash.from_session(
            self._acknowledged,
            phase="preparing",
            owner=self,
            runner=runner,
            evidence=_evidence(
                {
                    "native_operation": {
                        "role": runner.role,
                        "generation": runner.generation,
                        "operation": runner.operation,
                    }
                }
            ),
            cause=cause,
        )

    async def retire(self):
        """Retire input resources and the SDK-owned prediction process independently."""
        if self._phase is _Phase.RETIRED:
            return
        self._phase = _Phase.RETIRING
        self._prepared = None
        failures = []
        try:
            await self._input_preparation.retire()
        except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
            failures.append(("input_retirement", cause))
        try:
            await self._prediction.close()
        except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
            failures.append(("prediction_retirement", cause))
        if failures:
            self._raise_retirement_failure(failures)
        self._phase = _Phase.RETIRED

    def _raise_retirement_failure(self, failures):
        self.last_retirement_failure = SessionRetirementFailed(failures)
        # Both replacement and final retirement preserve cancellation, along
        # with the earliest cleanup cause and independent later observations.
        for _, cause in failures:
            if isinstance(cause, asyncio.CancelledError):
                self.last_retirement_failure.interruption_cause = cause.__cause__
                raise cause from self.last_retirement_failure
        raise self.last_retirement_failure from None
