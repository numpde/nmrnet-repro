"""Bind native-reader tests to the released SDK supervisor and call owner."""

import sys
from contextlib import asynccontextmanager

from tests.fakes.runner import RunningSupervisor


@asynccontextmanager
async def native_call(client, *, role, bootstrap):
    runner = RunningSupervisor(role=role, worker_argv=(sys.executable, "-c", bootstrap))
    try:
        client.runner = {
            **client.runner,
            "socket": str(runner.socket_path),
            "lease_file": str(runner.endpoint / ".owner-session.lock"),
        }
        try:
            yield client
        finally:
            await client.retire()
            if client.call is not None and not client.call.host.retired:
                raise AssertionError("Native source call did not confirm SDK retirement")
            if list(runner.scratch.iterdir()):
                raise AssertionError("Retired native source call retained scratch files")
            if "rdkit" in sys.modules or "torch" in sys.modules:
                raise AssertionError("The source controller imported a scientific runtime")
    finally:
        runner.close()
