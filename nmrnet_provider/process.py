"""Run SDK JobService around the original NMRNet scientific resource owners."""

from provider_core.container_guard import require_container

require_container()

import argparse
import asyncio
from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal

from provider_core.failure_collection import FailureCollector
from provider_core.configuration import ConfigurationSnapshot  # ruffer: ignore[ruff-E402] -- Container admission.
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostic_text import configure_logging as configure_sdk_logging
from provider_core.execution import ConditionRecovery, ObservationRecovery
from provider_core.hello_publisher import fixed_hello_retry_policy
from provider_core.job_service import HostFailurePolicy, JobOffering, JobService
from provider_core.lifetime import ProviderLifetime
from provider_core.provider_clients import ProviderClients
from provider_core.response_json import ResponseRejected, read_document
from provider_core.transport import require_unix_socket_path

from nmrnet_provider.config import (  # ruffer: ignore[ruff-E402] -- Container admission.
    ConfigurationRejected,
    ProviderConfig,
    load_provider_config,
    provider_config_from_snapshot,
    read_startup_file,
)

from nmrnet_provider.process_reports import failure_evidence
from nmrnet_provider.runtime import capture_interpreter_settings, new_input_preparation, open_prediction
from nmrnet_provider.session import NMRNetSession
from nmrnet_provider.runtime_logging import configure_logging as configure_routine_logging
from tools.artifacts import safe_member_name

# This module's logger holds no runtime policy or startup input.
# repo-check: allow-module-constant
_LOG = logging.getLogger(__name__)


def provider_clients(config: ProviderConfig) -> ProviderClients:
    """Construct API/delivery clients from the same admitted product settings."""

    return ProviderClients(
        config.api,
        config.publication,
        config.delivery.endpoint,
        delivery_exchange_seconds=config.api.http.exchange_seconds,
        delivery_retirement_seconds=config.api.http.retirement_seconds,
    )


def deployment_clients(path: Path, *, proxy_socket: str) -> ProviderClients:
    """Expose configured read-only monitoring without entering scientific owners."""

    return provider_clients(route_provider_config(load_provider_config(path), proxy_socket=proxy_socket))


def route_provider_config(config: ProviderConfig, *, proxy_socket: str | None) -> ProviderConfig:
    """Bind the shared host proxy to every HTTP role before acquiring resources.

    TOML identity still describes only its original bytes. The socket grant
    belongs to the host run's private evidence, not public scientific results.
    Core and in-code runtime users retain their explicitly absent direct route;
    the process CLI requires one shared grant and offers no direct-mode switch.
    """

    if proxy_socket is None:
        raise ConfigurationRejected("foreground HTTP roles require an explicit shared Unix proxy socket.")

    try:
        require_unix_socket_path(proxy_socket)

        return replace(
            config,
            api=replace(config.api, http=replace(config.api.http, proxy_socket=proxy_socket)),
            interpreter=replace(
                config.interpreter,
                # repo-check: allow-tuple-generator -- Capture routed endpoint membership and order while retaining the original startup settings; proof=tests/integration/provider_core/normative/test_nmrnet_process.py::test_required_process_routes_reach_every_http_role_without_changing_owner_settings
                endpoints=tuple(
                    replace(endpoint, proxy_socket=proxy_socket)
                    for endpoint in config.interpreter.endpoints
                ),
            ),
            uploads=replace(config.uploads, http=replace(config.uploads.http, proxy_socket=proxy_socket)),
        )
    except ValueError as cause:
        raise ConfigurationRejected(
            "the foreground proxy requires a valid absolute Unix socket path.",
            cause=cause
        ) from None


def _source_name(value):
    if (type(value) is not str) or value.endswith("/") or value.startswith("/"):
        raise ConfigurationRejected("declared source/member names must be canonical repository/archive-relative file paths.")

    try:
        safe_member_name(value)
    except ValueError as cause:
        raise ConfigurationRejected(
            "declared source/member path is unsafe; traversal and noncanonical paths are refused.",
            cause=cause
        ) from None


def _declared_file(value, *, minimum_size):
    if (type(value) is not dict) or (set(value) != {"size", "sha256"}):
        raise ConfigurationRejected("declared file identity requires exactly size and sha256.")

    if (type(value["size"]) is not int) or (value["size"] < minimum_size):
        raise ConfigurationRejected(f"declared file size must be an integer of at least {minimum_size} bytes.")

    return {"size": value["size"], "sha256": _declared_sha256(value["sha256"])}


def _declared_sha256(digest):
    if (type(digest) is not str) or (re.fullmatch(r"[0-9a-f]{64}", digest) is None):
        raise ConfigurationRejected("declared file/archive sha256 must contain exactly 64 lowercase hexadecimal characters.")

    return digest


