"""Choose supplied or generated coordinates in one Attempt-owned conversation.

JobUploads owns membership, grants and byte verification (provider-core/uploads.py).
The existing reader owns parsing and source correspondence; ResultPlan owns final
scientific admission. A chooser receives these concrete operations, never source
URLs, credentials, file paths or a constructor for arbitrary prepared arrays.
The chooser selects Upload records or supplies coordinate/SMILES text for a
verified Job. This owner supplies no external interpreter or format/unit inference.
"""

from provider_core.container_guard import require_container

require_container()

import asyncio
import hashlib
import reprlib
from builtins import BaseExceptionGroup
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from enum import Enum, auto

from nmrnet_inference.predict import MAX_GEOMETRIES
from nmrnet_provider.geometry_protocol import require_read_options
from nmrnet_provider.input_geometry import InputRejected, UploadMemberSource, UploadSource
from nmrnet_provider.interpreter import InterpreterEvidence

from nmrnet_provider.prepared_input import (
    DEFAULT_OUTPUT,
    GeneratedJobInput,
    OutputSettings,
    PreparedJobInput,
)

from nmrnet_provider.smiles import GenerationSettings
from nmrnet_provider.submission import select_job_pasted, select_job_smiles
from nmrnet_provider.worker_protocol import require_seconds
from provider_core.conversation import independent_interruption_failure
from provider_core.conversation_errors import ToolRejected
from provider_core.attempt_record import AcknowledgedAttempt
from provider_core.diagnostic_reporting import AttemptDiagnostic, ReportingSettings
from provider_core.task_boundary import contain_task_exit
from provider_core.validation.upstream.nmr.v1.job_input import VerifiedJobInput


class WorkLimitExceededError(ValueError):
    """A selection the provider cannot run without changing the requested science."""


@dataclass(frozen=True, slots=True)
class WorkLimits:
    max_geometries: int
    max_atoms: int
    seconds_per_conformer: int
    worker_overhead_seconds: int
    seed: int
    max_iterations: int

    def __post_init__(self):
        if not ((type(self.max_geometries) is int) and (1 <= self.max_geometries <= MAX_GEOMETRIES)):
            raise ValueError(f"preparation.max_geometries must be an integer from 1 to {MAX_GEOMETRIES}.")

        for name in ("seconds_per_conformer", "worker_overhead_seconds"):
            value = getattr(self, name)
            if (type(value) is not int) or (value <= 0):
                raise ValueError(f"preparation.{name} must be a positive integer.")

        # Validate the largest native timeout before opening any worker.
        self.generation_budget(self.max_geometries)

    def generation_budget(self, count):
        self.require_count(count)

        settings = GenerationSettings(
            seed=self.seed,
            max_iterations=self.max_iterations,
            timeout_seconds=count * self.seconds_per_conformer,
            max_atoms=self.max_atoms,
        )

        return (settings, settings.timeout_seconds + self.worker_overhead_seconds)

    def require_count(self, count):
        if (type(count) is not int) or (count < 1):
            raise InputRejected(f"The geometry count must be a whole number from 1 to {self.max_geometries}.")

        if count > self.max_geometries:
            raise WorkLimitExceededError(
                f"Requested {reprlib.repr(count)} geometries. Request at most {self.max_geometries} per Job or split the batch."
            )

    def require_geometries(self, geometries):
        self.require_count(len(geometries))

        for geometry in geometries:
            atoms = len(geometry.source_positions)
            if atoms > self.max_atoms:
                raise WorkLimitExceededError(
                    f"Selected geometry contains {atoms} atoms. Supply at most {self.max_atoms}, including hydrogens."
                )


class InputWorkerCallLimit(RuntimeError):
    """This Job used its configured read/generate calls; no further call began."""

    def __init__(self, *, maximum_calls, calls_started):
        super().__init__(
            f"This Job used its limit of {maximum_calls} attempts to read or generate molecular coordinates, "
            f"without selecting usable input. Check the molecular input or ask the provider operator about this limit."
        )

        (self.maximum_calls, self.calls_started) = (maximum_calls, calls_started)


