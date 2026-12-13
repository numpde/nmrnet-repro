"""Compose scientific resources; SDK JobService owns every API Job lifecycle."""

from provider_core.container_guard import require_container

require_container()

from functools import partial

from nmrnet_inference.prediction_contribution import PredictionContribution, construct_prediction
from nmrnet_provider.geometry_client import GeometryClient
from nmrnet_provider.input_preparation import InputPreparation
from nmrnet_provider.interpreter import InputInterpreter
from nmrnet_provider.smiles_client import SmilesClient
from nmrnet_provider.source_call import execution_settings
from provider_core.api import ProviderAPI
from provider_core.attempt_record import AcknowledgedAttempt
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.uploads import JobUploads, UploadRecovery


def capture_interpreter_settings(config):
    """Share captured SDK factories across Jobs, with a fresh conversation per Job."""
    factories = config.interpreter.endpoints

    policy = {
        "interpretation_budget_seconds": config.interpreter.timeout_seconds,
        "reject_combined_messages_and_tools_over_bytes": min(
            factory.context_bytes
            for factory in factories
        ),
        "end_model_visit_after_turns": 12,
        "end_model_visit_after_rejections": 3,
        "total_http_attempts_per_turn": 2,
        "connection_timeout_seconds": 10,
        "retain_history_up_to_bytes": 1024 * 1024,
        "retain_history_up_to_records": 48,
    }

    # As in SDK from_config, admit each routed carrier without starting I/O.
    for factory in factories:
        factory(
            exchange_seconds=policy["interpretation_budget_seconds"],
            connect_seconds=policy["connection_timeout_seconds"],
        )

    return InterpreterSettings(
        factories,
        policy=policy,
        secrets=tuple(
            factory.spec.api_key
            for factory in factories
        ),
    )


def open_prediction(config, *, declaration_sha256, reporting=None):
    """Create the resident model call retained by the enclosing provider scope."""
    policy = config.service.native
    settings = execution_settings(policy, policy.prediction_seconds)

    runner = {
        "lease_file": "/native/prediction/.owner-session.lock",
        "socket": "/native/prediction/runner.sock",
        "role": "prediction",
        "startup_seconds": policy.phase_seconds,
        "retirement_seconds": policy.allocation_seconds,
    }

    startup = {
        "declaration_path": "/input/prediction-models.json",
        "weight_root": "/weight",
        "checkpoint_root": "/checkpoints",
        "expected_declaration_sha256": declaration_sha256,
    }

    return settings.open_process_call(
        runner=runner,
        contribution_type=PredictionContribution,
        constructor=construct_prediction,
        startup=startup,
        method=PredictionContribution.predict,
        identity_method=PredictionContribution.runtime_identity,
        load_reporting=None if reporting is None else lambda: reporting,
    )


def new_input_preparation(
    config,
    acknowledged: AcknowledgedAttempt,
    *,
    stopping,
    interpreter_settings,
    on_notice,
    reporting: ReportingSettings | None = None,
) -> InputPreparation:
    """Construct one acknowledged Job's source owners without starting I/O."""
    job_ref = acknowledged.start.input.job_ref
    source_api_transport = config.api.http.new_transport()
    source_store_transport = config.uploads.http.new_transport()
    source_api = ProviderAPI(config.api.identity, source_api_transport, expected_topology=config.api.expected_topology)

    uploads = JobUploads(
        job_ref,
        api=source_api,
        store=source_store_transport,
        store_origin=config.uploads.store_origin,
        limits=config.uploads.limits,
        recovery=UploadRecovery(
            maximum_attempts=3,
            initial_seconds=config.service.policy.feed_seconds,
            maximum_seconds=config.service.retry_max_seconds,
            stopping=stopping,
            on_retry=lambda failure, seconds: on_notice(
                failure,
                {"event": "source_retry", "job_ref": job_ref, "retry_seconds": seconds}
            ),
        ),
    )

    # The scientific owner gets a fresh managed conversation for this Attempt;
    # the provider-lifetime settings retain shared endpoint retry state.
    chooser = InputInterpreter(
        partial(interpreter_settings.new_interpreter, reporting=reporting),
        secrets=interpreter_settings.diagnostic_secrets,
        on_endpoint_failure=lambda index, failure: on_notice(
            failure,
            {"event": "interpreter_endpoint_failed", "job_ref": job_ref, "endpoint_index": index}
        ),
    )

    settings = config.preparation

    return InputPreparation(
        acknowledged=acknowledged,
        uploads=uploads,
        on_source_observation=lambda failure: on_notice(failure, {"event": "source_observation", "job_ref": job_ref}),
        source_api_transport=source_api_transport,
        source_store_transport=source_store_transport,
        allocate_reader=partial(
            GeometryClient,
            policy=config.service.native,
            max_members=settings.max_upload_members,
            max_listing_bytes=settings.max_upload_listing_bytes,
            reporting=reporting,
        ),
        allocate_generator=partial(SmilesClient, policy=config.service.native, reporting=reporting),
        generation_settings=settings.generation_settings,
        generation_seconds=settings.generation_seconds,
        chooser=chooser,
        max_worker_calls=settings.max_worker_calls,
        seconds=settings.seconds,
        reporting=reporting,
        diagnostic_secrets=interpreter_settings.diagnostic_secrets,
    )
