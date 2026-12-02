#!/usr/bin/env python3
"""The public build command selects one profile, cache and local engine."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path("/workspace")


class BuildSelectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for relative in ("Makefile", "make/bootstrap/acquisition/tools/operator.sh", "make/bootstrap/acquisition/tools/work.py"):
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        (self.root / "tools").mkdir()
        for name in ("container.sh", "inference_image.sh", "checker.sh"):
            (self.root / "tools" / name).write_text(
                'printf "%s\\n" "${0##*/}" "$NMRNET_DOCKER_CONTEXT_INPUT" '
                '"$NMRNET_DOCKER_ENDPOINT_INPUT" "$NMRNET_WHEELHOUSE_INPUT" "$@" > build-call\n'
                'exit "$NMRNET_BUILD_TEST_STATUS"\n'
            )
        (self.root / "tools/image_retirement.sh").write_text('printf "retired\\n" > retired\n')
        (self.root / "tools/docker_client.sh").write_text('printf "Unexpected second selector\\n" >&2; exit 97\n')
        (self.root / "bin").mkdir()
        (self.root / "bin/docker").symlink_to(Path(__file__).resolve())
        self.log = self.root / "docker-calls"
        self.log.touch()
        self.environment = os.environ | {
            "PATH": str(self.root / "bin") + ":" + os.environ["PATH"],
            "NMRNET_BUILD_TEST_DOCKER_LOG": str(self.log),
            "NMRNET_BUILD_TEST_ENDPOINT": "unix:///selected.sock",
            "NMRNET_BUILD_TEST_STATUS": "0",
        }

    def make(self, *arguments):
        return subprocess.run(
            ["make", *arguments], cwd=self.root, env=self.environment,
            text=True, capture_output=True, timeout=5, check=False,
        )

    def test_each_profile_forwards_one_selected_engine_and_literal_cache(self):
        for profile, builder, arguments in (
            ("provider", "container.sh", ["provider/image/build"]),
            ("geometry", "container.sh", ["geometry/image/build"]),
            ("worker-cpu", "inference_image.sh", ["build"]),
            ("checker", "checker.sh", ["build"]),
        ):
            with self.subTest(profile=profile):
                result = self.make("build", f"PROFILE={profile}", "WHEELHOUSE=/selected/cache with spaces", "DOCKER_CONTEXT=local-a")
                self.assertEqual(0, result.returncode, msg=result.stderr)
                self.assertEqual(
                    [builder, "local-a", "unix:///selected.sock", "/selected/cache with spaces", *arguments],
                    (self.root / "build-call").read_text().splitlines(),
                )
                self.assertEqual("retired\n", (self.root / "retired").read_text())
        self.assertEqual(
            [["context", "inspect", "local-a", "--format", "{{.Endpoints.docker.Host}}"]] * 4,
            [json.loads(line) for line in self.log.read_text().splitlines()],
        )

    def test_invalid_or_ambient_profile_never_reaches_engine_or_builder(self):
        self.environment["PROFILE"] = "provider"
        marker = self.root / "injected"
        for arguments in ((), ("PROFILE=unknown",), (f"PROFILE=$(touch {marker})",)):
            with self.subTest(arguments=arguments):
                result = self.make("build", *arguments, "WHEELHOUSE=/selected/pool", "DOCKER_CONTEXT=local-a")
                self.assertNotEqual(0, result.returncode)
                self.assertFalse((self.root / "build-call").exists())
                self.assertFalse(marker.exists())
                self.assertEqual("", self.log.read_text())

    def test_remote_engine_and_mixed_goals_refuse_before_build_effects(self):
        self.environment["NMRNET_BUILD_TEST_ENDPOINT"] = "ssh://remote"
        result = self.make("build", "PROFILE=provider", "WHEELHOUSE=/pool", "DOCKER_CONTEXT=local-a")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((self.root / "build-call").exists())
        self.log.write_text("")
        result = self.make("build", "test/unit", "PROFILE=provider", "WHEELHOUSE=/pool", "DOCKER_CONTEXT=local-a")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Run build separately", result.stderr)
        self.assertEqual("", self.log.read_text())

    def test_failed_build_keeps_primary_status_and_does_not_run_retirement(self):
        self.environment["NMRNET_BUILD_TEST_STATUS"] = "7"
        result = self.make("build", "PROFILE=checker", "WHEELHOUSE=/pool", "DOCKER_CONTEXT=local-a")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Error 7", result.stderr)
        self.assertFalse((self.root / "retired").exists())

    def test_retirement_failure_reports_incomplete_cleanup_without_hiding_build_success(self):
        (self.root / "tools/image_retirement.sh").write_text("exit 9\n")
        result = self.make("build", "PROFILE=checker", "WHEELHOUSE=/pool", "DOCKER_CONTEXT=local-a")
        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertIn("Image build succeeded; retirement is incomplete (status 9)", result.stderr)


if __name__ == "__main__":
    import sys

    arguments = sys.argv[1:]
    with Path(os.environ["NMRNET_BUILD_TEST_DOCKER_LOG"]).open("a") as stream:
        stream.write(json.dumps(arguments) + "\n")
    if arguments == ["context", "inspect", "local-a", "--format", "{{.Endpoints.docker.Host}}"]:
        print(os.environ["NMRNET_BUILD_TEST_ENDPOINT"])
    else:
        raise SystemExit(f"Unexpected Docker operation: {arguments!r}")
