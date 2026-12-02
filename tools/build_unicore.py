"""Install the pinned Uni-Core source offline after bounded, link-free extraction."""

from tools.container_guard import require_container

require_container()

import argparse
import gzip
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
import hashlib

from tools.artifacts import regular_file
from tools.wheelhouse import source_identity

# Bound expanded tar bytes before tarfile parses and allocates member metadata.
# repo-check: allow-module-constant
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024

# Bound the admitted member list before extracting files or executing setup.
# repo-check: allow-module-constant
MAX_MEMBERS = 2048


@contextmanager
def source_tree(pool: Path, declaration_path: Path):
    """Yield verified, bounded source in private scratch for one build operation."""
    source = source_identity(declaration_path)

    archive_path = pool / (
        f"Uni-Core-{source['commit']}.tar.gz"  # machine-string: the source cache filename must retain the pinned commit without field labels.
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

        if size != source["size"] or checksum.hexdigest() != source["sha256"]:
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
                    any(part in ("", ".", "..") for part in name.split("/")) or
                    (path.parts[0] != root_name) or
                    (not (member.isfile() or member.isdir())) or
                    member.issparse()
                ):
                    raise ValueError(f"Cannot build Uni-Core: unsafe source member {member.name[:200]=!r}")

                if name in names:
                    raise ValueError(f"Cannot build Uni-Core: duplicate source member {name[:200]=!r}")

                names.add(name)
                members.append(member)

            if not any(member.name == root_name + "/setup.py" and member.isfile() for member in members):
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


def build(pool: Path, declaration_path: Path) -> None:
    """Install declared source only after byte identity and bounded member admission."""

    with source_tree(pool, declaration_path) as source_root:
        # The pinned setup defaults to pure Python; torch is already installed from the lock.
        subprocess.run(
            [
                sys.executable,  # Grant the declared path with the phase-specific access mode.
                "-m",  # Invoke the selected Python module through its interpreter.
                "pip",  # Use pip from the selected build interpreter.
                "install",  # Install only the checked build-environment selection.
                "--no-index",  # Forbid package-index access.
                "--no-deps",  # Use only the complete locked selection.
                "--no-build-isolation",  # Use the already locked and installed build environment.
                "--no-cache-dir",  # Keep ambient pip caches out of the build.
                "--disable-pip-version-check",  # Avoid an unrelated network check.
                str(source_root),  # Install only the privately captured and verified source tree.
            ],
            check=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("pool", type=Path)
    parser.add_argument("declaration", type=Path)
    args = parser.parse_args()

    build(args.pool, args.declaration)


if __name__ == "__main__":
    main()
