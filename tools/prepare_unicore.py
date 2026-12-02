"""Acquire build inputs, then prepare Uni-Core in a separate offline worker."""

from tools.container_guard import require_container

require_container()

import argparse
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlsplit
import zipfile

from tools.artifacts import regular_file
from tools.build_unicore import source_tree
from tools.wheelhouse import prepare_source, source_identity


def digest(path):
    with regular_file(path, os.O_RDONLY) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def command(*arguments):
    subprocess.run(
        [
            sys.executable,  # Use the running pinned interpreter.
            "-B",  # Keep bytecode out of captured acquisition inputs.
            "/inputs/wheelhouse.pyz",  # Execute only the captured and hash-verified bundle.
            *map(str, arguments),  # Preserve the phase's explicitly assembled Wheelhouse arguments.
        ],
        check=True,
    )


def acquire(pool, state):
    prepare_source(Path("/inputs/unicore-source.json"), pool)

    command(
        "acquire",  # Prepare the exact declaration or fetch the locked closure.
        "--project",  # Read the captured dependency and source declaration.
        "/inputs/unicore-build.toml",  # Use the captured remote build intent.
        "--package",  # Prepare only the named exact prerequisite before solving.
        "torch",  # Prepare the pinned CPU wheel imported by the source backend.
        "--pool",  # Use the selected shared artifact pool.
        pool,  # Use the selected wheel pool.
    )

    command(
        "lock",  # Resolve one complete environment from the declared intent.
        "--project",  # Read the captured dependency and source declaration.
        "/inputs/unicore-build.toml",  # Use the captured remote build intent.
        "--pool",  # Use the selected shared artifact pool.
        pool,  # Use the selected wheel pool.
        "--lock",  # Write or consume the complete generated build lock.
        state / "build.lock.json",  # Use the complete generated lock in the retained acquisition state.
    )

    command(
        "acquire",  # Prepare the exact declaration or fetch the locked closure.
        "--lock",  # Write or consume the complete generated build lock.
        state / "build.lock.json",  # Use the complete generated lock in the retained acquisition state.
        "--pool",  # Use the selected shared artifact pool.
        pool,  # Use the selected wheel pool.
    )


def offline_project(project, pool, destination):
    import tomllib

    document = tomllib.loads(project.read_text())
    project = document["project"]
    settings = document["tool"]["wheelhouse"]
    torch = settings["sources"]["torch"]
    wheel = pool / Path(unquote(urlsplit(torch["wheel"]).path)).name

    destination.write_text(
        "[project]\nname = "
        + json.dumps(project["name"])
        + "\nversion = "
        + json.dumps(project["version"])
        + "\nrequires-python = "
        + json.dumps(project["requires-python"])
        + "\ndependencies = "
        + json.dumps(project["dependencies"])
        + "\n[tool.wheelhouse]\nindex = "
        + json.dumps(settings["index"])
        + "\n[tool.wheelhouse.sources.torch]\npath = "
        + json.dumps(str(wheel))
        + "\nsha256 = "
        + json.dumps(torch["sha256"])
        + "\n"
    )


def capture_source(pool, declaration, destination):
    source = source_identity(declaration)
    name = "Uni-Core-" + source["commit"] + ".tar.gz"
    checksum = hashlib.sha256()
    size = 0

    with regular_file(pool / name, os.O_RDONLY) as stream, (destination / name).open("xb") as target:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)

            if not (size <= source["size"]):
                raise ValueError("Cannot prepare Uni-Core: source exceeds its pinned size.")

            checksum.update(chunk)
            target.write(chunk)

    if size != source["size"] or checksum.hexdigest() != source["sha256"]:
        raise ValueError("Cannot prepare Uni-Core: captured source bytes differ from the pin.")

    return source


def validate_wheel(path, expected):
    if path.name != "unicore-" + expected + "-py3-none-any.whl":
        raise ValueError(f"Cannot retain Uni-Core: unexpected output filename {path.name=!r}.")

    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]

        if len(names) != 1:
            raise ValueError("Cannot retain Uni-Core: expected exactly one METADATA member.")

        metadata = archive.read(names[0])

    fields = BytesParser().parsebytes(metadata)

    if fields.get_all("Name") != ["unicore"] or fields.get_all("Version") != [expected]:
        raise ValueError("Cannot retain Uni-Core: embedded name/version disagree with the source declaration.")

    return metadata


