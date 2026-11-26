"""Own pinned acquisition and a separate offline Uni-Core preparation container."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import shutil
import signal
from contextlib import contextmanager
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen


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
        "create",  # Capture the owned container identity before executing package code.
        "--pull",  # Keep image acquisition outside the worker launch.
        "never",  # Require the already built immutable toolchain image.
        "--network",  # Choose acquisition egress or offline source execution explicitly.
        "bridge" if action == "acquire" else "none",  # Allow network only while acquiring inputs.
        "--read-only",  # Keep the worker root filesystem immutable.
        "--env",  # Admit the guarded worker only inside this actual container.
        "NMRNET_IN_CONTAINER=1",  # machine-string: Docker --env requires the exact repository admission assignment.
        "--env",  # Keep bytecode out of the captured recipe tree.
        "PYTHONDONTWRITEBYTECODE=1",  # machine-string: Docker --env requires the exact Python bytecode-control assignment.
        "--workdir",  # Import only the captured read-only recipe modules.
        "/inputs",  # The captured snapshot owns the tools package.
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


class WorkerRetirementError(BaseExceptionGroup):
    """Retain the operation's inputs when its exact worker cannot be retired."""


@contextmanager
def handle_termination():
    """Route SIGTERM through the operation's ordinary cleanup path."""

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, terminate)

    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def preparation_stage(parent):
    """Retire scratch unless a worker may still depend on its mounted inputs."""
    parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="nmrnet-unicore-", dir=parent))

    try:
        yield stage
    except WorkerRetirementError as error:
        error.add_note(f"Preparation staging retained for worker recovery: {stage=!s}")
        raise
    except BaseException as error:
        try:
            shutil.rmtree(stage)
        except BaseException as cleanup_error:
            raise BaseExceptionGroup("Preparation failed and its staging could not be removed.", [error, cleanup_error]) from None

        raise
    else:
        shutil.rmtree(stage)


def execute_worker(execute, command, argv, cid_file, name):
    """Start only an identified worker and preserve both execution and retirement failures."""
    create = list(argv)

    create[len(command) + 1 : len(command) + 1] = [
        "--cidfile",  # Record the exact owned container before starting it.
        str(cid_file),  # The worker has no writable mount of this file.
        "--name",  # Leave a deterministic recovery identity if creation loses its reply.
        name,  # The private stage and phase uniquely name this operation's worker.
    ]

    primary = None
    retired = False

    try:
        try:
            execute(create)
            container = cid_file.read_text().strip()

            if not re.fullmatch(r"[0-9a-f]{64}", container):
                raise ValueError("Cannot start Uni-Core worker: its owned container ID is malformed.")

            execute(
                [
                    *command,  # Keep the selected endpoint and isolated client configuration.
                    "start",  # Execute only the container whose identity was captured above.
                    "--attach",  # Wait for the package operation and its actual exit status.
                    container,  # Attach only to this operation's exact worker.
                ],
            )
        except BaseException as error:
            primary = error

        try:
            container = cid_file.read_text().strip()

            if not re.fullmatch(r"[0-9a-f]{64}", container):
                raise ValueError("Cannot retire Uni-Core worker: its owned container ID is malformed.")

            execute(
                [
                    *command,  # Keep the selected endpoint and isolated client configuration.
                    "rm",  # Retire the exact worker created by this operation.
                    "--force",  # Stop the worker after failure or handled interruption.
                    container,  # Remove only the captured operation-owned identity.
                ],
            )
        except BaseException as cleanup_error:
            errors = [cleanup_error] if primary is None else [primary, cleanup_error]

            raise WorkerRetirementError(f"Cannot confirm Uni-Core worker retirement: {name=}", errors) from None

        retired = True

        if primary is not None:
            raise primary
    except WorkerRetirementError:
        raise
    except BaseException as error:
        if not retired:
            raise WorkerRetirementError(f"Cannot confirm Uni-Core worker retirement: {name=}", [error]) from None

        raise


def publish(artifact, output):
    """Move one complete artifact into a newly owned directory without replacing earlier results."""
    output.mkdir(mode=0o700)

    try:
        for child in artifact.iterdir():
            child.rename(output / child.name)
    except BaseException as error:
        try:
            shutil.rmtree(output)
        except BaseException as cleanup_error:
            raise BaseExceptionGroup(
                "Preparation publication failed and its partial output could not be removed.",
                [error, cleanup_error],
            ) from None

        raise


