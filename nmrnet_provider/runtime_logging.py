"""Apply the NMRNet process verbosity through the shared SDK logging sink."""

from provider_core.container_guard import require_container

require_container()

from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostic_text import configure_logging as configure_sdk_logging


def reporting_settings(level_name: str | None) -> ReportingSettings:
    """Capture executable verbosity; Attempt diagnostics use their selected TOML."""

    if not ((level_name is None) or (level_name in ("INFO", "DEBUG", "WARNING"))):
        raise ValueError("Cannot configure routine logging: choose INFO, DEBUG or WARNING.")

    application_level = "INFO" if level_name is None else level_name

    return ReportingSettings(
        logging_level_name="WARNING",
        logging_namespaces=(
            ("nmrnet_provider", application_level),
            ("nmrnet_inference", application_level),
            ("provider_core.runner", application_level),
        ),
    )


def configure_logging(level_name: str | None) -> ReportingSettings:
    """Configure stderr once at an executable entrypoint and return its snapshot."""
    routine_reporting = reporting_settings(level_name)

    configure_sdk_logging(routine_reporting.logging_level_name, namespaces=routine_reporting.logging_namespaces)

    return routine_reporting