def build(pool, state, output, image, offline, inputs=Path("/inputs")):
    output.mkdir()
    retained = output / "inputs"

    retained.mkdir()

    for source in inputs.rglob("*"):
        if source.is_file():
            destination = retained / source.relative_to(inputs)

            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)

    declaration = retained / "unicore-source.json"
    source = capture_source(pool, declaration, retained)
    lock = retained / "build.lock.json"

    if offline:
        project = retained / "offline-build.toml"

        offline_project(retained / "unicore-build.toml", pool, project)

        command(
            "lock",  # Resolve one complete environment from the declared intent.
            "--offline",  # Resolve only from the supplied local wheel universe.
            "--project",  # Read the captured dependency and source declaration.
            project,  # Use the generated local-only project declaration.
            "--pool",  # Use the selected shared artifact pool.
            pool,  # Use the selected wheel pool.
            "--lock",  # Write or consume the complete generated build lock.
            lock,  # Use the complete build lock retained with the result.
        )
    else:
        shutil.copyfile(state / "build.lock.json", lock)

    requirements = retained / "build.requirements.txt"

    command(
        "check",  # Verify the locked bytes before rendering installation input.
        "--lock",  # Write or consume the complete generated build lock.
        lock,  # Use the complete build lock retained with the result.
        "--pool",  # Use the selected shared artifact pool.
        pool,  # Use the selected wheel pool.
        "--requirements",  # Let Wheelhouse render the hashed pip input.
        requirements,  # Use the checked requirements rendered by Wheelhouse.
    )

    captured = {str(path.relative_to(output)): digest(path) for path in retained.rglob("*") if path.is_file()}
    environment = Path("/tmp/unicore-environment")

    subprocess.run(
        [
            sys.executable,  # Use the running pinned interpreter.
            "-m",  # Invoke the selected Python module through its interpreter.
            "venv",  # Create an isolated build environment in executable scratch.
            str(environment),  # Create the build environment at its private scratch path.
        ],
        check=True,
    )

    python = str(environment / "bin/python")

    subprocess.run(
        [
            python,  # Use the isolated build environment interpreter.
            "-m",  # Invoke the selected Python module through its interpreter.
            "pip",  # Use pip from the selected build interpreter.
            "install",  # Install only the checked build-environment selection.
            "--no-index",  # Forbid package-index access.
            "--no-deps",  # Use only the complete locked selection.
            "--require-hashes",  # Recheck each selected wheel at installation.
            "--no-cache-dir",  # Keep ambient pip caches out of the build.
            "--disable-pip-version-check",  # Avoid an unrelated network check.
            "-r",  # Read Wheelhouse-rendered installation requirements.
            str(requirements),  # Use the checked requirements rendered by Wheelhouse.
        ],
        check=True,
    )

    with source_tree(retained, declaration) as root:
        subprocess.run(
            [
                python,  # Use the isolated build environment interpreter.
                "-m",  # Invoke the selected Python module through its interpreter.
                "pip",  # Use pip from the selected build interpreter.
                "wheel",  # Prepare a retained wheel before runtime resolution.
                "--no-index",  # Forbid package-index access.
                "--no-deps",  # Use only the complete locked selection.
                "--no-build-isolation",  # Use the already locked and installed build environment.
                "--no-cache-dir",  # Keep ambient pip caches out of the build.
                "--disable-pip-version-check",  # Avoid an unrelated network check.
                "--wheel-dir",  # Place the backend output in the private retained directory.
                str(output),  # Retain the new output without replacing earlier prepared bytes.
                str(root),  # Build only the privately captured and verified source tree.
            ],
            check=True,
        )

    wheels = list(output.glob("*.whl"))

    if len(wheels) != 1:
        raise ValueError("Cannot retain Uni-Core: expected exactly one output wheel.")

    wheel = wheels[0]
    metadata = validate_wheel(wheel, source["version"])

    (output / (wheel.name + ".metadata")).write_bytes(metadata)

    for name, checksum in captured.items():
        if digest(output / name) != checksum:
            raise ValueError(f"Cannot retain Uni-Core: captured input changed during execution: {name=!r}.")

    receipt = {
        "build_image": image,
        "inputs": captured,
        "wheel": {"filename": wheel.name, "sha256": digest(wheel)},
        "metadata_sha256": hashlib.sha256(metadata).hexdigest(),
    }

    (output / "receipt.pending.json").write_text(json.dumps(receipt, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("action", choices=("acquire", "build"))
    parser.add_argument("--pool", type=Path, default=Path("/pool"))
    parser.add_argument("--state", type=Path, default=Path("/state"))
    parser.add_argument("--output", type=Path, default=Path("/result/wheel"))
    parser.add_argument("--image")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()

    if args.action == "acquire":
        acquire(args.pool, args.state)
    else:
        if not args.image:
            parser.error("The owning launcher must provide its actual immutable toolchain image ID.")

        build(args.pool, args.state, args.output, args.image, args.offline)


if __name__ == "__main__":
    main()
