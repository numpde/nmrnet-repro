"""Real Make and cooperative waits, with preparation effects recorded locally."""

from tools.container_guard import require_container

require_container()

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


class PreparationFixture:
    def __init__(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "repository"

        native = self.root / "make/bootstrap/acquisition/tools/inference_native.sh"

        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_bytes(Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes())
        shutil.copyfile(
            Path("make/bootstrap/acquisition/tools/operator.sh"),
            native.parent / "operator.sh",
        )
        (self.root / "tools").mkdir(parents=True)
        shutil.copyfile("Makefile", self.root / "Makefile")
        shutil.copyfile("tools/docker_client.sh", self.root / "tools/docker_client.sh")

        for name in (
            "provider_prepare.sh",
            "wheelhouse_path.sh",
            "acquisition_interface.sh",
            "operator_guidance.sh",
        ):
            shutil.copyfile(Path("tools") / name, self.root / "tools" / name)

        self.journal = self.root / "calls"
        self.environment = os.environ | {"TEST_PREPARE_ROOT": str(self.root), "TEST_PREPARE_JOURNAL": str(self.journal)}

        binary = self.root / "bin"

        binary.mkdir()
        (binary / "docker").symlink_to(Path(__file__).resolve().parents[1] / "test_docker_context_selection.py")

        self.environment.update(
            PATH=str(binary) + ":" + os.environ["PATH"],
            PYTHONPATH=str(Path.cwd()),
            FAKE_LOCAL_ENDPOINT="unix:///var/run/docker.sock",
        )

        self.environment["FAKE_CONTEXT_CALLS"] = str(self.root / "context-calls")

        (self.root / "tools/image_retirement.sh").write_text(
            'touch "$TEST_PREPARE_ROOT/retirement-called"\n'
            "if [[ ${TEST_WAIT_RETIRE:-0} == 1 ]]; then\n"
            "  trap 'sleep 0.1; printf settled > \"$TEST_PREPARE_ROOT/retirement-settled\"; exit 143' TERM INT\n"
            '  touch "$TEST_PREPARE_ROOT/retirement-ready"\n'
            "  sleep 2\n"
            'fi\n'
            'exit "${TEST_RETIRE_STATUS:-0}"\n'
        )

        for owner in ("wheelhouse.sh", "inference_image.sh", "container.sh"):
            (self.root / "tools" / owner).write_text(r"""#!/bin/bash
set -eu
root=$TEST_PREPARE_ROOT
phase=${0##*/}:$*
printf '%s\0' "$phase" "$NMRNET_WHEELHOUSE_INPUT" "$NMRNET_NETWORK_INTERFACE_INPUT" "${NMRNET_ARCHIVE_INPUT-}" >> "$TEST_PREPARE_JOURNAL"
if [[ ${TEST_WAIT_PHASE-} == "$phase" ]]; then
    trap 'sleep 0.1; printf settled > "$root/settled"; exit 143' TERM INT
    printf ready > "$root/ready"
    sleep 2
fi
if [[ ${TEST_FAIL_PHASE-} == "$phase" ]]; then exit 37; fi
if [[ $phase == 'container.sh:extract' ]]; then
    mkdir -p "$root/data/prepared/${NMRNET_ARCHIVE_INPUT%.zip}"
    printf '{"fixture":"creation-only"}\n' > "$root/data/prepared/${NMRNET_ARCHIVE_INPUT%.zip}/provenance.json"
fi
source "$root/tools/operator_guidance.sh"
inference_native() { shift 3; "$@"; }
report_next_actions 'NEXT_FROM_CHILD'
""")

    def close(self):
        self.temporary.cleanup()

    def command(self, selection):
        return [
            "make",
            "--no-print-directory",
            "-C",
            str(self.root),
            "DOCKER_CONTEXT=fixture-local",
            "provider/prepare",
            f"WHEELHOUSE={selection}",
            "NETWORK_INTERFACE=lo",
            "SHARED_RUNTIME_IMAGE=sha256:" + "a" * 64,
        ]

    def run(self, selection):
        return subprocess.run(
            self.command(selection),
            env=self.environment,
            text=True,
            capture_output=True,
            timeout=15,
            check=False
        )

    def calls(self):
        fields = self.journal.read_bytes().split(b"\0")[:-1]

        # repo-check: allow-tuple-generator -- Captured commands are fixed positional tuple records compared with tuple literals; proof=tests/unit/normative/test_provider_prepare.py.
        return [tuple(value.decode() for value in fields[index : index + 4]) for index in range(0, len(fields), 4)]