class InputSelectionTimeLimit(RuntimeError):
    """This Job's own selection deadline elapsed and original resources retired."""

    def __init__(self, seconds, *, cause):
        super().__init__(
            f"This Job exceeded its {seconds:g}-second limit for selecting molecular input. "
            f"Check the request instructions or ask the provider operator about this limit."
        )

        (self.seconds, self.cause) = (seconds, cause)


class PreparationRetirementFailed(RuntimeError):
    """Safe caller text with ordered private cleanup causes."""

    def __init__(self, failures, *, operation_failure=None):
        super().__init__(
            "Input resource retirement is unconfirmed; preserve its allocations and private cleanup evidence."
        )

        self.failures = tuple(failures)
        self.operation_failure = operation_failure
        self.cause = operation_failure if operation_failure is not None else self.failures[0][1]
        self.interruption_cause = None


class _Phase(Enum):
    NEW = auto()
    CHOOSING = auto()
    SELECTED = auto()
    FINISHED = auto()
    RETIRING = auto()
    RETIRED = auto()


def _selected_output(value):
    if type(value) is OutputSettings:
        return value

    try:
        return OutputSettings.from_json(value)
    except (TypeError, ValueError) as cause:
        raise InputRejected(str(cause)) from cause


def require_preparation_settings(*, max_worker_calls, seconds):
    """Admit trusted budgets before startup acquires source or worker resources."""

    if not ((type(max_worker_calls) is int) and (max_worker_calls > 0)):
        raise ValueError("Cannot configure input preparation: the worker call limit must be a positive integer.")

    require_seconds(seconds)


