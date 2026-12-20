"""Bind one admitted Job's prepared geometries to science and confirmed retirement.

The protocol owner is provider_core.analysis.AnalysisSession. Core owns current
server observations, execution entry, terminal choice and delivery handoff.
This binding owns prepared scientific input and result admission; the SDK owns
worker startup, recovery and retirement.
The required preparation owner supplies admitted sources and owns their cleanup.
"""

from provider_core.container_guard import require_container

require_container()

import asyncio
import copy
import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial

from nmr_diagnostics import DiagnosticError, DiagnosticSnapshot, Sensitive, Sensitivity, render, sensitivity, snapshot

from nmrnet_inference.prediction_contribution import PredictionBatch
from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.input_preparation import (
    InputSelectionTimeLimit,
    InputWorkerCallLimit,
    PreparationRetirementFailed,
    WorkLimitExceededError,
)

from nmrnet_provider.interpreter import InterpreterEvidence, interpretation_guidance
from nmrnet_provider.native_diagnostics import NativeDiagnostic
from nmrnet_provider.prepared_input import GeneratedJobInput, PreparedJobInput
from nmrnet_provider.result import ResultCapacityExceeded, ResultPlan
from nmrnet_provider.smiles import ConformerShortfall
from nmrnet_provider.smiles_protocol import ConformerOutputLimit, conformer_evidence

from provider_core.analysis import (
    AnalysisFailure,
    AnalysisOutcomeUnresolved,
    AnalysisSuccess,
    PreparedAnalysis,
)

from provider_core.attempt_record import AcknowledgedAttempt, LocalExecutionPhase, ProtectedEvidence
from provider_core.conversation_errors import ToolRejected
from provider_core.contribution_errors import ErrorCode
from provider_core.execution import ExecutionStopped
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostics import operator_redactor
from provider_core.interpreter import InterpretationFailed, InterpretationInputRejected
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

    def __init__(self, document, *, preparation_failure=None, interpreter_diagnostics=()):
        super().__init__(
            "Cannot retain preparation evidence before prediction; its full payload remains only in memory. "
            "The process report contains partial diagnostic evidence and the underlying cause."
        )

        self.document = document
        self.preparation_failure = preparation_failure
        self.interpreter_diagnostics = interpreter_diagnostics


class SessionRetirementFailed(RuntimeError):
    """Safe context with ordered private failures from independent cleanup owners."""

    def __init__(self, failures):
        super().__init__(
            "Scientific retirement is unconfirmed; preserve the allocation and all private cleanup failures."
        )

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


class FailureCode(ErrorCode):
    INVALID_INPUT = auto()
    PREPARATION_LIMIT = auto()
    CONFORMER_TIMEOUT = auto()
    CONFORMER_SHORTFALL = auto()
    INTERPRETATION_FAILED = auto()
    RESULT_SIZE_LIMIT = auto()


