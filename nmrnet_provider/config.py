"""Load one explicit startup configuration before acquiring runtime resources.

Ports SECS 7356c354368f2355d3ab5cef00cf48c67cea9c2c,
src/secs_inference/provider/config.py:113-165 and main.py:111-151; constructs
existing policy objects as NMRPeak 1697dc84dd1d76ae25b04efc8183fd80614000e5,
nmrpeak_provider/provider_config.py:91-225 does. Differences are deliberate:
explicit secret ownership, private path/error evidence, looped descriptor reads,
retained close failures and CA materialization from the admitted bytes.
No HTTP, worker or journal is acquired here. Service settings take effect after
restart; each Attempt separately captures reporting from the selected TOML.
"""

from provider_core.container_guard import require_container

require_container()

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from nmrnet_provider.input_preparation import WorkLimits, require_preparation_settings

from provider_core.api_config import (
    ApiConfigurationRejected,
    ApiPublicationMaterial,
    ApiSettings,
    HttpsSettings,
    api_settings_with_material,
    https_settings,
)

from provider_core.attempt_record import RecoveryScope
from provider_core.chat import ChatEndpointFactory
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.configuration import ConfigurationSnapshot
from provider_core.service_admission import ServiceAdmissionSettings

from provider_core.interpreter_settings import (
    InterpreterSettings,
    capture_interpreter_endpoint,
    read_interpreter_endpoints,
)

from provider_core.job_service import JobServicePolicy
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering
from provider_core.startup_file import StartupFileRejected
from provider_core.startup_file import read_startup_file as core_read_startup_file
from provider_core.tools import require_positive_number
from provider_core.uploads import UploadLimits, require_store_origin

if TYPE_CHECKING:
    from nmrnet_provider.source_call import NativePolicy

# The scientific offering is code-owned, as in SECS main.py:48-59. G01 uses this
# API kind for forward prediction: Magnet 600968a5fad8ad0118ea4f42cd7fc1fbfde54aaf,
# models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/identity.py.
# repo-check: allow-module-constant
ANALYSIS_KIND_REF = "peaks_from_mol"


class ConfigurationRejected(ValueError):
    """Safe startup explanation; original file/parser evidence remains private."""

    # silent-defaults: allow-contract -- Metadata refusal can precede a native error; the empty tuple records no independent close failure.
    def __init__(self, message, *, cause=None, cleanup_failures=()):
        super().__init__(f"Cannot configure NMRNet provider: {message}")
        self.cause = cause
        self.cleanup_failures = tuple(cleanup_failures)


@dataclass(frozen=True, slots=True, repr=False)
class InterpreterConfig:
    endpoints: tuple[ChatEndpointFactory, ...]
    policy: Mapping[str, int | float]


@dataclass(frozen=True, slots=True, repr=False)
class UploadSettings:
    store_origin: str
    http: HttpsSettings
    limits: UploadLimits
    recovery_attempts: int

    def __post_init__(self):
        if type(self.recovery_attempts) is not int:
            raise ConfigurationRejected(f"{type(self.recovery_attempts)=} must be int for uploads.recovery_attempts.")

        if self.recovery_attempts <= 0:
            raise ConfigurationRejected(f"{self.recovery_attempts=} must be positive.")


@dataclass(frozen=True, slots=True, repr=False)
class PreparationSettings:
    work_limits: WorkLimits
    max_worker_calls: int
    seconds: float
    max_upload_members: int
    max_upload_listing_bytes: int

    def __post_init__(self):
        require_preparation_settings(
            max_worker_calls=self.max_worker_calls,
            seconds=self.seconds,
        )

        limits = self.work_limits
        (_, worker_seconds) = limits.generation_budget(limits.max_geometries)

        if worker_seconds > self.seconds:
            raise ValueError(f"{worker_seconds=} for the largest batch exceeds preparation.seconds={self.seconds}.")

        for limit_name in ('max_upload_members', 'max_upload_listing_bytes'):
            configured_limit = getattr(self, limit_name)

            if (type(configured_limit) is not int) or (configured_limit <= 0):
                raise ConfigurationRejected(f'Cannot configure preparation: {limit_name=} requires a positive integer.')


