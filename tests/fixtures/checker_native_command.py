#!/usr/bin/env python3
"""Native-command observations and faults for checker launcher tests."""

from provider_core.container_guard import require_container

require_container()

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main():
    arguments = sys.argv[1:]
    state = Path(os.environ["CHECKER_FIXTURE_STATE"])
    command = Path(sys.argv[0]).name

    if command == "bash":
        if (len(arguments) >= 2) and (arguments[0] in {"-c", "-eu"}):
            program = arguments[1] if arguments[0] == "-c" else arguments[2]

            if 'printf "Checker image recorded: %s\\n" "$1"' in program:
                (state / "report.json").write_text(json.dumps({"pid": os.getpid(), "anchor": os.getpgrp()}))

            if "Cannot confirm checker Docker client configuration removal; attempted path" in program:
                (state / "cleanup-report.json").write_text(json.dumps({"pid": os.getpid(), "anchor": os.getpgrp()}))

                if "CHECKER_FIXTURE_REPORT_STATUS" in os.environ:
                    source = (state.parent / "tools/checker.sh").read_text()
                    start = "if inference_native 'checker cleanup reporting' untimed stdio bash -eu -c '"
                    end = '\' bash "$inference_diagnostic"'

                    if (source.count(start) != 1) or (source.count(end) != 1):
                        raise SystemExit(97)

                    expected = source.split(start, 1)[1].split(end, 1)[0]

                    if (arguments[:2] == ["-eu", "-c"]) and (program == expected):
                        raise SystemExit(int(os.environ["CHECKER_FIXTURE_REPORT_STATUS"]))

        os.execv("/bin/bash", ["bash", *arguments])

    if command == "rm":
        target = Path(arguments[-1])

        if (
            (os.environ.get("CHECKER_FIXTURE_CHECK_RETIREMENT") == "1") and
            target.name.startswith(
                "nmrnet-docker-client."
            )
        ):
            client = int((state / "client-ready").read_text())
            stopped = not Path("/proc", str(client)).exists()

            with (state / "retirement-order.jsonl").open("a") as stream:
                stream.write(json.dumps({"target": str(target), "client_stopped": stopped}) + "\n")

            if not stopped:
                raise SystemExit("Checker cleanup started before the original native client stopped")

        with (state / "native-cleanup.jsonl").open("a") as stream:
            stream.write(json.dumps(arguments) + "\n")

        if target.name.startswith("nmrnet-docker-client.") and os.environ.get("CHECKER_FIXTURE_HOLD_REMOVAL"):
            (state / "removal-ready").write_text(str(target))

            while not (state / "removal-release").exists():
                time.sleep(0.01)

        if target.name.startswith("nmrnet-docker-client.") and os.environ.get("CHECKER_FIXTURE_CLIENT_CLEANUP_FAIL"):
            if os.environ["CHECKER_FIXTURE_CLIENT_CLEANUP_FAIL"] == "delete":
                subprocess.run(["/bin/rm", *arguments], check=True)

            raise SystemExit(41)

        os.execv("/bin/rm", ["/bin/rm", *arguments])

    if command == "mv":
        if (Path(arguments[-1]).name == "status.ready") and os.environ.get("CHECKER_FIXTURE_READY_FAIL"):
            count_path = state / "ready-count"

            # silent-defaults: allow-contract -- This fault-scenario counter starts at the first intercepted ready publication attempt; the inspection case requires exactly four publication attempts and the fourth-attempt fault before any next owner; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_unknown_inspection_startup_retains_all_paths_without_next_owner
            count = int(count_path.read_text()) + 1 if count_path.exists() else 1

            count_path.write_text(str(count))

            if (os.environ["CHECKER_FIXTURE_READY_FAIL"] == "1") or (count == 4):
                with (state / "ready-fault").open("a") as stream:
                    stream.write("ready-failure\n")

                raise SystemExit(47)

        os.execv("/bin/mv", ["/bin/mv", *arguments])

    raise SystemExit(97)


if __name__ == "__main__":
    main()