def _evidence(document):
    return ProtectedEvidence(
        "nmrnet.scientific_evidence.v1",
        json.dumps(document, allow_nan=False, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"),
    )


def _scientific_evidence_document(outcomes, identity):
    document = {
        "geometries": [
            {
                key: item[key]
                for key in ("request_sha256", "prediction", "provenance", "private_warnings")
            }
            for item in outcomes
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
        "predictions": [
            {**row, "shift_ppm": float(row["shift_ppm"])}
            for row in prediction["predictions"]
        ],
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
        for (index, geometry) in enumerate(prepared.geometries, 1)
        if geometry.diagnostic is not None
    ]


def _prepared_identity(plan, prepared, interpreter_diagnostics):
    document = json.loads(plan.prepared_identity)
    diagnostics = _preparation_diagnostics(prepared)

    if diagnostics:
        document["preparation_diagnostics"] = diagnostics

    if interpreter_diagnostics is not None:
        if type(interpreter_diagnostics) is not InterpreterEvidence:
            raise TypeError("Prepared input requires classified interpreter evidence.")

        document["interpreter_diagnostics"] = json.loads(interpreter_diagnostics.content)

    try:
        # Carry these observations in the prepared evidence owned by the live
        # Attempt; core applies its existing evidence limit.
        return ProtectedEvidence(
            "nmrnet.prepared_input.v1",
            json
            .dumps(document, allow_nan=False, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            .encode(
                "ascii"
            ),
        )
    except Exception as cause:
        raise PreparationEvidenceFailed(
            document,
            interpreter_diagnostics=() if interpreter_diagnostics is None else interpreter_diagnostics.diagnostics,
        ) from cause


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedExecution:
    handle: PreparedAnalysis
    requests: tuple[bytes, ...]
    plan: ResultPlan


class NMRNetSession:
    """A single-use session created before preparation acquires worker resources.

    Composition lends an already-started SDK prediction owner and retains it
    until the job service settles. This session owns Job-specific input resources.
    Native runtime evidence is captured by the SDK. Metadata is copied
    so later caller mutation cannot alter result planning. This object has no API
    credentials or publication authority.
    """

    def __init__(
        self,
        *,
        prediction,
        execution_identity,
        selected_artifacts,
        new_input_preparation,
        reporting=None,
        diagnostic_secrets=(),
    ):
        self._prediction = prediction
        self._new_input_preparation = new_input_preparation
        self._input_preparation = None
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
        self._reporting = ReportingSettings.load() if reporting is None else reporting
        self._diagnostic_secrets = diagnostic_secrets
        self._redact = operator_redactor(secrets=diagnostic_secrets)

    async def prepare(self, acknowledged, instructions, *, report_condition) -> PreparedAnalysis | AnalysisFailure:
        """Select known input outcomes while the SDK retains their cleanup owner."""

        if self._phase is not _Phase.NEW:
            raise ValueError("Scientific session already accepted preparation or retirement; create a new session.")

        self._phase = _Phase.PREPARING

        if (
            (type(acknowledged) is not AcknowledgedAttempt) or
            (type(instructions) is not VerifiedJobInput) or
            (acknowledged.local_phase is not LocalExecutionPhase.NOT_ENTERED) or
            (acknowledged.admission.state != "in_progress") or
            (acknowledged.start.input != instructions.identity)
        ):
            raise ValueError("Scientific preparation requires the active unexecuted Attempt and its exact verified input.")

        self._acknowledged = acknowledged
        self._input_preparation = self._new_input_preparation(acknowledged)

        try:
            prepared = await self._input_preparation.prepare(
                instructions,
                require_execution=report_condition.require_execution,
            )
        # silent-defaults: allow-exception-outcome -- Route invalid user input through _failed_preparation; evidence failures still propagate.
        except (
            InputRejected,
            InterpretationFailed,
            InterpretationInputRejected,
            WorkLimitExceededError,
            InputSelectionTimeLimit,
            InputWorkerCallLimit,
        ) as cause:
            return self._failed_preparation(cause, instructions)
        except (ConformerShortfall, ConformerOutputLimit) as cause:
            if self._phase is not _Phase.PREPARING:
                raise

            return self._failed_preparation(cause, instructions)
        except PreparationRetirementFailed as failure:
            # This owner records the operation and cleanup failures separately.
            # Classify only its known refusal; Session.retire retries its resources.
            operation_failure = failure.operation_failure

            # Reader and chooser cleanup can wrap the same known outcome. Only
            # these concrete owned records are traversed; groups stay unresolved.
            while type(operation_failure) is PreparationRetirementFailed:
                operation_failure = operation_failure.operation_failure

            if isinstance(operation_failure, (InputRejected, InterpretationFailed, InterpretationInputRejected)):
                return self._failed_preparation(operation_failure, instructions, retirement_failure=failure)

            if (
                (type(operation_failure) is ToolRejected) and
                (
                    operation_failure is self._input_preparation.last_source_rejection
                )
            ):
                return self._failed_preparation(operation_failure, instructions, retirement_failure=failure)

            raise

        if self._phase is not _Phase.PREPARING:
            raise ValueError("Input preparation finished after retirement began; scientific dispatch is blocked.")

        if type(prepared) not in (PreparedJobInput, GeneratedJobInput):
            raise TypeError("Scientific preparation requires the input owner's frozen supplied or generated geometry collection.")

        report_condition.require_execution()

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

        reservation = _scientific_evidence_document(
            plan.scientific_evidence_reservation(),
            json.loads(handle.identity.content)
        )

        try:
            _evidence(reservation)
        except Exception as cause:
            raise PreparationEvidenceFailed(
                {"scientific_evidence_reservation": reservation},
                interpreter_diagnostics=() if diagnostics is None else diagnostics.diagnostics,
            ) from cause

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

    def _classify_preparation(self, cause, document):
        """Keep native data in protected evidence and return the public Job explanation."""
        if isinstance(cause, (InputSelectionTimeLimit, InputWorkerCallLimit)):
            document["preparation_failure"] = str(cause)
            return (FailureCode.PREPARATION_LIMIT, str(cause))

        if isinstance(cause, WorkLimitExceededError):
            return (FailureCode.INVALID_INPUT, str(cause))

        if isinstance(cause, (ConformerShortfall, ConformerOutputLimit)):
            if isinstance(cause, ConformerShortfall):
                code = FailureCode.CONFORMER_TIMEOUT if cause.timed_out else FailureCode.CONFORMER_SHORTFALL
                message = str(cause)
                generation = conformer_evidence(cause.partial)
            else:
                code = FailureCode.RESULT_SIZE_LIMIT
                message = f"{cause} Request fewer conformers."
                generation = json.loads(cause.diagnostic)

            diagnostic = NativeDiagnostic()
            diagnostic.write(self._redact(generation["diagnostic"]))
            generation["diagnostic"] = diagnostic.value()
            document["generation_failure"] = generation
            return (code, message)

        if isinstance(cause, ResultCapacityExceeded):
            return (
                FailureCode.RESULT_SIZE_LIMIT,
                "The requested result may exceed the publication size limit. Prediction did not run. "
                "Reduce the requested input or output detail.",
            )

        if isinstance(cause, (InterpretationFailed, InterpretationInputRejected, ToolRejected)):
            return (FailureCode.INTERPRETATION_FAILED, "NMRNet could not interpret this Job. Prediction did not run.")

        document.update(
            preparation_failure=self._redact(str(cause)),
            diagnostic=None if cause.diagnostic is None else self._redact(cause.diagnostic),
        )
        return (
            FailureCode.INVALID_INPUT,
            "NMRNet could not prepare the selected input. Review the supplied structure and input instructions.",
        )

    def _failed_preparation(self, cause, instructions, *, retirement_failure=None):
        if self._phase is not _Phase.PREPARING:
            raise ValueError(
                "Preparation failure arrived after retirement began; it cannot become a Job outcome."
            ) from cause

        self._phase = _Phase.FINISHED

        document = {"input_fingerprint": instructions.identity.input_fingerprint}
        interpreter_evidence = self._input_preparation.interpreter_diagnostics

        if (interpreter_evidence is not None) and (type(interpreter_evidence) is not InterpreterEvidence):
            raise TypeError("Failed preparation requires classified interpreter evidence.")

        try:
            if interpreter_evidence is not None:
                document["interpreter_diagnostics"] = json.loads(interpreter_evidence.content)

            (code, message) = self._classify_preparation(cause, document)
            evidence = _evidence(document)
        except Exception as evidence_failure:
            # Retain the original typed failure too: a capacity/encoding error
            # must not erase its complete private observations or partial batch.
            raise PreparationEvidenceFailed(
                document,
                preparation_failure=cause,
                interpreter_diagnostics=() if interpreter_evidence is None else interpreter_evidence.diagnostics,
            ) from evidence_failure

        source_fingerprint = Sensitive(instructions.identity.input_fingerprint, Sensitivity.INPUT)

        if code is FailureCode.INTERPRETATION_FAILED:
            guidance = Sensitive(interpretation_guidance(cause), Sensitivity.PUBLIC)
            failure = DiagnosticError(t"{guidance} {source_fingerprint=}")
            failure.__cause__ = cause
        else:
            input_reason = Sensitive(str(cause), Sensitivity.INPUT)

            failure = DiagnosticError(t"Input preparation failed: {input_reason=}; {source_fingerprint=}")

        def related(current: BaseException) -> Iterator[DiagnosticSnapshot]:
            if current is not failure:
                return

            if isinstance(cause, InputRejected):
                with sensitivity(Sensitivity.INPUT, independent=True):
                    native = Sensitive(Sensitive(cause.diagnostic, Sensitivity.INPUT), Sensitivity.EXTERNAL)
                    reader = DiagnosticSnapshot.from_message(t"InputRejected: {native=}")

                yield reader

            if code is not FailureCode.INTERPRETATION_FAILED:
                yield self._operator_diagnostic("input_preparation", cause)

            retirement = retirement_failure

            while type(retirement) is PreparationRetirementFailed:
                for (phase, error) in retirement.failures:
                    yield self._operator_diagnostic(phase, error)

                retirement = retirement.operation_failure

            if interpreter_evidence is not None:
                yield from interpreter_evidence.diagnostics

        return AnalysisFailure(
            code=code,
            message=message,
            error=failure,
            capture=partial(snapshot, related=related),
            service_context="Prediction did not run." if code is FailureCode.INTERPRETATION_FAILED else None,
            evidence=evidence,
            reporting=self._reporting,
            diagnostic_secrets=self._diagnostic_secrets,
            input_diagnostics=self._input_preparation.input_diagnostics,
        )

    def _operator_diagnostic(self, phase: str, error: BaseException) -> DiagnosticSnapshot:
        """External model quotes must never grant access to a private native failure."""
        captured = snapshot(error).redacted(self._redact)
        details = render(captured, allowed=self._reporting.diagnostic_categories.operator_categories).splitlines()

        with sensitivity(Sensitivity.OPERATOR, independent=True):
            return DiagnosticSnapshot.from_message(t"{phase=}; {details=}")

    async def execute(self, handle, *, report_condition):
        """Run the prepared batch once and preserve original operational failures."""

        if (self._phase is not _Phase.PREPARED) or (handle is not self._prepared.handle):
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

            payload = prepared.plan.finish(result)

            document = _scientific_evidence_document(
                (
                    {**item, "prediction": _unrounded_prediction(item["prediction"])}
                    for item in result
                ),
                json.loads(prepared.handle.identity.content),
            )

            evidence = _evidence(document)
        except Exception as cause:
            # The model already returned. Keep that exact outcome if assembly or
            # evidence capacity fails; core must not rerun science to recover it.
            raise ResultAssemblyFailed(result, prepared.handle.identity) from cause

        self._phase = _Phase.FINISHED

        return AnalysisSuccess(result=payload, evidence=evidence)

    async def retire(self):
        """Retire this Job's inputs; the enclosing SDK scope owns the resident model."""

        if self._phase is _Phase.RETIRED:
            return

        self._phase = _Phase.RETIRING
        self._prepared = None

        failures = []

        if self._input_preparation is not None:
            try:
                await self._input_preparation.retire()
            except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
                failures.append(("input_retirement", cause))

        if failures:
            self._raise_retirement_failure(failures)

        self._phase = _Phase.RETIRED

    def _raise_retirement_failure(self, failures):
        self.last_retirement_failure = SessionRetirementFailed(failures)

        # Both replacement and final retirement preserve cancellation, along
        # with the earliest cleanup cause and independent later observations.
        for (_, cause) in failures:
            if isinstance(cause, asyncio.CancelledError):
                self.last_retirement_failure.interruption_cause = cause.__cause__

                raise cause from self.last_retirement_failure

        raise self.last_retirement_failure from None