@dataclass(frozen=True, slots=True, repr=False)
class LifecycleSettings:
    scope: RecoveryScope
    lifetime_root: Path


@dataclass(frozen=True, slots=True, repr=False)
class DeliverySettings:
    endpoint: DeliveryEndpoint


@dataclass(frozen=True, slots=True, repr=False)
class ServiceSettings:
    display_name: str
    description: str
    offering: AnalysisOffering
    policy: JobServicePolicy
    recovery_seconds: float
    retry_max_seconds: float
    native: "NativePolicy"


@dataclass(frozen=True, slots=True, repr=False)
class ProviderConfig:
    api: ApiSettings
    publication: ApiPublicationMaterial
    interpreter: InterpreterConfig
    uploads: UploadSettings
    preparation: PreparationSettings
    lifecycle: LifecycleSettings
    delivery: DeliverySettings
    service: ServiceSettings
    source_sha256: str
    admission: ServiceAdmissionSettings


def load_provider_config(path: Path) -> ProviderConfig:
    """Read admitted startup files once; never discover credentials or endpoints."""

    return _read_provider_config(path, read_startup_file, read_api_file=read_startup_file)


def _read_provider_config(
    path: Path,
    read_file: Callable[..., bytes],
    *,
    read_api_file: Callable[..., bytes],
) -> ProviderConfig:
    """Use the same admission path for runtime and exact-byte offline capture."""

    try:
        configuration_snapshot = ConfigurationSnapshot.load(path, read_file=read_file)
    except ConfigurationRejected:
        raise
    except (UnicodeError, ValueError) as cause:
        raise ConfigurationRejected("configuration must be UTF-8 TOML within 65536 bytes.", cause=cause) from None

    return provider_config_from_snapshot(
        configuration_snapshot,
        read_material_file=read_file,
        read_api_file=read_api_file
    )


def provider_config_from_snapshot(
    configuration_snapshot: ConfigurationSnapshot,
    *,
    read_material_file: Callable[..., bytes],
    read_api_file: Callable[..., bytes],
) -> ProviderConfig:
    """Admit provider settings and material from the already-captured root TOML."""

    document = _configuration_document(configuration_snapshot)
    digest = hashlib.sha256(configuration_snapshot.revision_bytes)

    # Only known owner messages may cross this disclosure boundary. Raw TOML,
    # filesystem and SSL errors remain private causes instead of public text.
    try:
        (api, provider_ref, publication) = _api(document["api"], read_api_file)

        preparation = _preparation(document["preparation"])

        return ProviderConfig(
            api,
            publication,
            _interpreter(document["interpreter"], read_material_file, digest),
            _uploads(document["uploads"], read_material_file),
            preparation,
            _lifecycle(document["lifecycle"], api.identity.origin, provider_ref),
            _delivery(document["delivery"], api.identity.origin, provider_ref),
            _service(document["service"], document["execution"], preparation.work_limits),
            digest.hexdigest(),
            ServiceAdmissionSettings.from_config(document["service"]),
        )
    except ConfigurationRejected:
        raise
    except OverflowError as cause:
        raise ConfigurationRejected(
            "configured time limits must fit the runtime's finite seconds representation.",
            cause=cause
        ) from None
    except (TypeError, ValueError) as cause:
        raise ConfigurationRejected(str(cause), cause=cause) from None


def _configuration_document(configuration_snapshot: ConfigurationSnapshot) -> dict[str, object]:
    """Decode the one existing configuration envelope for every explicit purpose."""
    document = configuration_snapshot.document

    _fields(
        document,
        {
            "api",
            "interpreter",
            "uploads",
            "preparation",
            "lifecycle",
            "delivery",
            "service",
            "execution",
            "logging",
            "diagnostics",
        },
        "configuration",
    )

    try:
        ReportingSettings.from_config(document)
    except (KeyError, TypeError, ValueError) as cause:
        raise ConfigurationRejected(
            "reporting requires valid SDK logging levels and diagnostic category lists.",
            cause=cause
        ) from None

    return document