def _declared_member(value, archive_hash):
    if (type(value) is not dict) or (set(value) != {"member", "size", "sha256"}):
        raise ConfigurationRejected("selected model member requires exactly member, size and sha256.")

    _source_name(value["member"])
    archive_hash = _declared_sha256(archive_hash)
    identity = _declared_file({name: value[name] for name in ("size", "sha256")}, minimum_size=1)

    return {
        "archive_sha256": archive_hash,
        "member": value["member"],
        "size": identity["size"],
        "sha256": identity["sha256"],
    }


def _declared_models(selection):
    """Project selected identities, excluding archive acquisition metadata.

    This is the public projection qualified by the native service at 3ee113a.
    The scientific owner still verifies the model bytes actually decoded.
    """

    if (type(selection) is not dict) or (set(selection) != {"dictionary", "checkpoint_archive", "elements"}):
        raise ConfigurationRejected("prediction declaration requires exactly dictionary, checkpoint_archive and elements.")

    (dictionary, archive, elements) = (selection["dictionary"], selection["checkpoint_archive"], selection["elements"])

    if (
        (type(dictionary) is not dict) or
        (not ({"archive_sha256", "member", "size", "sha256"} <= set(dictionary))) or
        (set(dictionary) - {"archive", "archive_sha256", "member", "size", "sha256"})
    ):
        raise ConfigurationRejected("dictionary requires its selected member identity; only optional archive acquisition metadata is accepted.")

    if (
        (type(archive) is not dict) or
        ("archive_sha256" not in archive) or
        (set(archive) - {"archive", "archive_sha256"})
    ):
        raise ConfigurationRejected("checkpoint_archive requires archive_sha256; only optional archive acquisition metadata is accepted.")

    if (
        (type(elements) is not dict) or
        (set(elements) != {"H", "C"}) or
        any(
            ((type(pair) is not dict) or (set(pair) != {"checkpoint", "scaler"}))
            for pair in elements.values()
        )
    ):
        raise ConfigurationRejected("prediction elements require exactly H/C with checkpoint/scaler pairs.")

    return {
        "dictionary": _declared_member(
            {
                name: dictionary[name]
                for name in ("member", "size", "sha256")
            },
            dictionary["archive_sha256"]
        ),
        "elements": {
            element: {
                role: _declared_member(elements[element][role], archive["archive_sha256"])
                for role in ("checkpoint", "scaler")
            }
            for element in ("H", "C")
        },
    }


def runtime_facts(models_path, config):
    """Retain observations of admitted inputs, never caller-authored execution claims."""
    raw = read_startup_file(models_path, maximum_bytes=65536)

    try:
        artifacts = _declared_models(read_document(raw, 65536))
    except ResponseRejected as cause:
        raise ConfigurationRejected("prediction declaration is not strict JSON.", cause=cause) from None

    return (
        {
            "startup_configuration_sha256": config.source_sha256,
            "prediction_declaration_sha256": hashlib.sha256(raw).hexdigest(),
        },
        artifacts,
    )


