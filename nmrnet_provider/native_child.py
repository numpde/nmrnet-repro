"""Run one scientific operation on the descriptor supplied by its supervisor.

This child serves the geometry and SMILES source roles. Prediction runs directly
through provider-core's process worker. Resource snapshots describe the persistent
cgroup, not this operation's individual peak, and go only to bounded Docker logs.
"""

from tools.container_guard import require_container

require_container()

import argparse
import json
import logging
import os
import socket

from nmrnet_provider.worker_protocol import require_seconds
from tools.container_resources import cgroup_snapshot

# Retain this process's named logger handle; logging configuration owns its levels and handlers.
# repo-check: allow-module-constant
LOGGER = logging.getLogger("nmrnet_provider.native_child")


def _source(options, connection):
    if options.role == "reader":
        from nmrnet_provider.geometry_worker import serve_geometry_connection  # noqa: PLC0415 -- Keep native imports role-local.

        serve_geometry_connection(connection, allocation=options.operation, io_seconds=options.io_seconds)
    else:
        from nmrnet_provider.smiles import GenerationSettings  # noqa: PLC0415 -- Generation settings belong to this role.
        from nmrnet_provider.smiles_protocol import (  # noqa: PLC0415 -- Admit before scientific dispatch.
            require_generation_deadline,
        )
        from nmrnet_provider.smiles_worker import serve_smiles_connection  # noqa: PLC0415 -- Prediction never imports RDKit.

        settings = GenerationSettings(options.seed, options.max_iterations, options.embedding_seconds)
        require_generation_deadline(settings, options.io_seconds)
        serve_smiles_connection(connection, allocation=options.operation, settings=settings, io_seconds=options.io_seconds)


def main(arguments=None):
    parser = argparse.ArgumentParser(description="Serve one inherited scientific channel; use the admitted runner.")
    parser.add_argument("role", choices=("reader", "smiles"))
    parser.add_argument("--session-fd", type=int, required=True)
    parser.add_argument("--lease-fd", type=int, required=True)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--io-seconds", type=float, required=True)
    for name in ("seed", "max-iterations", "embedding-seconds"):
        parser.add_argument("--" + name, type=int)
    options = parser.parse_args(arguments)
    require_seconds(options.io_seconds)
    generation = options.seed, options.max_iterations, options.embedding_seconds
    if options.role == "smiles" and any(value is None for value in generation):
        parser.error("SMILES child requires explicit seed, max-iterations and embedding-seconds.")
    if options.role != "smiles" and any(value is not None for value in generation):
        parser.error("Generation settings belong only to the SMILES child.")
    # The supervisor admits and passes the raw lease FD. Keep it open until
    # process exit; repeating mode/type checks here would not prove its lock.
    with socket.socket(fileno=options.session_fd) as connection:
        if connection.family != socket.AF_UNIX or connection.type != socket.SOCK_STREAM:
            raise ValueError("Native child requires its inherited Unix scientific stream.")
        try:
            _source(options, connection)
        finally:
            # A failed observation must not replace the original scientific cause.
            try:
                LOGGER.info(
                    "event=native_cgroup_observation operation=%s scope=persistent_container_cumulative facts=%s",
                    options.operation,
                    json.dumps(cgroup_snapshot(), sort_keys=True),
                )
            except Exception:
                LOGGER.exception("Cannot observe native cumulative cgroup resources.")


if __name__ == "__main__":
    from nmrnet_provider.runtime_logging import configure_logging

    configure_logging(os.environ.get("NMRNET_LOG_LEVEL"))
    main()
