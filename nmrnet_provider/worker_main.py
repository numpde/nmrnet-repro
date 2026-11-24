"""Compose the shared persistent supervisor with NMRNet's fixed role child.

The deployment supplies admitted role budgets and endpoint grants. Core owns
control, lease, process and scratch lifetimes. Prediction uses provider-core's
process worker; geometry and SMILES use the NMRNet source child.
"""

from tools.container_guard import require_container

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
    for name in ("operation", "startup", "terminate", "kill", "cleanup"):
        parser.add_argument("--" + name + "-seconds", type=float, required=True)
    parser.add_argument("--io-seconds", type=float)
    for name in ("seed", "max-iterations", "embedding-seconds"):
        parser.add_argument("--" + name, type=int)
    options = parser.parse_args(arguments)
    for name in ("operation", "startup", "terminate", "kill", "cleanup"):
        require_seconds(getattr(options, name + "_seconds"))
    if options.role == "prediction":
        if options.io_seconds is not None:
            parser.error("--io-seconds belongs to reader and smiles workers; prediction uses SDK policy.")
        child = [sys.executable, "-I", "-B", "-m", "provider_core.process_worker"]
    else:
        if options.io_seconds is None:
            parser.error("Reader and smiles workers require --io-seconds.")
        require_seconds(options.io_seconds)
        child = [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "nmrnet_provider.native_child",
            options.role,
            "--io-seconds",
            str(options.io_seconds),
        ]
    generation = options.seed, options.max_iterations, options.embedding_seconds
    if options.role == "smiles":
        if any(value is None for value in generation):
            parser.error("SMILES runner requires explicit seed, max-iterations and embedding-seconds.")
        from nmrnet_provider.smiles import GenerationSettings  # noqa: PLC0415 -- Only generation owns these settings.
        from nmrnet_provider.smiles_protocol import require_generation_deadline  # noqa: PLC0415 -- Admit before spawning.

        settings = GenerationSettings(*generation)
        require_generation_deadline(settings, options.io_seconds)
        for name, value in zip(("seed", "max-iterations", "embedding-seconds"), generation, strict=True):
            child.extend(("--" + name, str(value)))
    elif any(value is not None for value in generation):
        parser.error("Generation settings belong only to the SMILES runner.")
    supervisor = ["--role", options.role, "--socket", options.socket, "--scratch", options.scratch, "--status-directory", "/run"]
    for name in ("operation", "startup", "terminate", "kill", "cleanup"):
        supervisor.extend(("--" + name + "-seconds", str(getattr(options, name + "_seconds"))))
    supervise([*supervisor, "--", *child])


if __name__ == "__main__":
    from nmrnet_provider.runtime_logging import configure_logging

    configure_logging(os.environ.get("NMRNET_LOG_LEVEL"))
    main()
