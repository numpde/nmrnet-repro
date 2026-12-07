"""Run NMRNet consumer tests against the installed shared release.

The release source archive supplies reusable test fakes only. Core source and
generic test cases never enter the consumer import or discovery paths.
"""

from acquisition_tool.installer.tools.container_guard import require_container

require_container()

import argparse
import hashlib
import importlib.metadata
import json
import os
import runpy
import subprocess
import shutil
import sys
import tarfile
import tempfile
from importlib.util import find_spec
from pathlib import Path

from tools.artifacts import regular_file

# Consumer qualification selects this maintained inventory from the captured SDK test support.
# repo-check: allow-module-constant
SUPPORT_MODULES = (
    "acquisition",
    "api",
    "api_tls",
    "attempt_store",
    "attempts",
    "checkpoint_execution",
    "condition_recovery",
    "conditions",
    "controller",
    "conversation",
    "credential",
    "delivery",
    "execution",
    "hello",
    "job_feed",
    "job_input",
    "runner",
    "tls_peer",
    "transport",
    "unix_proxy",
    "uploads",
    "live_analysis",
    "outcomes",
)


def copy_support(source, expected_sha256, root, version):
    """Hash the captured archive before selecting its exact regular support files."""
    captured = root / "core-source.tar.gz"
    checksum = hashlib.sha256()

    with regular_file(source, os.O_RDONLY) as stream, captured.open("xb") as target:
        while chunk := stream.read(1024 * 1024):
            target.write(chunk)
            checksum.update(chunk)

    if checksum.hexdigest() != expected_sha256:
        raise ValueError("Cannot prepare consumer tests: shared source archive differs from its pinned SHA-256.")

    names = (
        "tests/__init__.py",
        "tests/integration/__init__.py",
        "tests/fakes/__init__.py",
        *(
            f"tests/fakes/{name}.py"
            for name in SUPPORT_MODULES
        ),
    )

    with tarfile.open(captured, "r:gz") as archive:
        for name in names:
            member = archive.getmember(f"provider_core-{version}/{name}")

            if not member.isfile():
                raise ValueError("Cannot prepare consumer tests: shared support must consist of regular files.")

            destination = root / "run" / name

            destination.parent.mkdir(parents=True, exist_ok=True)

            with archive.extractfile(member) as stream, destination.open("xb") as target:
                shutil.copyfileobj(stream, target)


def release_source(release, pool, version):
    name = f"provider_core-{version}.tar.gz"

    with regular_file(release, os.O_RDONLY) as stream:
        record = json.load(stream)

    try:
        checksum = record["files"][name]
    except (KeyError, TypeError) as cause:
        raise ValueError(
            f"Shared release pin does not identify test support for installed provider-core {version}."
        ) from cause

    return (pool / name, checksum)


def stage_support(release, pool, target):
    version = importlib.metadata.version("provider-core")
    (source, checksum) = release_source(release, pool, version)

    with tempfile.TemporaryDirectory(prefix="nmrnet-support-") as temporary:
        root = Path(temporary)

        copy_support(source, checksum, root, version)
        shutil.copytree(root / "run/tests", target / "tests")


def run_suite(release, pool, patterns, workers):
    """Stage the real consumer namespace; the shared suite engine owns execution."""
    prefix = Path(sys.prefix).resolve()
    specification = find_spec("provider_core")

    if (specification is None) or (specification.origin is None):
        raise RuntimeError("Cannot run consumer tests without the installed SDK")

    distribution = importlib.metadata.distribution("provider-core")

    if not (
        Path(specification.origin).resolve().is_relative_to(prefix) and
        Path(distribution.locate_file("provider_core")).resolve().is_relative_to(prefix)
    ):
        raise RuntimeError("Consumer SDK must come from the selected installed environment")

    (source, source_sha256) = release_source(release, pool, distribution.version)

    with tempfile.TemporaryDirectory(prefix="nmrnet-consumer-") as temporary:
        root = Path(temporary)

        copy_support(source, source_sha256, root, distribution.version)
        run = root / "run"
        suite = run / "tests/integration/nmrnet"

        shutil.copytree("/workspace/tests/integration/provider_core", suite)
        shutil.copyfile(
            "/workspace/tests/integration/provider_runtime/interpreter_ambiguity.py",
            run / "interpreter_ambiguity.py",
        )

        command = [
            sys.executable,
            "-I",
            "-B",
            "/shared-test-suite.py",
            str(suite),
            "--top-level",
            str(run),
            "--workers",
            str(workers),
        ]

        for pattern in patterns or ["test*.py"]:
            command.extend(("--pattern", pattern))

        return subprocess.run(command, cwd=run, check=False).returncode


def acquire_support(release, pool):
    """Acquire only the issued SDK source used for these actual protocol fakes."""
    from acquisition_tool.adapters.public_release import fetch_verified_artifact

    version = importlib.metadata.version("provider-core")
    (source, checksum) = release_source(release, pool, version)

    fetch_verified_artifact(
        pool,
        "https://github.com/numpde/nmr-provider-tools/releases/download/v" + version + "/" + source.name,
        source.name,
        checksum,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("action", choices=("run", "stage-support", "fixture", "acquire-support"))
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--target", type=Path)
    entrypoint = parser.add_mutually_exclusive_group()

    entrypoint.add_argument("--script", type=Path)
    entrypoint.add_argument("--module", choices=("unittest",))
    parser.add_argument("--pattern", nargs="+")
    parser.add_argument("--workers", type=int, default=4)
    (args, remaining) = parser.parse_known_args()

    if args.action == "acquire-support":
        acquire_support(args.release, args.pool)
    elif args.action in {"stage-support", "fixture"}:
        if args.target is None:
            parser.error("support staging requires --target for the isolated fixture directory")

        stage_support(args.release, args.pool, args.target)

        if args.action == "fixture":
            if (args.script is None) and (args.module is None):
                parser.error("fixture requires --script or --module for its qualification entrypoint")

            sys.path.insert(0, str(args.target))
            sys.argv = [str(args.script or args.module), *(remaining[1:] if remaining[:1] == ["--"] else remaining)]

            if args.script is not None:
                runpy.run_path(str(args.script), run_name="__main__")
            else:
                runpy.run_module(args.module, run_name="__main__")
        elif remaining or (args.script is not None) or (args.module is not None):
            parser.error("stage-support does not run a qualification entrypoint")
    else:
        if (args.target is not None) or (args.script is not None) or (args.module is not None) or remaining:
            parser.error("run accepts only its release, pool and consumer patterns")

        raise SystemExit(run_suite(args.release, args.pool, args.pattern, args.workers))
