"""Own pinned acquisition and a separate offline Uni-Core preparation container."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen

PYTHON = "docker.io/library/python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c"
UV = "ghcr.io/astral-sh/uv@sha256:440fd6477af86a2f1b38080c539f1672cd22acb1b1a47e321dba5158ab08864d"


def capture(path, destination, expected=None):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

    with os.fdopen(descriptor, "rb") as stream, destination.open("xb") as target:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Cannot capture preparation input: expected a regular file: {path=!s}.")

        checksum = hashlib.sha256()

        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
            target.write(chunk)

    if expected is not None and checksum.hexdigest() != expected:
        raise ValueError(f"Cannot use Wheelhouse: captured bytes differ from pinned SHA-256 {expected=}.")

    return checksum.hexdigest()


def admit_pin(path):
    pin = json.loads(path.read_text())

    if not isinstance(pin, dict) or set(pin) != {"name", "url", "sha256"}:
        raise ValueError("Cannot load Wheelhouse pin: expected name, url and sha256.")

    if not all(isinstance(value, str) for value in pin.values()):
        raise ValueError("Cannot load Wheelhouse pin: all fields must be strings.")

    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.pyz", pin["name"]) or not re.fullmatch(r"[0-9a-f]{64}", pin["sha256"]):
        raise ValueError("Cannot load Wheelhouse pin: require a plain .pyz filename and lowercase SHA-256.")

    url = urlsplit(pin["url"])

    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError("Cannot load Wheelhouse pin: require an HTTPS URL without credentials or a fragment.")

    return pin


def docker_command(endpoint, config):
    return [
        "docker",  # Use the Docker client selected by the owner.
        "--config",  # Isolate Docker client configuration from caller state.
        str(config),  # Use the private empty Docker client configuration.
        "--host",  # Bind every operation to the selected local endpoint.
        endpoint,  # Use the explicitly selected Unix socket.
    ]


def worker(command, image, inputs, state, result, pool, uid, action, offline):
    argv = [
        *command,  # Retain the selected endpoint and isolated client configuration.
        "run",  # Create one worker whose lifetime belongs to this operation.
        "--pull",  # Keep image acquisition outside the worker launch.
        "never",  # Require the already built immutable toolchain image.
        "--network",  # Choose acquisition egress or offline source execution explicitly.
        "bridge" if action == "acquire" else "none",  # Allow network only while acquiring inputs.
        "--read-only",  # Keep the worker root filesystem immutable.
        "--cap-drop",  # Remove ambient Linux capabilities.
        "ALL",  # Drop every optional capability.
        "--security-opt",  # Keep privilege escalation disabled.
        "no-new-privileges:true",  # Prevent child processes from acquiring additional privileges.
        "--cpus",  # Bound worker CPU consumption.
        "2",  # Allow the two CPU cores assigned to this lane.
        "--memory",  # Bound worker resident memory.
        "3g",  # Allow the Torch build environment within three GiB.
        "--pids-limit",  # Bound backend process creation.
        "128",  # Allow a bounded source build process tree.
        "--user",  # Choose the host-mapped worker identity.
        uid,  # Use the identity mapped by the selected daemon.
        "--tmpfs",  # Keep build scratch ephemeral while permitting Torch shared-library mappings.
        "/tmp:rw,exec,nosuid,nodev,size=2g",  # Allow executable scratch without set-ID or device files.
        "--mount",  # Grant one declared input, state or output location.
        f"type=bind,src={inputs},dst=/inputs,readonly",  # machine-string: Docker bind syntax requires the input path without expression labels.
        "--mount",  # Grant one declared input, state or output location.
        f"type=bind,src={state},dst=/state"  # machine-string: Docker bind syntax must carry the state path without a field label.
        + ("" if action == "acquire" else ",readonly"),  # Grant the declared path with the phase-specific access mode.
        "--mount",  # Grant one declared input, state or output location.
        f"type=bind,src={pool},dst=/pool"  # machine-string: Docker bind syntax must carry the pool path without a field label.
        + ("" if action == "acquire" else ",readonly"),  # Grant the declared path with the phase-specific access mode.
    ]

    if action == "build":
        argv.extend(
            [
                "--mount",  # Grant one declared input, state or output location.
                f"type=bind,src={result},dst=/result",  # machine-string: Docker bind syntax requires the output path without expression labels.
            ],
        )

    argv.extend(
        [
            image,  # Use the actual immutable toolchain image.
            "python3",  # Run the interpreter supplied by the pinned toolchain image.
            "-B",  # Keep bytecode caches out of captured inputs.
            "-m",  # Invoke the selected Python module through its interpreter.
            "tools.prepare_unicore",  # Run the captured preparation worker.
            action,  # Run the phase selected by the owning launcher.
        ]
    )

    if action == "build":
        argv.extend(
            [
                "--image",  # Record the actual immutable toolchain image used by this worker.
                image,  # Use the actual immutable toolchain image.
            ]
        )

        if offline:
            argv.append("--offline")

    return argv


def run(args):
    repository = Path(__file__).resolve().parent.parent
    pool = args.pool.resolve()
    output = args.output.resolve()

    if os.getuid() == 0 or os.getgid() == 0:
        raise ValueError("Uni-Core preparation requires a nonroot host caller.")

    if not args.endpoint.startswith("unix:///") or any(c.isspace() for c in args.endpoint):
        raise ValueError("Uni-Core preparation requires an explicit local Unix-socket Docker endpoint.")

    for path in (pool, output):
        if any(c in str(path) for c in ",\n\r"):
            raise ValueError("Preparation paths must not contain commas or line breaks.")

    if repository == pool or repository.is_relative_to(pool) or output == pool or output.is_relative_to(pool):
        raise ValueError("Select a pool outside the repository and a separate private output directory.")

    if not pool.is_dir():
        if args.offline:
            raise ValueError("Cannot prepare offline: the wheel pool is missing; run acquisition first.")

        pool.mkdir(parents=True)

    output.mkdir()
    inputs = output / "inputs"

    inputs.mkdir()
    state = output / "state"

    state.mkdir()
    result = output / "result"

    result.mkdir()

    # Capture every source and pin before granting any network or backend execution.
    for name in (
        "build_unicore.py",
        "prepare_unicore.py",
        "wheelhouse.py",
        "artifacts.py",
        "container_guard.py",
        "unicore_prepare.py",
    ):
        destination = inputs / "tools" / name

        destination.parent.mkdir(exist_ok=True)
        capture(repository / "tools" / name, destination)

    for name in ("unicore-build.toml", "unicore-source.json"):
        capture(repository / "requirements" / name, inputs / name)

    capture(args.tool_pin, inputs / "wheelhouse-pin.json")
    pin = admit_pin(inputs / "wheelhouse-pin.json")

    if args.tool is not None:
        capture(args.tool, inputs / "wheelhouse.pyz", pin["sha256"])
    else:
        if args.offline:
            raise ValueError("Offline preparation requires --tool pointing to the pinned local Wheelhouse bundle.")

        # This standard-library fetch writes only the private captured input; no downloaded code runs here.
        with urlopen(pin["url"], timeout=60) as response, (inputs / "wheelhouse.download").open("xb") as target:
            if urlsplit(response.geturl()).scheme != "https":
                raise ValueError("Cannot acquire Wheelhouse: the download redirected outside HTTPS.")

            while chunk := response.read(1024 * 1024):
                target.write(chunk)

        capture(inputs / "wheelhouse.download", inputs / "wheelhouse.pyz", pin["sha256"])
        (inputs / "wheelhouse.download").unlink()

    dockerfile = f"FROM {UV} AS uv\nFROM {PYTHON}\nCOPY --from=uv /uv /usr/local/bin/uv\nCOPY tools/ /opt/recipe/tools/\nWORKDIR /opt/recipe\nENV NMRNET_IN_CONTAINER=1 PYTHONDONTWRITEBYTECODE=1\n"  # machine-string: Dockerfile instructions and environment assignments must retain their exact syntax without field labels.

    (inputs / "Dockerfile").write_text(dockerfile)

    environment = {
        key: value
        for (key, value) in os.environ.items()
        if (
            not key.startswith(("DOCKER_", "COMPOSE_", "BUILDX_")) and
            (key.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"})
        )
    }

    environment["DOCKER_BUILDKIT"] = "1"

    with tempfile.TemporaryDirectory(prefix="nmrnet-unicore-client-") as temporary:
        command = docker_command(args.endpoint, Path(temporary))

        def execute(argv, **kwargs):
            return subprocess.run(argv, check=True, env=environment, **kwargs)

        options = json.loads(
            execute(
                [
                    *command,  # Retain the selected endpoint and isolated client configuration.
                    "info",  # Inspect the selected daemon before choosing its mapped identity.
                    "--format",  # Request only the structured daemon fact used here.
                    "{{json .SecurityOptions}}",  # Read security options as JSON rather than display text.
                ],
                capture_output=True,
                text=True,
            ).stdout
        )

        if not isinstance(options, list) or not all(isinstance(value, str) for value in options):
            raise ValueError("Cannot select preparation identity: Docker security options are malformed.")

        uid = (
            "0:0"
            if (
                "name=rootless"  # machine-string: Docker security options report the exact name=rootless value.
            )
            in options
            else f"{os.getuid()}:{os.getgid()}"  # machine-string: Docker --user requires numeric UID:GID without field labels.
        )

        image_file = output / "toolchain.iid"

        execute(
            [
                *command,  # Retain the selected endpoint and isolated client configuration.
                "build",  # Build the toolchain from the captured context.
                "--network",  # Choose acquisition egress or offline source execution explicitly.
                "none",  # Forbid network access during toolchain construction.
                "--pull=false",  # Require the already available pinned base images.
                "--iidfile",  # Capture the immutable toolchain image identity.
                str(image_file),  # Retain the immutable image ID returned by Docker.
                str(inputs),  # Use only the captured build context.
            ]
        )

        image = image_file.read_text().strip()

        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError("Cannot prepare Uni-Core: Docker returned an invalid immutable image ID.")

        def execute_worker(action):
            cid_file = output / (action + ".cid")
            argv = worker(command, image, inputs, state, result, pool, uid, action, args.offline)

            argv[len(command) + 1 : len(command) + 1] = [
                "--cidfile",  # Capture the exact owned container for retirement.
                str(cid_file),  # Retain the exact container ID for cleanup.
            ]

            try:
                execute(argv)
            finally:
                if cid_file.exists():
                    container = cid_file.read_text().strip()

                    if not re.fullmatch(r"[0-9a-f]{64}", container):
                        raise ValueError("Cannot retire Uni-Core worker: its owned container ID is malformed.")

                    execute(
                        [
                            *command,  # Retain the selected endpoint and isolated client configuration.
                            "rm",  # Retire the exact worker created by this operation.
                            "--force",  # Remove the owned worker even after a failed or cancelled run.
                            container,  # Remove only the container identified by this operation.
                        ]
                    )

        if not args.offline:
            execute_worker("acquire")

        execute_worker("build")

    (result / "wheel/receipt.pending.json").rename(result / "wheel/receipt.json")
    print(f"Prepared retained Uni-Core wheel and verified inputs: {result / 'wheel'=!s}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--tool-pin", type=Path, required=True)
    parser.add_argument("--tool", type=Path)
    parser.add_argument("--offline", action="store_true")
    run(parser.parse_args())


if __name__ == "__main__":
    main()
