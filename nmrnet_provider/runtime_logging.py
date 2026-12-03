"""Apply the NMRNet process verbosity through the shared SDK logging sink."""

from tools.container_guard import require_container

require_container()

from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostic_text import configure_logging as configure_sdk_logging


def reporting_settings(level):
    """Capture the existing environment policy without changing process logging."""

    if (level is not None) and (level not in ("INFO", "DEBUG", "WARNING")):
        raise ValueError("Cannot configure routine logging: choose INFO, DEBUG or WARNING.")

    return ReportingSettings.from_config(
        {
            "logging": {
                "level": "WARNING",
                "namespaces": {
                    name: ("INFO" if level is None else level)
                    for name in (
                        "nmrnet_provider",
                        "nmrnet_inference",
                        "provider_core.runner",
                    )
                },
            },
            "diagnostics": {},
        }
    )


def configure_logging(level):
    """Configure stderr once at an executable entrypoint and return its snapshot."""
    settings = reporting_settings(level)

    configure_sdk_logging(settings.logging_level_name, namespaces=settings.logging_namespaces)

    return settings
