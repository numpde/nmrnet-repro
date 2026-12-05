"""Qualify the selected installed geometry image with actual reader fixtures."""

from acquisition_tool.installer.tools.container_guard import require_container

require_container()

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from tools.provider_consumer_tests import stage_support


def run_suite(release: Path, pool: Path, patterns: list[str], workers: int) -> int:
    """Stage scientific witnesses and delegate discovery/execution to the shared engine."""

    with tempfile.TemporaryDirectory(prefix="nmrnet-geometry-") as temporary:
        root = Path(temporary)

        stage_support(release, pool, root)
        suite = root / "tests/integration/rdkit_runtime"

        shutil.copytree("/workspace/tests/integration/rdkit_runtime", suite)
        (suite / "__init__.py").touch()
        shutil.copytree("/workspace/tests/fixtures/preparation", suite / "fixtures")

        command = [
            sys.executable,
            "-I",
            "-B",
            "/shared-test-suite.py",
            str(suite),
            "--top-level",
            str(root),
            "--workers",
            str(workers),
        ]

        for pattern in patterns:
            command.extend(("--pattern", pattern))

        return subprocess.run(command, cwd=root, check=False).returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--pattern", action="append", default=[])
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    raise SystemExit(run_suite(args.release, args.pool, args.pattern or ["test*.py"], args.workers))