# silent-defaults: allow-contract -- Closed tables admit no optional keys unless this schema owner supplies them.
def _fields(document, required, label, optional=frozenset()):
    if (type(document) is not dict) or (not (required <= document.keys())) or (document.keys() - required - optional):
        raise ConfigurationRejected(f"{label} must contain exactly its documented fields.")


def _path(value, label):
    if not isinstance(value, (str, Path)) or not str(value) or ("\x00" in str(value)) or not Path(value).is_absolute():
        raise ConfigurationRejected(f"{label} requires an explicit absolute container path.")

    return Path(value)


# silent-defaults: allow-contract -- The shared API reader protocol omits secret for public CA inputs; callers mark credentials secret=True to require private caller-owned files.
def read_startup_file(path, *, maximum_bytes, secret=False):
    """Keep NMRNet's startup context around the shared descriptor admission."""

    try:
        return core_read_startup_file(path, maximum_bytes=maximum_bytes, secret=secret)
    except StartupFileRejected as failure:
        raise ConfigurationRejected("startup file admission failed.", cause=failure) from None


def _https(table, label, read_file):
    try:
        return https_settings(table, label, read_file)
    except ApiConfigurationRejected as failure:
        raise ConfigurationRejected(str(failure), cause=failure.cause) from None


def _api(table, read_file):
    try:
        return api_settings_with_material(table, read_file)
    except ConfigurationRejected:
        raise
    except (TypeError, ValueError) as failure:
        raise ConfigurationRejected("API identity or trust settings were refused.", cause=failure) from None


def _interpreter(table, read_file, digest):
    _fields(table, {"directory", "policy", "transport"}, "interpreter")
    directory = _path(table["directory"], "Interpreter directory")

    for table_name in ("policy", "transport"):
        if type(table[table_name]) is not dict:
            raise ConfigurationRejected(f"Interpreter {table_name=} must be a TOML table.")

    def read_definition(path, *, maximum_bytes):
        raw = read_file(path, maximum_bytes=maximum_bytes)
        name = path.name.encode("utf-8")

        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)

        return raw

    try:
        definitions = read_interpreter_endpoints(directory, read_definition=read_definition)
    except ConfigurationRejected:
        raise
    except (OSError, TypeError, ValueError) as cause:
        # Parser and filesystem evidence can contain private paths or input text.
        raise ConfigurationRejected("interpreter endpoint definitions were refused.", cause=cause) from None

    endpoints = []

    try:
        for definition in definitions:
            _fields(
                definition,
                {"configuration_id", "url", "model", "key_file"},
                "interpreter endpoint",
                {"ca_file", "reasoning_effort"},
            )

            endpoints.append(
                capture_interpreter_endpoint(definition, transport=table["transport"], read_material=read_file)
            )

        # SDK admission keeps policy semantics at their owner without reopening
        # captured endpoint material. Proxy binding happens later at process startup.
        InterpreterSettings(endpoints, policy=table["policy"], secrets=())

        for factory in endpoints:
            factory(
                exchange_seconds=table["policy"]["interpretation_budget_seconds"],
                connect_seconds=table["policy"]["connection_timeout_seconds"],
            )
    except ConfigurationRejected:
        raise
    except (TypeError, ValueError) as cause:
        raise ConfigurationRejected("interpreter settings were refused.", cause=cause) from None

    return InterpreterConfig(tuple(endpoints), MappingProxyType(dict(table["policy"])))


