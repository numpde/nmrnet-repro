"""Retain one SDK process call before source startup can suspend."""

from provider_core.container_guard import require_container

require_container()

from dataclasses import dataclass

from nmr_diagnostics import DiagnosticSnapshot

from provider_core.conversation_errors import ToolRejected
from provider_core.execution_setup import ExecutionSettings
from provider_core.policy_defaults import policy_default
from provider_core.time_limits import require_positive_seconds

from nmrnet_provider.worker_protocol import MAX_PAYLOAD_BYTES, require_seconds


@dataclass(frozen=True, slots=True)
class NativePolicy:
    allocation_seconds: float
    prediction_seconds: float
    source_seconds: float
    control_exchange_seconds: float = policy_default("process_host", "control_exchange_seconds")

    def __post_init__(self):
        for seconds in (
            self.allocation_seconds,
            self.prediction_seconds,
            self.source_seconds,
        ):
            require_seconds(seconds)

        require_positive_seconds(self.control_exchange_seconds)

    @property
    def phase_seconds(self):
        return self.allocation_seconds / 5


def execution_settings(policy, seconds):
    """Keep the existing bounded serial native lane, without automatic replay."""

    return ExecutionSettings(
        {
            "backend": "process",
            "host": {
                "input_bytes": MAX_PAYLOAD_BYTES,
                "result_bytes": MAX_PAYLOAD_BYTES,
                "state_values": 1,
                "progress_records": 1,
                "initialization_seconds": policy.allocation_seconds,
                "retirement_seconds": policy.allocation_seconds,
                "control_exchange_seconds": policy.control_exchange_seconds,
            },
            "operation_policy": {
                "queue_stop_request_seconds": policy.phase_seconds,
                "execution_stop_request_seconds": seconds,
                "execution_stop_grace_seconds": 10,
                "cleanup_overdue_flag_seconds": policy.phase_seconds,
                "reject_encoded_input_over_bytes": MAX_PAYLOAD_BYTES,
                "reject_encoded_result_over_bytes": MAX_PAYLOAD_BYTES,
            },
            "resource_requirement": [],
            "error_policy": {
                "max_attempts": 1,
                "retry_scientific_failures": False,
                "retry_admission_codes": [],
                "total_seconds": seconds,
            },
        }
    )


class SourceCall:
    """One use; the preparation owner retains this object until close succeeds."""

    def __init__(
        self,
        *,
        policy,
        role,
        contribution_type,
        constructor,
        startup,
        seconds,
        require_execution,
        reporting=None
    ):
        self.settings = execution_settings(policy, seconds)

        self.runner = {
            "lease_file": f"/native/{role}/.owner-session.lock",
            "socket": f"/native/{role}/runner.sock",
            "role": role,
            "startup_seconds": policy.phase_seconds,
            "retirement_seconds": policy.allocation_seconds,
        }

        (self.contribution_type, self.constructor, self.startup) = (contribution_type, constructor, startup)
        self.require_execution = require_execution
        self.reporting = reporting
        self.call = None

    async def invoke(self, method, scientific_input):
        if self.call is not None:
            raise ValueError("Source worker accepts one operation; retire it before replacement.")

        self.require_execution()

        self.call = self.settings.open_process_call(
            runner=self.runner,
            contribution_type=self.contribution_type,
            constructor=self.constructor,
            startup=self.startup,
            method=method,
            identity_method=None,
            load_reporting=None if self.reporting is None else lambda: self.reporting,
        )

        await self.call.start()
        result = await self.call(scientific_input=scientific_input, require_execution=self.require_execution)

        if isinstance(result.outcome, DiagnosticSnapshot):
            # Only the preparation owner can bind these bytes to the current Job.
            raise ToolRejected(result.outcome)

        return result.outcome

    async def retire(self):
        if self.call is not None:
            await self.call.close()