class InputPreparation:
    """One conversation, source cache and active reader or generator allocation.

    Composition grants dedicated source API/store transports, separate from
    Attempt polling. Each worker factory owns partial allocation until it returns
    its client/host-retirement pair. The retained allocation task is shielded:
    cancellation cannot discard an allocation that completes after the caller.
    Core acquisition limits count downloads. max_worker_calls separately counts
    allocation/operation attempts, including failed allocations and worker input
    rejections. Local invalid selections use no worker call.
    Neither budget resets during corrections; total time includes chooser waits.
    The chooser grants run/retire operations. run may return immutable secret-free
    observation JSON; None means no recorded external interpretation. Its I/O must
    retire before a candidate leaves this owner, even after preparation succeeds.
    """

    def __init__(
        self,
        *,
        acknowledged: AcknowledgedAttempt,
        uploads,
        on_source_observation,
        source_api_transport,
        source_store_transport,
        allocate_reader,
        allocate_generator,
        work_limits,
        chooser,
        max_worker_calls,
        seconds,
        reporting: ReportingSettings | None = None,
        diagnostic_secrets: tuple[str, ...] = (),
    ) -> None:
        require_preparation_settings(
            max_worker_calls=max_worker_calls,
            seconds=seconds,
        )

        self._uploads = uploads
        self._on_source_observation = on_source_observation

        self._transports = (
            ("source_api_retirement", source_api_transport),
            ("source_store_retirement", source_store_transport),
        )

        self._allocate_reader = allocate_reader
        self._allocate_generator = allocate_generator

        self._work_limits = work_limits
        self._chooser = chooser
        self._chooser_task = None
        self._chooser_retirement_task = None

        # Task.cancel preserves this private identity in CancelledError.args,
        # including when model cleanup groups our stop with an earlier failure.
        self._chooser_stop = object()

        (self._max_worker_calls, self._seconds) = (max_worker_calls, seconds)
        self._worker_calls = 0
        self._phase = _Phase.NEW
        self._busy = False
        self._source = None
        self._source_task = None
        self._input_worker = None
        self._instructions = None
        self._require_execution = None
        self._candidate = None
        self.last_retirement_failure = None
        self.source_failure = None
        self._source_failure_task = None
        self._source_started_task = None
        self.chooser_failure = None
        self._interpreter_diagnostics = None

        if not ((type(acknowledged) is AcknowledgedAttempt) and (acknowledged.start.input.job_ref == uploads.job_ref)):
            raise ValueError("Input preparation requires the acknowledged Attempt for this Job's Uploads.")

        self._acknowledged = acknowledged
        self._reporting = ReportingSettings.load() if reporting is None else reporting
        self._diagnostic_secrets = tuple(diagnostic_secrets)
        self._input_diagnostics: tuple[AttemptDiagnostic, ...] = ()
        self.last_source_rejection = None

    @property
    def input_diagnostics(self) -> tuple[AttemptDiagnostic, ...]:
        """Source views retained by the same owner that admitted their consumed bytes."""

        return self._input_diagnostics

    @property
    def interpreter_diagnostics(self):
        """Private interpreter observations, separate from public interpretation."""

        return self._interpreter_diagnostics

    def retain_interpreter_diagnostics(self, content):
        """Retain immutable reviewed evidence before effects and after model cleanup.

        The session admits this with all other evidence under core's existing
        total bound. This capability does not select input or authorize a retry.
        """

        # A cancelled outer waiter can finish before its shielded model cleanup.
        # Late evidence may still arrive; this grants no further input effects.
        if self._phase not in (_Phase.CHOOSING, _Phase.SELECTED, _Phase.FINISHED, _Phase.RETIRING):
            raise ValueError("Interpreter diagnostics require this input conversation or its resource retirement.")

        if type(content) is not InterpreterEvidence:
            raise TypeError("Interpreter diagnostics require their classified snapshots and immutable private record.")

        self._interpreter_diagnostics = content

    async def prepare(self, instructions, *, require_execution):
        if self._phase is not _Phase.NEW:
            raise ValueError("Input preparation already started or retired; create a new Attempt-owned preparation session.")

        if (type(instructions) is not VerifiedJobInput) or (instructions.job_ref != self._uploads.job_ref):
            raise ValueError("Input preparation requires the verified instructions for its Job's Uploads.")

        if not (self._acknowledged.start.input == instructions.identity):
            raise ValueError("Input preparation requires the acknowledged Attempt for these exact verified instructions.")

        self._phase = _Phase.CHOOSING
        self._instructions = instructions
        self._require_execution = require_execution

        selection_deadline = asyncio.timeout(self._seconds)

        try:
            async with self._conversation():
                async with selection_deadline:
                    self._require_execution()
                    self._chooser_task = asyncio.create_task(contain_task_exit(self._run_chooser, instructions))

                    self._chooser_task.add_done_callback(self._observe_chooser)
                    cancellations = asyncio.current_task().cancelling()

                    try:
                        observation = await asyncio.shield(self._chooser_task)
                    except asyncio.CancelledError:
                        # shield replaces a child cancellation, including its
                        # reader/cleanup cause chain. Restore that observed child
                        # failure unless this caller itself was interrupted.
                        if (
                            (asyncio.current_task().cancelling() == cancellations) and
                            isinstance(
                                self.chooser_failure,
                                asyncio.CancelledError
                            )
                        ):
                            raise self.chooser_failure from self.chooser_failure.__cause__

                        raise

                if self._phase is not _Phase.SELECTED:
                    raise ValueError("Input preparation did not select valid input before finishing or retirement.")

                if observation is not None:
                    if type(observation) is not bytes:
                        raise TypeError("Interpreter observations must be immutable JSON bytes or None.")

                    self._candidate = replace(self._candidate, interpretation=observation)

            if self._phase is not _Phase.SELECTED:
                raise ValueError("Input preparation retired while observing model cleanup; its candidate cannot be accepted.")

            return self._candidate
        except TimeoutError as failure:
            if not selection_deadline.expired():
                raise

            # Only this timer establishes a Job limit. Settle original source/
            # native work before inspecting failures that may arrive after it.
            # Exceptions from retirement itself remain operational.
            await self.retire()

            independent = [
                observed
                for observed in (
                    self.source_failure,
                    self.last_retirement_failure,
                )
                if (observed is not None) and not isinstance(observed, asyncio.CancelledError)
            ]

            chooser_failure = self._independent_chooser_failure()

            if chooser_failure is not None:
                independent.append(chooser_failure)

            # Source cancellation can retain a grant/deadline/cleanup failure;
            # that owner's evidence is not a bare cancelled selection wait.
            if isinstance(self.source_failure, asyncio.CancelledError) and (self.source_failure.__cause__ is not None):
                independent.append(self.source_failure.__cause__)

            if independent:
                raise BaseExceptionGroup(
                    "Molecular input deadline expired with independent operation failures",
                    (failure, *independent)
                ) from None

            raise InputSelectionTimeLimit(self._seconds, cause=failure) from None
        finally:
            if self._phase in (_Phase.CHOOSING, _Phase.SELECTED):
                self._phase = _Phase.FINISHED

    def _independent_chooser_failure(self) -> BaseException | None:
        """Exclude only our settled stop; keep other interruptions and causes."""
        failure = self.chooser_failure

        def expected_stop(cause: BaseException | None) -> bool:
            return (
                (type(cause) is asyncio.CancelledError) and
                (len(cause.args) == 1) and
                (cause.args[0] is self._chooser_stop) and
                (independent_interruption_failure(cause) is None)
            )

        if isinstance(failure, BaseExceptionGroup):
            (_, independent) = failure.split(expected_stop)

            return independent

        independent = independent_interruption_failure(failure)

        if independent is not None:
            return independent

        return None if expected_stop(failure) else failure

    @asynccontextmanager
    async def _conversation(self):
        """Preserve the operation failure if observing model-I/O cleanup also fails."""
        operation_failure = None

        try:
            yield
        except BaseException as cause:
            operation_failure = cause

            raise
        finally:
            try:
                try:
                    await self._retire_chooser()
                except PreparationRetirementFailed as cleanup_failure:
                    self._raise_retirement_failure(cleanup_failure.failures, operation_failure=operation_failure)
                except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cleanup_failure:
                    self._raise_retirement_failure(
                        (("interpreter_retirement", cleanup_failure),),
                        operation_failure=operation_failure
                    )
            finally:
                self._retain_chooser_interruption(operation_failure)

    def _retain_chooser_interruption(self, operation_failure):
        """A successful child join must preserve operation evidence without becoming a cleanup failure."""
        child = self.chooser_failure

        if not ((operation_failure is not None) and (child is not None) and (child is not operation_failure)):
            return

        if isinstance(child, asyncio.CancelledError) and (child.__cause__ is None):
            return

        previous = operation_failure.__cause__

        if previous is not child:
            operation_failure.__cause__ = (
                child if previous is None else BaseExceptionGroup("Input interruption observations", (previous, child))
            )

    async def _retire_chooser(self):
        if self._chooser_retirement_task is None:
            self._chooser_retirement_task = asyncio.create_task(contain_task_exit(self._close_conversation))

        await asyncio.shield(self._chooser_retirement_task)

    async def _close_conversation(self):
        """One shared stop/join/close observation, including concurrent retirement."""
        failures = []

        if self._chooser_task is not None:
            try:
                await self._settle_task(self._chooser_task)
            except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
                failures.append(("interpreter_conversation", cause))

        try:
            async with asyncio.timeout(self._seconds):
                await self._chooser.retire()
        except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
            failures.append(("interpreter_retirement", cause))

        if failures:
            # Keep cancellation as data inside this shared task. Each observing
            # caller must retain its exact cancellation and all cleanup causes.
            raise PreparationRetirementFailed(failures)

    async def _run_chooser(self, instructions):
        try:
            self._require_choosing()
            self._require_execution()

            return await self._chooser.run(instructions, self)
        except BaseException as cause:
            self.chooser_failure = cause

            raise

    def _observe_chooser(self, task):
        # Joining can time out before the chooser fails. Retrieve late private
        # exceptions without replacing the exact cancellation retained by run.
        if not task.cancelled():
            task.exception()

    def _require_choosing(self):
        if self._phase is not _Phase.CHOOSING:
            raise ValueError("Input choice is not active: it has not started, already selected input or is retiring.")

    @asynccontextmanager
    async def _operation(self):
        self._require_choosing()
        self._require_execution()

        if self._busy:
            raise ValueError("Cannot choose input while another source operation is active.")

        if self._input_worker is not None:
            raise RuntimeError("Cannot choose input: the previous worker's retirement is unconfirmed.")

        if self._source_task is not None:
            raise RuntimeError("Cannot choose input: the previous source operation has not settled; retire the preparation session.")

        self._busy = True

        try:
            yield
        finally:
            self._busy = False

    async def inspect(self):
        """Expose the actual Upload membership observation, including descriptions."""

        async with self._operation():
            result = await self._source_call(self._uploads.inspect)

            self._report_source_observation()

            return result

    async def inspect_upload(self, upload_ref):
        """Inspect cached verified bytes with one separately retired reader allocation.

        Inspection consumes the existing worker-call budget even though it
        decompresses no member. Every read has a 1 MiB member ceiling plus one
        overflow probe, so max_worker_calls also bounds aggregate expansion across
        corrections. Authenticated acquisition byte/request counters stay unchanged.
        """

        async with self._operation():
            self._require_worker_budget()
            source = await self._upload_source(upload_ref)

            async with self._worker(self._allocate_reader) as reader:
                inventory = await reader.inspect_upload(source.data)

            self._require_choosing()

            return {
                "job_ref": source.job_ref,
                "upload_ref": source.upload_ref,
                "byte_length": source.byte_length,
                "content_hash": source.content_hash,
                **inventory,
            }

    async def _upload_source(self, upload_ref):
        if (self._source is None) or (self._source.upload_ref != upload_ref):
            self._source = await self._source_call(self._uploads.acquire, upload_ref)

            self._report_source_observation()

        return self._source

    def _report_source_observation(self):
        failure = self._uploads.recovery_failure

        if failure is not None:
            self._on_source_observation(failure)

    async def _source_call(self, operation, *args):
        self._require_execution()
        task = asyncio.create_task(contain_task_exit(self._start_source_call, operation, *args))
        self._source_task = task

        task.add_done_callback(self._record_source_failure)
        interrupted = False

        try:
            result = await asyncio.shield(task)

            self._require_choosing()

            return result
        except asyncio.CancelledError:
            # The task may finish after shield was interrupted but before this
            # waiter runs. Keep its owner until settlement observes its outcome.
            interrupted = True

            raise
        except BaseException:
            if task.done() and (self._source_task is task):
                self._report_source_observation()

            raise
        finally:
            if (not interrupted) and task.done() and (self._source_task is task):
                self._source_task = None

    async def _start_source_call(self, operation, *args):
        self._require_choosing()
        self._require_execution()
        self._source_started_task = asyncio.current_task()

        return await operation(*args)

    def _record_source_failure(self, task):
        if self._source_failure_task is task:
            return

        self._source_failure_task = task

        try:
            self.source_failure = task.exception()
        except asyncio.CancelledError as cause:
            # shield can replace a child's cancellation. Retain its original
            # owned cause without leaking it to the event loop's default logger.
            self.source_failure = cause

    # silent-defaults: allow-contract -- Omitted member selects a direct file; ZIP requires a name. JSON owns its unit; other formats require one. Output uses the shared settings; malformed options reject before effects.
    async def prepare_upload(
        self,
        upload_ref,
        *,
        source_format,
        source_unit=None,
        selection,
        member=None,
        alternate_location=None,
        output=DEFAULT_OUTPUT,
    ):
        """Select admitted coordinates only after reader retirement is confirmed."""

        async with self._operation():
            self._candidate = None

            selected_output = _selected_output(output)

            if type(selection) is tuple:
                self._work_limits.require_count(len(selection))

            require_read_options(source_format, source_unit, selection, alternate_location)

            if (member is not None) and ((type(member) is not str) or (not member)):
                raise InputRejected("Cannot select ZIP content: member must be an exact nonempty name, or null for a direct file.")

            self._require_worker_budget()
            source = await self._upload_source(upload_ref)

            selected_source = UploadSource(
                source.job_ref,
                source.upload_ref,
                source.byte_length,
                source.content_hash.removeprefix("sha256:")
            )

            async with self._worker(self._allocate_reader) as reader:
                options = {
                    "source_format": source_format,
                    "source_unit": source_unit,
                    "selection": selection,
                    "alternate_location": alternate_location,
                }

                if member is None:
                    geometries = await reader.read(source.data, **options)
                else:
                    prepared = await reader.read_member(source.data, member=member, **options)
                    geometries = prepared.geometries

                    selected_source = UploadMemberSource(
                        selected_source,
                        member,
                        len(prepared.source_bytes),
                        hashlib.sha256(prepared.source_bytes).hexdigest(),
                    )

            self._require_choosing()
            self._work_limits.require_geometries(geometries)
            method = source_format

            if source_format == "json":
                method = "direct_coordinate_json"
            elif source_format == "table":
                method = "coordinate_table"

            self._candidate = PreparedJobInput(
                geometries,
                method,
                selected_source,
                output=selected_output,
            )

            self._phase = _Phase.SELECTED

    # silent-defaults: allow-contract -- Omitted output selects the shared immutable defaults; malformed explicit fragments reject before effects.
    async def prepare_pasted(self, *, source_text, source_format, source_unit, output=DEFAULT_OUTPUT):
        """Select one received geometry; line positions refer to tool text."""

        async with self._operation():
            self._candidate = None

            selected_output = _selected_output(output)

            selected = select_job_pasted(
                self._instructions,
                source_text=source_text,
                source_format=source_format,
                source_unit=source_unit,
            )

            self._require_worker_budget()
            selection = None

            if source_format == "xyz":
                selection = "all"

            async with self._worker(self._allocate_reader) as reader:
                geometries = await reader.read(
                    selected.source_bytes,
                    source_format=source_format,
                    source_unit=source_unit,
                    selection=selection,
                )

            self._require_choosing()

            # Read every XYZ block, then reject multiplicity. Selecting frame 1
            # would silently discard later coordinates or malformed atom rows.
            if len(geometries) != 1:
                raise InputRejected(
                    f"Cannot use pasted coordinates: received {len(geometries)} geometries; provide exactly one. "
                    f"use an Upload with instructions for multiple geometries."
                )

            self._work_limits.require_geometries(geometries)
            method = {"table": "coordinate_table", "xyz": "xyz"}[source_format]
            self._candidate = PreparedJobInput(geometries, method, selected, output=selected_output)
            self._phase = _Phase.SELECTED

    # silent-defaults: allow-contract -- Omitted output selects the shared immutable defaults; malformed explicit fragments reject before effects.
    async def prepare_smiles(self, *, smiles, requested_count, output=DEFAULT_OUTPUT):
        """Select received SMILES after generation and confirmed retirement."""

        async with self._operation():
            self._candidate = None

            selected_output = _selected_output(output)
            (settings, operation_seconds) = self._work_limits.generation_budget(requested_count)
            selected = select_job_smiles(self._instructions, smiles=smiles, requested_count=requested_count)

            self._require_worker_budget()

            async with self._worker(
                self._allocate_generator,
                settings=settings,
                operation_seconds=operation_seconds,
            ) as generator:
                generated = await generator.generate(selected.source_bytes, selected.requested_count)

            self._require_choosing()
            self._candidate = GeneratedJobInput(selected, generated, output=selected_output)
            self._phase = _Phase.SELECTED

    def _require_worker_budget(self):
        if self._worker_calls >= self._max_worker_calls:
            raise InputWorkerCallLimit(maximum_calls=self._max_worker_calls, calls_started=self._worker_calls)

    @asynccontextmanager
    async def _worker(self, allocator, **configuration):
        """Retain the unopened SDK client before its first startup await."""
        self._require_choosing()
        self._require_execution()
        self._worker_calls += 1
        self._input_worker = allocator(require_execution=self._require_execution, **configuration)

        try:
            yield self._input_worker
        except BaseException as operation_failure:
            rejection = None

            if type(operation_failure) is ToolRejected:
                # Every caller acquired this Job's Upload or selected exact text
                # from its verified instructions before opening this worker.
                source_diagnostic = AttemptDiagnostic(
                    self._acknowledged,
                    operation_failure.retained_diagnostic(),
                    reporting=self._reporting,
                    diagnostic_secrets=self._diagnostic_secrets,
                )

                self._input_diagnostics += (source_diagnostic,)
                rejection = source_diagnostic.tool_rejection(self._acknowledged)
                self.last_source_rejection = rejection

                operation_failure = rejection

            try:
                await self._retire_worker()
            except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cleanup_failure:
                self._raise_retirement_failure(
                    (("input_worker_retirement", cleanup_failure),),
                    operation_failure=operation_failure
                )

            if rejection is not None:
                raise rejection from None

            raise
        else:
            await self._retire_worker()

    async def _retire_worker(self):
        if self._input_worker is not None:
            await self._input_worker.retire()
            self._input_worker = None

    async def _settle_source(self):
        """Stop the whole acquisition before closing its reusable HTTP transports."""
        task = self._source_task

        if task is None:
            return

        await self._settle_task(task)
        self._report_source_observation()
        self._source_task = None

    async def settle_interrupted_inspection(self):
        """Settle the interrupted inspection's owners and return retained source failure."""
        source_task = self._source_task

        if (source_task is not None) and source_task.done() and (self._source_failure_task is not source_task):
            self._record_source_failure(source_task)

        await self._settle_source()
        await self._retire_worker()

        if source_task is None:
            return None

        if self._source_failure_task is not source_task:
            self._record_source_failure(source_task)

        failure = self.source_failure

        if isinstance(failure, asyncio.CancelledError) and (failure.__cause__ is None):
            failure = None

        upload_failure = None

        if self._source_started_task is source_task:
            upload_failure = self._uploads.last_failure

        failures = []

        for item in (failure, upload_failure):
            if (item is not None) and all((item is not prior) for prior in failures):
                failures.append(item)

        if not failures:
            return None

        return failures[0] if len(failures) == 1 else BaseExceptionGroup("Input inspection failures", failures)

    async def _settle_task(self, task):
        """Cancel/join owned source or chooser work; its callback retains failures."""
        cancellation_count = asyncio.current_task().cancelling()

        if not task.done():
            if task is self._chooser_task:
                task.cancel(msg=self._chooser_stop)
            else:
                task.cancel()

        try:
            async with asyncio.timeout(self._seconds):
                await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled() or (asyncio.current_task().cancelling() > cancellation_count):
                raise
        except (Exception, BaseExceptionGroup):
            # A settled operation failure stays on its owner's failure field.
            # Its I/O owners still have to confirm independent resource cleanup.
            if not task.done():
                raise

    def _raise_retirement_failure(self, failures, *, operation_failure=None):
        self.last_retirement_failure = PreparationRetirementFailed(failures, operation_failure=operation_failure)

        interruption = None

        if isinstance(operation_failure, asyncio.CancelledError):
            interruption = operation_failure
        else:
            for (_, cause) in failures:
                if isinstance(cause, asyncio.CancelledError):
                    interruption = cause

                    break

        if interruption is not None:
            # Raising the same cancellation replaces its cause. Retain the old
            # cause before attaching this later independent cleanup failure.
            self.last_retirement_failure.interruption_cause = interruption.__cause__

            raise interruption from self.last_retirement_failure

        raise self.last_retirement_failure from None

    async def retire(self):
        """Retire every granted owner; keep failed obligations for later observation."""

        if self._phase is _Phase.RETIRED:
            return

        self._phase = _Phase.RETIRING

        previous = self._chooser_retirement_task

        if (
            (previous is not None) and
            previous.done() and
            not previous.cancelled() and
            (previous.exception() is not None)
        ):
            # Explicit retirement may re-observe a completed failed cleanup.
            # Pending cleanup stays shared; choice and scientific work stay shut.
            self._chooser_retirement_task = None

        failures = []

        try:
            await self._retire_chooser()
        except PreparationRetirementFailed as cause:
            failures.extend(cause.failures)
        except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
            failures.append(("interpreter_retirement", cause))

        try:
            await self._settle_source()
        except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
            failures.append(("source_operation", cause))

        try:
            await self._retire_worker()
        except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
            failures.append(("input_worker_retirement", cause))

        for (label, transport) in self._transports:
            try:
                await transport.retire()
            except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
                failures.append((label, cause))

        if failures:
            self._raise_retirement_failure(failures)

        self._source = self._candidate = self._instructions = None
        self._phase = _Phase.RETIRED