async def run_provider(
    config: ProviderConfig,
    *,
    prediction,
    execution_identity,
    selected_artifacts,
    reporting: ReportingSettings,
    load_reporting: Callable[[], ReportingSettings],
) -> None:
    """Retain the resident model until SDK Attempts and their input scopes settle."""
    stopping = asyncio.Event()
    science_stopping = asyncio.Event()

    clients = provider_clients(config)

    interpreter_settings = capture_interpreter_settings(config)
    secrets = interpreter_settings.diagnostic_secrets

    def notice(failure, facts, *, reporting: ReportingSettings) -> None:
        _LOG.warning(
            "Input observation: %s",
            json.dumps(
                {
                    "facts": facts,
                    "failure": failure_evidence(failure, secrets=secrets, reporting=reporting),
                },
                ensure_ascii=True,
            ),
        )

    lifetime = ProviderLifetime(config.lifecycle.lifetime_root)
    service = None
    failures = FailureCollector(message="NMRNet service and independent resource retirement failures")
    loop = asyncio.get_running_loop()

    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stopping.set)

    try:
        with failures.capture():
            lifetime.open()
            await prediction.start()

            if not stopping.is_set():

                def new_session() -> NMRNetSession:
                    attempt_reporting = load_reporting()

                    return NMRNetSession(
                        prediction=prediction,
                        execution_identity=execution_identity,
                        selected_artifacts=selected_artifacts,
                        reporting=attempt_reporting,
                        diagnostic_secrets=secrets,
                        new_input_preparation=partial(
                            new_input_preparation,
                            config,
                            stopping=science_stopping,
                            interpreter_settings=interpreter_settings,
                            on_notice=partial(notice, reporting=attempt_reporting),
                            reporting=attempt_reporting,
                        ),
                    )

                service = JobService(
                    provider_ref=config.publication.provider_ref,
                    offerings=(
                        JobOffering(
                            announcement=config.service.offering,
                            host=prediction.host,
                            consumer_id=config.lifecycle.scope.consumer_id,
                            generation=config.lifecycle.scope.generation_id,
                            new_session=new_session,
                            maximum_terminal_bytes=config.admission.maximum_terminal_bytes,
                        ),
                    ),
                    host_failure_policy=HostFailurePolicy.STOP,
                    limits=config.admission.limits,
                    maximum_preparations=config.admission.maximum_preparations,
                    display_name=config.service.display_name,
                    description=config.service.description,
                    policy=config.service.policy,
                    new_api=clients.new_api,
                    new_delivery=clients.new_delivery,
                    stopping=stopping,
                    execution_stopping=science_stopping,
                    allowed_job_states=frozenset({"open"}),
                    delivery_retry_initial_seconds=config.service.policy.feed_seconds,
                    delivery_retry_max_seconds=config.service.retry_max_seconds,
                    observation_recovery=ObservationRecovery(
                        gap_seconds=config.service.recovery_seconds,
                        backoff_max_seconds=config.service.retry_max_seconds,
                        on_retry=JobService.retry_notice,
                        on_recovered=JobService.recovery_notice,
                    ),
                    condition_recovery=ConditionRecovery(
                        window_seconds=config.service.recovery_seconds,
                        backoff_max_seconds=config.service.retry_max_seconds,
                        on_retry=JobService.retry_notice,
                        on_recovered=JobService.recovery_notice,
                    ),
                    new_hello_retry_policy=partial(
                        fixed_hello_retry_policy,
                        retry_seconds=config.service.retry_max_seconds
                    ),
                    on_hello_accepted=None,
                    pre_start_delay_seconds=lambda: min(
                        service.retry_seconds
                        for service in interpreter_settings.services
                    ),
                    diagnostic_secrets=secrets,
                    reporting=reporting,
                )

                await service.serve()
    finally:
        stopping.set()

        with failures.capture():
            if (service is not None) and (not service.shutdown_ready):
                raise RuntimeError("SDK service shutdown is unconfirmed; preserve existing workers and control volumes and inspect protected causes before replacement")

            # ProcessCall joins its original startup/invocation/retirement owners.
            # A failed close skips explicit lifetime release. Hard failure exits
            # nonzero; the operator must not replace the retained workers.
            await prediction.close()

            lifetime.close()

        for number in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(number)

    failures.raise_if_any()


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)

    parser.add_argument("--proxy-socket", required=True)

    parser.add_argument("--check-config", action="store_true")
    options = parser.parse_args(arguments)
    reporting = ReportingSettings.emergency()
    load_reporting = partial(ReportingSettings.load, options.config)
    secrets = ()

    try:
        startup_configuration = ConfigurationSnapshot.load(options.config)
        reporting = ReportingSettings.from_config(startup_configuration.document)
        routine_level = os.environ.get("NMRNET_LOG_LEVEL")

        if routine_level is None:
            configure_sdk_logging(reporting.logging_level_name, namespaces=reporting.logging_namespaces)
        else:
            configure_routine_logging(routine_level)

        config = route_provider_config(
            provider_config_from_snapshot(
                startup_configuration,
                read_material_file=read_startup_file,
                read_api_file=read_startup_file,
            ),
            proxy_socket=options.proxy_socket,
        )

        # repo-check: allow-tuple-generator -- Keep the admitted keys available if any later startup phase fails; proof=tests/integration/provider_core/adversarial/test_nmrnet_process.py::test_bad_selected_model_identity_refuses_before_native_or_api_work
        secrets = tuple(endpoint.spec.api_key for endpoint in config.interpreter.endpoints)

        (execution, artifacts) = runtime_facts(options.models, config)

        ProviderLifetime(config.lifecycle.lifetime_root)

        prediction = open_prediction(
            config,
            declaration_sha256=execution["prediction_declaration_sha256"],
            reporting=reporting
        )

        if not options.check_config:
            asyncio.run(
                run_provider(
                    config,
                    prediction=prediction,
                    execution_identity=execution,
                    selected_artifacts=artifacts,
                    reporting=reporting,
                    load_reporting=load_reporting,
                )
            )
    except BaseException as cause:  # ruffer: ignore[ruff-BLE001] -- CLI boundary emits redacted failure evidence.
        _LOG.error(
            "NMRNet stopped: %s",
            json.dumps(failure_evidence(cause, secrets=secrets, reporting=reporting), ensure_ascii=True),
        )

        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
