"""Build the admitted Uni-Core source and emit a reviewable runtime wheel pin."""

from acquisition_tool.installer.tools.container_guard import require_container

require_container()

import argparse
import difflib
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib
import zipfile
import tomli_w

from acquisition_tool.adapters.public_release import fetch_sized_artifact
from tools.build_unicore import source_identity, source_tree
from acquisition_tool.context import open_regular_file


def validate_wheel(path, expected):
    if path.name != ("unicore-" + expected + "-py3-none-any.whl"):
        raise ValueError(f"Cannot retain Uni-Core: unexpected output filename {path.name=!r}.")

    with open_regular_file(path) as wheel_stream, zipfile.ZipFile(wheel_stream) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]

        if len(names) != 1:
            raise ValueError("Cannot retain Uni-Core: expected exactly one METADATA member.")

        metadata = archive.read(names[0])

    fields = BytesParser().parsebytes(metadata)

    if (fields.get_all("Name") != ["unicore"]) or (fields.get_all("Version") != [expected]):
        raise ValueError("Cannot retain Uni-Core: embedded name/version disagree with the source declaration.")

    return metadata


def acquire_source(pool: Path, declaration: Path) -> None:
    """Acquire only the authored scientific source identity, never a package graph."""
    source = source_identity(declaration)

    fetch_sized_artifact(
        pool,
        url=source["url"],
        name="Uni-Core-" + source["commit"] + ".tar.gz",
        size=source["size"],
        digest=source["sha256"],
        algorithm="sha256",
    )


def verify_reuse(fresh: Path, durable: Path) -> None:
    """Check an existing wheel against the artifact admitted by this build."""
    receipt = json.loads((fresh / "receipt.json").read_bytes())
    wheel = durable / receipt["wheel"]["filename"]

    validate_wheel(wheel, receipt["source"]["version"])

    with open_regular_file(wheel) as stream:
        wheel_digest = hashlib.file_digest(stream, "sha256").hexdigest()

    expected_digest = receipt["wheel"]["sha256"]

    if wheel_digest != expected_digest:
        raise ValueError(
            f"Cannot reuse durable Uni-Core wheel with {wheel_digest=} and {expected_digest=}: "
            f"existing bytes differ from the prepared artifact"
        )


def build(pool: Path, declaration: Path, project: Path, output: Path, image: str) -> None:
    """Use the already checked build interpreter and retain the actual wheel bytes."""
    source = source_identity(declaration)

    output.mkdir()

    with source_tree(pool, declaration) as source_root:
        # The wheel ZIP epoch and fixed hash seed keep independent host builds
        # on the same artifact pin instead of encoding build time or hash order.
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-index",
                "--no-deps",
                "--no-build-isolation",
                "--no-cache-dir",
                "--disable-pip-version-check",
                "--wheel-dir",
                str(output),
                str(source_root),
            ],
            check=True,
            env=os.environ | {"SOURCE_DATE_EPOCH": "315532800", "PYTHONHASHSEED": "0"},
        )

    wheels = list(output.glob("*.whl"))

    if not (len(wheels) == 1):
        raise ValueError("Cannot retain Uni-Core: expected exactly one scientific backend wheel")

    wheel = wheels[0]
    metadata = validate_wheel(wheel, source["version"])

    with open_regular_file(wheel) as wheel_stream:
        wheel_digest = hashlib.file_digest(wheel_stream, "sha256").hexdigest()

    project_text = project.read_text()
    project_document = tomllib.loads(project_text)
    runtime_requirement = "unicore==" + source["version"]
    dependencies = project_document["project"]["dependencies"]

    if runtime_requirement not in dependencies:
        dependencies.append(runtime_requirement)

    project_document["tool"]["wheelhouse"].setdefault("sources", {})["unicore"] = {
        "path": "../data/artifacts/unicore/" + wheel_digest + "/" + wheel.name,
        "sha256": wheel_digest,
    }

    reviewed_project = tomli_w.dumps(project_document)

    patch = "".join(
        difflib.unified_diff(
            project_text.splitlines(keepends=True),
            reviewed_project.splitlines(keepends=True),
            fromfile="a/requirements/inference.pyproject.toml",
            tofile="b/requirements/inference.pyproject.toml",
        )
    )

    (output / "inference-project.patch").write_text(patch)
    (output / (wheel.name + ".metadata")).write_bytes(metadata)

    (output / "receipt.json").write_text(
        json.dumps(
            {
                "source": source,
                "build_image": image,
                "project_sha256": hashlib.sha256(project_text.encode()).hexdigest(),
                "wheel": {"filename": wheel.name, "sha256": wheel_digest},
                "metadata_sha256": hashlib.sha256(metadata).hexdigest(),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    acquire = commands.add_parser("acquire-source")
    build_arguments = commands.add_parser("build")

    for command in (acquire, build_arguments):
        command.add_argument("--pool", type=Path, required=True)
        command.add_argument("--declaration", type=Path, required=True)

    build_arguments.add_argument("--project", type=Path, required=True)
    build_arguments.add_argument("--output", type=Path, required=True)
    build_arguments.add_argument("--image", required=True)
    reuse = commands.add_parser("verify-reuse")

    reuse.add_argument("--fresh", type=Path, required=True)
    reuse.add_argument("--durable", type=Path, required=True)
    args = parser.parse_args()

    if args.action == "acquire-source":
        acquire_source(args.pool, args.declaration)
    elif args.action == "build":
        build(args.pool, args.declaration, args.project, args.output, args.image)
    else:
        verify_reuse(args.fresh, args.durable)


if __name__ == "__main__":
    main()
