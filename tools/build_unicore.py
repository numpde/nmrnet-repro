"""Admit and extract the pinned scientific Uni-Core source for its backend recipe."""

from acquisition_tool.installer.tools.container_guard import require_container

require_container()

import gzip
import os
import shutil
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
import hashlib

from tools.artifacts import regular_file
import json
import re

# Bound expanded tar bytes before tarfile parses and allocates member metadata.
# repo-check: allow-module-constant
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024

# Bound the admitted member list before extracting files or executing setup.
# repo-check: allow-module-constant
MAX_MEMBERS = 2048


def source_identity(path):
    """Read the closed Uni-Core declaration before staging or acquisition.

    requirements/unicore-source.json owns these six fields; additions must not
    silently introduce ignored source authority. This follows the exact-field
    boundary in NMRPeak's read_declaration, using the local source identity.
    https://github.com/numpde/nmrpeak-repro/blob/f8055ab1065795fd46f8c1539e894cf9773f5495/repository_checks/nmrpeak_weights.py#L47-L67
    """

    with regular_file(path, os.O_RDONLY) as source_stream:
        source = json.load(source_stream)

    if (
        not isinstance(source, dict) or
        (
            set(source)
            != {
                "name",
                "version",
                "commit",
                "url",
                "size",
                "sha256",
            }
        )
    ):
        raise ValueError("Cannot acquire Uni-Core source: declaration fields must be name, version, commit, url, size, and sha256")

    commit = source["commit"]

    if not (
        (source["name"] == "unicore") and
        re.fullmatch(r"[0-9a-f]{40}", commit) and
        (source["url"] == f"https://codeload.github.com/dptech-corp/Uni-Core/tar.gz/{commit}") and
        re.fullmatch(r"[0-9a-f]{64}", source["sha256"]) and
        (type(source["size"]) is int) and
        (source["size"] > 0)
    ):
        raise ValueError("Cannot acquire Uni-Core source: invalid pinned source identity")

    return source


@contextmanager
def source_tree(pool: Path, declaration_path: Path):
    """Yield verified, bounded source in private scratch for one build operation."""
    source = source_identity(declaration_path)

    archive_path = (
        pool
        / (
            f"Uni-Core-{source['commit']}.tar.gz"  # machine-string: the source cache filename must retain the pinned commit without field labels.
        )
    )

    root_name = "Uni-Core-" + source["commit"]

    with tempfile.TemporaryDirectory(prefix="unicore-build-") as temporary:
        scratch = Path(temporary)
        captured = scratch / "source.tar.gz"
        checksum = hashlib.sha256()
        size = 0

        with regular_file(archive_path, os.O_RDONLY) as stream, captured.open("xb") as target:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)

                if not (size <= source["size"]):
                    raise ValueError("Cannot build Uni-Core: source archive size or hash differs from its declaration")

                checksum.update(chunk)
                target.write(chunk)

        if (size != source["size"]) or (checksum.hexdigest() != source["sha256"]):
            raise ValueError("Cannot build Uni-Core: source archive size or hash differs from its declaration")

        expanded = scratch / "source.tar"

        # Bound decompression before tar headers can allocate metadata or skip large payloads.
        with (
            regular_file(captured, os.O_RDONLY) as compressed,
            gzip.GzipFile(fileobj=compressed) as stream,
            expanded.open("xb") as target,
        ):
            size = 0

            while chunk := stream.read(1024 * 1024):
                size += len(chunk)

                if not (size <= MAX_ARCHIVE_BYTES):
                    raise ValueError(f"Cannot build Uni-Core: expanded archive exceeds its byte limit: {MAX_ARCHIVE_BYTES=}")

                target.write(chunk)

        source_root = scratch / root_name

        with tarfile.open(expanded, "r:") as archive:
            members = []
            names = set()

            for member in archive:
                if not (len(members) < MAX_MEMBERS):
                    raise ValueError(f"Cannot build Uni-Core: archive exceeds its limit for members: {MAX_MEMBERS=}")

                name = member.name.rstrip("/") if member.isdir() else member.name
                path = PurePosixPath(name)

                if (
                    (not name) or
                    path.is_absolute() or
                    ("\\" in name) or
                    any(
                        (part in ("", ".", ".."))
                        for part in name.split("/")
                    ) or
                    (path.parts[0] != root_name) or
                    (not (member.isfile() or member.isdir())) or
                    member.issparse()
                ):
                    raise ValueError(f"Cannot build Uni-Core: unsafe source member {member.name[:200]=!r}")

                if name in names:
                    raise ValueError(f"Cannot build Uni-Core: duplicate source member {name[:200]=!r}")

                names.add(name)
                members.append(member)

            if not any(((member.name == (root_name + "/setup.py")) and member.isfile()) for member in members):
                raise ValueError("Cannot build Uni-Core: pinned source has no regular setup.py")

            for member in members:
                destination = scratch / member.name

                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)

                    with archive.extractfile(member) as stream, destination.open("xb") as target:
                        shutil.copyfileobj(stream, target, length=1024 * 1024)

        yield source_root
