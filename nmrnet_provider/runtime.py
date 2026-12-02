"""Compose scientific resources; SDK JobService owns every API Job lifecycle."""

from provider_core.container_guard import require_container

require_container()

from provider_core.api import ProviderAPI
from provider_core.chat import ChatEndpointFactory
from provider_core.interpreter import ProseService
from provider_core.uploads import JobUploads, UploadRecovery

from nmrnet_inference.prediction_contribution import PredictionContribution, construct_prediction
from nmrnet_provider.input_preparation import InputPreparation
from nmrnet_provider.interpreter import InputInterpreter
from nmrnet_provider.geometry_client import GeometryClient
from nmrnet_provider.smiles_client import SmilesClient
from nmrnet_provider.source_call import execution_settings
from functools import partial


def capture_prose_services(config):
    """Capture each configured HTTPS interpreter binding once per provider life.

    A new Job receives its own interpreter and HTTP carrier. Only the service's
    retry timing survives, so an unavailable model does not consume successive
    Jobs' budgets before another request is allowed.
    """
    # repo-check: allow-tuple-generator -- SDK Interpreter requires a nonempty tuple of factories; captured services preserve retry state across Jobs; proof=tests/integration/provider_core/adversarial/test_nmrnet_service_prose_outage.py::NmrnetProseServiceOutageTests.test_captured_http_service_postpones_admission_and_recovers_without_rebinding
    return tuple(
        ProseService(
            ChatEndpointFactory(
                spec=settings.spec,
                trust=settings.trust,
                proxy_socket=settings.proxy_socket,
                retirement_seconds=settings.retirement_seconds,
                request_bytes=settings.request_bytes,
                response_bytes=settings.response_bytes,
            )
        )
        for settings in config.interpreter.endpoints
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


def new_input_preparation(config, job_ref, *, stopping, prose_services, on_notice):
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
            maximum_seconds=config.service.policy.retry_max_seconds,
            stopping=stopping,
            on_retry=lambda failure, seconds: on_notice(failure, {"event": "source_retry", "job_ref": job_ref, "retry_seconds": seconds}),
        ),
    )
    # The scientific owner gets a fresh Interpreter for this Attempt, but the
    # captured service bindings must not be rebuilt for each selected Job.
    if not prose_services:
        raise ValueError("NMRNet requires the captured configured prose services for this Attempt.")
    chooser = InputInterpreter(
        prose_services,
        timeout_seconds=config.interpreter.timeout_seconds,
        context_bytes=min(service.context_bytes for service in prose_services),
        # repo-check: allow-tuple-generator -- SDK Interpreter requires credentials as a tuple whose members are nonempty strings; proof=tests/integration/provider_core/normative/test_nmrnet_runtime.py::ConfiguredRuntimeTests.test_three_routes_consume_discovered_identity_and_publish_a_complete_result
        secrets=tuple(settings.spec.api_key for settings in config.interpreter.endpoints),
        on_endpoint_failure=lambda index, failure: on_notice(failure, {"event": "interpreter_endpoint_failed", "job_ref": job_ref, "endpoint_index": index}),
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
