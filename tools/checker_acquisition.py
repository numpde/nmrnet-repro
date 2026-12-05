"""Admit and record the complete declared Debian checker closure."""

from acquisition_tool.installer.tools.container_guard import require_container

require_container()

import json
import os
from pathlib import Path
from acquisition_tool.adapters.public_release import fetch_sized_artifact
from tools.artifacts import fsync_directory
from tools.checker import admitted_declaration, check, private_inventory


def download(path: Path, output: Path, base: str) -> None:
    """Retain interrupted transfers; only verified complete bytes receive a receipt."""
    (document, declaration_sha256) = admitted_declaration(path)

    if not (document["base"] == base):
        raise ValueError("Cannot acquire checker dependencies: declaration names another base image")

    if output.is_symlink():
        raise ValueError("Cannot acquire checker dependencies: output must not be a symlink")

    output.mkdir(exist_ok=True)

    if (output / ".complete").exists():
        check(path, output, base)

        return

    expected_names = {package["file"] for package in document["packages"]}
    allowed_names = expected_names | {(name + suffix) for name in expected_names for suffix in (".part", ".lock")}

    if not ({member.name for member in output.iterdir()} <= allowed_names):
        raise ValueError("Cannot resume checker dependencies: retained files do not belong to this declaration")

    for package in document["packages"]:
        fetch_sized_artifact(
            output,
            url=package["url"],
            name=package["file"],
            size=package["size"],
            digest=package["sha256"],
            algorithm="sha256",
        )

    receipt = private_inventory(document, declaration_sha256, output)

    with (output / ".complete").open("x") as receipt_stream:
        json.dump(receipt, receipt_stream, sort_keys=True)
        receipt_stream.write("\n")
        receipt_stream.flush()
        os.fsync(receipt_stream.fileno())

    fsync_directory(output)
