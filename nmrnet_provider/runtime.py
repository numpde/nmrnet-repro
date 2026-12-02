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
from provider_core.chat import ChatEndpointFactory
from provider_core.interpreter import ProseService
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.uploads import JobUploads, UploadRecovery


def capture_interpreter_settings(config):
    """Capture routed endpoint owners once; create one managed conversation per Job."""
    # repo-check: allow-tuple-generator -- SDK Interpreter requires a nonempty tuple of factories; captured services preserve retry state across Jobs; proof=tests/integration/provider_core/normative/test_nmrnet_runtime.py::ConfiguredRuntimeTests.test_each_job_reuses_captured_services_with_its_own_input_owners
    services = tuple(
        ProseService(
            ChatEndpointFactory(
                spec=endpoint.spec,
                trust=endpoint.trust,
                proxy_socket=endpoint.proxy_socket,
                retirement_seconds=endpoint.retirement_seconds,
                request_bytes=endpoint.request_bytes,
                response_bytes=endpoint.response_bytes,
            )
        )
        for endpoint in config.interpreter.endpoints
    )
    return InterpreterSettings(
        services,
        policy={
            "interpretation_budget_seconds": config.interpreter.timeout_seconds,
            "reject_combined_messages_and_tools_over_bytes": min(service.context_bytes for service in services),
            "end_model_visit_after_turns": 12,
            "end_model_visit_after_rejections": 3,
            "total_http_attempts_per_turn": 2,
            "connection_timeout_seconds": 10,
            "retain_history_up_to_bytes": 1024 * 1024,
            "retain_history_up_to_records": 48,
        },
        secrets=tuple(endpoint.spec.api_key for endpoint in config.interpreter.endpoints),
    )


def open_prediction(config, *, declaration_sha256):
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
    )


def new_input_preparation(config, job_ref, *, stopping, interpreter_settings, on_notice):
    """Construct one acknowledged Job's source owners without starting I/O."""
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
                failure, {"event": "source_retry", "job_ref": job_ref, "retry_seconds": seconds}
            ),
        ),
    )
    # The scientific owner gets a fresh managed conversation for this Attempt;
    # the provider-lifetime settings retain shared endpoint retry state.
    chooser = InputInterpreter(
        interpreter_settings.new_interpreter,
        secrets=interpreter_settings.diagnostic_secrets,
        on_endpoint_failure=lambda index, failure: on_notice(
            failure, {"event": "interpreter_endpoint_failed", "job_ref": job_ref, "endpoint_index": index}
        ),
    )
    settings = config.preparation
    preparation = InputPreparation(
        uploads=uploads,
        on_source_observation=lambda failure: on_notice(failure, {"event": "source_observation", "job_ref": job_ref}),
        source_api_transport=source_api_transport,
        source_store_transport=source_store_transport,
        allocate_reader=partial(GeometryClient, policy=config.service.native),
        allocate_generator=partial(SmilesClient, policy=config.service.native),
        generation_settings=settings.generation_settings,
        generation_seconds=settings.generation_seconds,
        chooser=chooser,
        max_worker_calls=settings.max_worker_calls,
        seconds=settings.seconds,
    )
    return preparation