def _uploads(table, read_file):
    _fields(
        table,
        {
            "store_origin",
            "per_source_bytes",
            "total_bytes",
            "requests",
            "recovery_attempts",
            "seconds",
            "exchange_seconds",
            "retirement_seconds",
        },
        "Uploads",
        {"ca_file"},
    )

    return UploadSettings(
        require_store_origin(table["store_origin"]),
        _https(table, "Uploads", read_file),
        UploadLimits(table["per_source_bytes"], table["total_bytes"], table["requests"], table["seconds"]),
        table["recovery_attempts"],
    )


def _preparation(table):
    _fields(
        table,
        {
            "seed",
            "max_iterations",
            "max_geometries",
            "max_atoms",
            "seconds_per_conformer",
            "worker_overhead_seconds",
            "max_worker_calls",
            "seconds",
            "max_upload_members",
            "max_upload_listing_bytes",
        },
        "preparation",
    )

    return PreparationSettings(
        WorkLimits(
            max_geometries=table["max_geometries"],
            max_atoms=table["max_atoms"],
            seconds_per_conformer=table["seconds_per_conformer"],
            worker_overhead_seconds=table["worker_overhead_seconds"],
            seed=table["seed"],
            max_iterations=table["max_iterations"],
        ),
        table["max_worker_calls"],
        table["seconds"],
        table["max_upload_members"],
        table["max_upload_listing_bytes"],
    )


def _lifecycle(table, api_origin, provider_ref):
    _fields(
        table,
        {"consumer_id", "generation_id", "lifetime_root"},
        "lifecycle",
    )

    return LifecycleSettings(
        RecoveryScope(api_origin, provider_ref, table["consumer_id"], table["generation_id"]),
        _path(table["lifetime_root"], "Provider lifetime directory"),
    )


def _delivery(table, api_origin, provider_ref):
    _fields(table, {"socket_path", "socket_group_id"}, "delivery")

    return DeliverySettings(
        DeliveryEndpoint(
            api_origin,
            provider_ref,
            _path(table["socket_path"], "Delivery socket"),
            socket_group_id=table["socket_group_id"],
        )
    )


def _service(table, execution, work_limits):
    from nmrnet_provider.source_call import NativePolicy
    from provider_core.adapters.nmr.v1.hello import hello_body

    _fields(execution, {"host"}, "execution")
    _fields(execution["host"], {"control_exchange_seconds"}, "execution.host")

    _fields(
        table,
        {
            "display_name",
            "description",
            "policy",
            "allocation_seconds",
            "prediction_seconds",
            "source_seconds",
            "limits",
            "maximum_preparations",
            "maximum_terminal_bytes",
        },
        "service",
    )

    try:
        description = (Path(__file__).with_name("about") / "hello.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as cause:
        raise ConfigurationRejected("cannot read the packaged offering description as UTF-8.", cause=cause) from None

    description = description.format(max_geometries=work_limits.max_geometries, max_atoms=work_limits.max_atoms)
    offering = AnalysisOffering(ANALYSIS_KIND_REF, description)

    hello_body(display_name=table["display_name"], description=table["description"], analysis_offerings=(offering,))

    _fields(
        table["policy"],
        {
            "feed_seconds",
            "hello_seconds",
            "observation_seconds",
            "recovery_seconds",
            "retry_max_seconds",
            "settle_seconds",
            "start_window_seconds",
            "start_maximum_replays",
            "discovery_page_size",
        },
        "service.policy",
    )

    policy = dict(table["policy"])
    recovery_seconds = policy.pop("recovery_seconds")

    require_positive_number(recovery_seconds)
    retry_max_seconds = policy.pop("retry_max_seconds")
    policy["drain_retry_seconds"] = retry_max_seconds

    return ServiceSettings(
        table["display_name"],
        table["description"],
        offering,
        JobServicePolicy(**policy),
        recovery_seconds,
        retry_max_seconds,
        NativePolicy(
            table["allocation_seconds"],
            table["prediction_seconds"],
            table["source_seconds"],
            execution["host"]["control_exchange_seconds"],
        ),
    )
