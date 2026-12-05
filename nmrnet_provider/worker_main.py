"""Compose the shared persistent supervisor with NMRNet's fixed role child.

The deployment supplies admitted role budgets and endpoint grants. Core owns
control, lease, process and scratch lifetimes. Prediction uses provider-core's
process worker, as do the source reader and conformer generator.
"""

from provider_core.container_guard import require_container

require_container()

import argparse
import os
import sys

from nmrnet_provider.worker_protocol import require_seconds
from provider_core.runner import main as supervise


def main(arguments=None):
    parser = argparse.ArgumentParser(description="Run one admitted persistent native role.")

    parser.add_argument("role", choices=("prediction", "reader", "smiles"))

    for name in ("socket", "scratch"):
        parser.add_argument("--" + name, required=True)

    parser.add_argument("--operation-seconds", type=float)

    for name in ("startup", "terminate", "kill", "cleanup"):
        parser.add_argument("--" + name + "-seconds", type=float, required=True)

    parser.add_argument("--check-config", action="store_true")
    options = parser.parse_args(arguments)

    if options.role == "prediction":
        if options.operation_seconds is not None:
            parser.error("Prediction uses its owner-session lifetime; do not supply --operation-seconds.")
    elif options.operation_seconds is None:
        parser.error("Source readers and conformer generators require --operation-seconds.")
    else:
        require_seconds(options.operation_seconds)

    for name in ("startup", "terminate", "kill", "cleanup"):
        require_seconds(getattr(options, name + "_seconds"))

    if options.check_config:
        # Compile the installed role's real SDK contract without creating a
        # worker, loading a model, opening a lease or contacting the supervisor.
        from provider_core.scientific import HostedContribution

        if options.role == "prediction":
            from nmrnet_inference.prediction_contribution import PredictionContribution, construct_prediction

            (contribution, constructor) = (PredictionContribution, construct_prediction)
        else:
            from nmrnet_provider.source_contribution import (
                GeometryContribution,
                SmilesContribution,
                construct_geometry,
                construct_smiles,
            )

            (contribution, constructor) = (
                (GeometryContribution, construct_geometry)
                if options.role == "reader"
                else (SmilesContribution, construct_smiles)
            )

        HostedContribution(
            contribution=None,
            host=options.role,
            allocation_name="configuration",
            requirements=frozenset(),
            contribution_type=contribution,
            constructor=constructor,
        )

        return

    child = [sys.executable, "-I", "-B", "-m", "provider_core.process_worker"]

    supervisor = [
        "--role",
        options.role,
        "--socket",
        options.socket,
        "--scratch",
        options.scratch,
        "--status-directory",
        "/run",
    ]

    if options.role == "prediction":
        supervisor.append("--owner-session-lifetime")
    else:
        supervisor.extend(("--operation-seconds", str(options.operation_seconds)))

    for name in ("startup", "terminate", "kill", "cleanup"):
        supervisor.extend(("--" + name + "-seconds", str(getattr(options, name + "_seconds"))))

    supervise([*supervisor, "--", *child])


if __name__ == "__main__":
    from nmrnet_provider.runtime_logging import configure_logging

    configure_logging(os.environ.get("NMRNET_LOG_LEVEL"))
    main()