def prepare(args, repository, pool, stage):
    """Capture one operation, then resolve and build through its pinned toolchain."""
    inputs = stage / "inputs"
    state = stage / "state"
    result = stage / "result"

    for directory in (inputs, state, result):
        directory.mkdir()

    for name in (
        "build_unicore.py",
        "prepare_unicore.py",
        "wheelhouse.py",
        "artifacts.py",
        "container_guard.py",
    ):
        destination = inputs / "tools" / name

        destination.parent.mkdir(exist_ok=True)
        capture(repository / "tools" / name, destination)

    for relative in ("host/prepare_unicore.py", "containers/packages/Dockerfile.lock"):
        destination = inputs / relative

        destination.parent.mkdir(parents=True, exist_ok=True)
        capture(repository / relative, destination)

    for name in ("unicore-build.toml", "unicore-source.json"):
        capture(repository / "requirements" / name, inputs / name)

    capture(args.tool_pin, inputs / "wheelhouse-pin.json")
    pin = admit_pin(inputs / "wheelhouse-pin.json")

    if args.tool is not None:
        capture(args.tool, inputs / "wheelhouse.pyz", pin["sha256"])
    else:
        if args.offline:
            raise ValueError("Offline preparation requires --tool pointing to the pinned local Wheelhouse bundle.")

        with urlopen(pin["url"], timeout=60) as response, (inputs / "wheelhouse.download").open("xb") as target:
            if urlsplit(response.geturl()).scheme != "https":
                raise ValueError("Cannot acquire Wheelhouse: the download redirected outside HTTPS.")

            while chunk := response.read(1024 * 1024):
                target.write(chunk)

        capture(inputs / "wheelhouse.download", inputs / "wheelhouse.pyz", pin["sha256"])
        (inputs / "wheelhouse.download").unlink()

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
                    *command,  # Use the selected endpoint and isolated client configuration.
                    "info",  # Inspect daemon mapping before selecting worker identity.
                    "--format",  # Request only the structured security facts used here.
                    "{{json .SecurityOptions}}",  # Keep the Docker template's JSON output syntax.
                ],
                capture_output=True,
                text=True,
            ).stdout,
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

        image_file = stage / "toolchain.iid"

        execute(
            [
                *command,  # Use the selected local engine and private client configuration.
                "build",  # Reuse the existing package toolchain recipe.
                "--network",  # Keep base preparation offline.
                "none",  # Require the pinned base images to be present already.
                "--pull=false",  # Never substitute implicit image acquisition.
                "--target",  # Build the common base before package-specific recipe copies.
                "toolchain",  # Keep the image independent of source recipes and SDK versions.
                "--file",  # Use the captured repository-owned recipe.
                str(inputs / "containers/packages/Dockerfile.lock"),  # Retain the exact pinned base recipe with the wheel.
                "--iidfile",  # Capture the actual immutable target image identity.
                str(image_file),  # Keep the transient image record in operation scratch.
                str(inputs),  # Expose only captured inputs to the builder.
            ],
        )

        image = image_file.read_text().strip()

        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError("Cannot prepare Uni-Core: Docker returned an invalid immutable image ID.")

        for action in ["build"] if args.offline else ["acquire", "build"]:
            execute_worker(
                execute,
                command,
                worker(command, image, inputs, state, result, pool, uid, action, args.offline),
                stage / (action + ".cid"),
                stage.name + "-" + action,
            )

    return result / "wheel"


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

    if output.exists():
        raise FileExistsError(f"Cannot replace an earlier preparation result: {output=!s}")

    if not pool.is_dir():
        if args.offline:
            raise ValueError("Cannot prepare offline: the wheel pool is missing; run acquisition first.")

        pool.mkdir(parents=True)

    with preparation_stage(output.parent) as stage:
        artifact = prepare(args, repository, pool, stage)

        publish(artifact, output)

    (output / "receipt.pending.json").rename(output / "receipt.json")
    print(f"Prepared retained Uni-Core wheel and verified inputs: {output=!s}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--tool-pin", type=Path, required=True)
    parser.add_argument("--tool", type=Path)
    parser.add_argument("--offline", action="store_true")

    with handle_termination():
        run(parser.parse_args())


if __name__ == "__main__":
    main()
