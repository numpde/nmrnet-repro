#!/usr/bin/env python3
"""Check the supported launcher's actual argv without engine access."""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.fixtures.acquisition import write_worker_adapter
from tests.fixtures.image_outputs import publish_image


class LauncherTests(unittest.TestCase):
    def inspection_receipts(self, diagnostic):
        match = re.search(r"^Checker image inspection receipts retained at (.+)\.$", diagnostic, re.M)

        self.assertIsNotNone(match, msg=diagnostic)
        path = Path(shlex.split(match.group(1))[0])

        self.addCleanup(shutil.rmtree, path, True)

        return path

    def test_foreground_process_lane_is_focused_offline_and_reaps_children(self):
        with tempfile.TemporaryDirectory() as directory:
            (checkout, environment) = self.checker_checkout(directory)

            # --print admits file locations but performs no build or execution.
            # Authored placeholders keep this argv witness independent of caches.
            for name in (
                "requirements",
                "tests/integration/provider_core",
                ".work/wheelhouse",
            ):
                (checkout / name).mkdir(parents=True, exist_ok=True)

            for name in (
                "requirements/provider-core-install.lock",
                "requirements/nmr-input-install.lock",
                "requirements/provider-core-release.json",
                "tools/container_guard.py",
                "tools/artifacts.py",
            ):
                (checkout / name).write_bytes(b"argv witness only")

            result = subprocess.run(
                ["bash", "tools/container.sh", "--print", "test/integration/provider-core/process"],
                cwd=checkout,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(0, result.returncode, msg=result.stderr)
        arguments = shlex.split(result.stdout)

        self.assertIn("--init", arguments)
        self.assertIn("--offline", arguments)
        self.assertNotIn("--network", arguments)
        self.assertIn("--read-only", arguments)
        mounts = [arguments[index + 1] for (index, value) in enumerate(arguments) if value == "--mount"]

        self.assertNotIn("docker.sock", " ".join(mounts))
        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        self.assertEqual(["test_nmrnet_process.py", "test_nmrnet_reports.py"], arguments[-2:])

    def test_worker_startup_lane_is_focused_offline_and_reaps_child_processes(self):
        result = self.command("test/unit/provider/worker-startup")

        self.assertEqual(0, result.returncode, msg=result.stderr)
        arguments = shlex.split(result.stdout)

        self.assertIn("--init", arguments)
        self.assertIn("--offline", arguments)
        self.assertNotIn("--network", arguments)
        self.assertEqual(["-p", "test_worker_main.py", "-v"], arguments[-3:])

    def command(self, lane, archive=None):
        if lane.startswith("test"):
            temporary = tempfile.TemporaryDirectory()

            self.addCleanup(temporary.cleanup)
            (checkout, environment) = self.checker_checkout(temporary.name)

            for name in ("host", "make", "containers/packages"):
                (checkout / name).mkdir(parents=True, exist_ok=True)

            (checkout / "containers/packages/Dockerfile.lock").write_text("argv witness only")
            launcher = checkout / "tools/container.sh"
        else:
            environment = dict(os.environ)
            launcher = Path("tools/container.sh")

        environment.update(
            NMRNET_DOCKER_CONTEXT_INPUT="test-local",
            NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN="command line",
            NMRNET_DOCKER_ENDPOINT_INPUT="unix:///var/run/docker.sock",
        )

        # silent-defaults: allow-pop-default -- Remove the ambient archive before testing explicit archive selection; proof=tests/test_launcher.py::LauncherTests.test_download_requires_explicit_archive_and_only_writes_downloads
        environment.pop("ARCHIVE", None)

        # silent-defaults: allow-pop-default -- Revoke inherited forwarded selection before omission and explicit archive cases; proof=tests/test_launcher.py::LauncherTests.test_download_requires_explicit_archive_and_only_writes_downloads
        environment.pop("NMRNET_ARCHIVE_INPUT", None)

        environment["NMRNET_NETWORK_INTERFACE_INPUT"] = "lo"
        environment["NMRNET_SHARED_RUNTIME_IMAGE_INPUT"] = "sha256:" + "a" * 64
        environment["NMRNET_WHEELHOUSE_INPUT"] = "/tmp"
        environment["NMRNET_WHEELHOUSE_INPUT_ORIGIN"] = "command line"

        if archive is not None:
            environment["NMRNET_ARCHIVE_INPUT"] = archive

        return subprocess.run(
            ["bash", str(launcher), "--print", lane],
            env=environment,
            text=True,
            capture_output=True,
            check=False
        )

    def test_test_lane_is_offline_and_reads_only_authored_inputs(self):
        result = self.command("test")

        self.assertEqual(0, result.returncode, msg=result.stderr)
        arguments = shlex.split(result.stdout)

        self.assertIn("--offline", arguments)
        self.assertNotIn("--network", arguments)
        self.assertIn("--read-only", arguments)
        self.assertIn("no-new-privileges:true", arguments)
        self.assertIn("NMRNET_IN_CONTAINER=1", arguments)
        self.assertIn("--init", arguments)
        mounts = [arguments[i + 1] for (i, item) in enumerate(arguments) if item == "--mount"]

        self.assertEqual(15, len(mounts))

        self.assertEqual(
            {
                "/workspace/tools",
                "/workspace/tests",
                "/workspace/Makefile",
                "/workspace/host",
                "/workspace/make",
                "/workspace/requirements",
                "/workspace/containers/packages/Dockerfile.lock",
                "/workspace/nmrnet_inference",
                "/workspace/nmrnet_provider",
                "/consumer/tools",
                "/consumer/nmrnet_inference",
                "/consumer/nmrnet_provider",
                "/input/provider-core-install.lock",
                "/consumer/requirements/nmr-input-install.lock",
                "/wheelhouse",
            },
            {
                mount.split("dst=", 1)[1].split(",", 1)[0]
                for mount in mounts
            },
        )

        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        self.assertNotIn("/var/run/docker.sock", " ".join(mounts))

    def checker_checkout(self, directory, *, run_status=None):
        checkout = Path(directory)

        (checkout / "tools").mkdir()
        (checkout / "tests").mkdir()
        (checkout / "nmrnet_inference").mkdir()
        (checkout / "nmrnet_provider").mkdir()
        (checkout / "repository_checks").mkdir()
        (checkout / "requirements").mkdir()
        (checkout / "requirements/provider-core-install.lock").write_text("fixture lock\n")
        (checkout / "requirements/nmr-input-install.lock").write_text("fixture input lock\n")
        (checkout / "Makefile").write_text("help:\n")
        (checkout / "tools/container.sh").write_bytes(Path("tools/container.sh").read_bytes())
        write_worker_adapter(checkout)
        (checkout / "tools/wheelhouse_path.sh").write_bytes(Path("tools/wheelhouse_path.sh").read_bytes())
        (checkout / "tools/docker_client.sh").write_bytes(Path("tools/docker_client.sh").read_bytes())
        (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").parent.mkdir(parents=True, exist_ok=True)

        (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").write_bytes(
            Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes()
        )

        (checkout / "tools/image_lifecycle.sh").write_bytes(Path("tools/image_lifecycle.sh").read_bytes())
        (checkout / "tools/docker-real.sh").write_bytes(Path("tools/docker.sh").read_bytes())

        (checkout / "tools/docker.sh").write_text("""#!/bin/bash
if [[ ${1-} == --pool-owner && ${3-} == map-owner ]]; then
    printf '0:0\\n'
    exit
fi
exec bash "$(dirname "$0")/docker-real.sh" "$@"
""")

        (checkout / ".work/wheelhouse").mkdir(parents=True)
        (checkout / "bin").mkdir()

        # These fake owners exercise launcher admission and cleanup without an
        # engine or Git dependency in the base-image unit lane. The separate Git
        # suite proves the real scaffold against committed objects.
        helper = checkout / "tools/check_git_inputs.sh"

        helper.write_text('#!/bin/bash\n'
            'mkdir -p -- "$2/objects" "$2/modules/nmrnet/objects"\n'
            'printf "nmrnet\\n"\n')

        (checkout / "tools/git_metadata.sh").write_text(
            'repository_git() {\n'
            '    [[ $# == 5 && "$1" == -C && "$2" == "$NMRNET_TEST_CHECKOUT" && "$3" == rev-parse && "$4" == --verify && "$5" == "HEAD^{commit}" ]] || return 97\n'
            "    printf '%s\\n' " + "a" * 40 + "\n"
            "}\n"
        )

        docker = checkout / "bin/docker"

        # The source fixture is executable on its read-only mount; /tmp is noexec.
        docker.symlink_to(Path(__file__).resolve())

        environment = {
            **os.environ,
            "NMRNET_DOCKER_CONTEXT_INPUT": "test-local",
            "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
            "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
            "NMRNET_WHEELHOUSE_INPUT": str(checkout / ".work/wheelhouse"),
            "NMRNET_WHEELHOUSE_INPUT_ORIGIN": "command line",
            "PATH": f"{checkout / 'bin'}:{os.environ['PATH']}",
            "PYTHONPATH": str(Path.cwd()),
            "ENGINE_LOG": str(checkout / "engine-log"),
            "OBSERVED_IMAGE": "sha256:" + "a" * 64,
            # Ordinary inspection belongs to this checkout; fault cases
            # explicitly replace the modeled output kind.
            "FAKE_INSPECT_OUTPUT": "normal",
            "NMRNET_TEST_CHECKOUT": str(checkout),
        }

        # silent-defaults: allow-pop-default -- Admission-only fixtures declare no worker outcome; revoke inherited status before an explicit scenario may supply it; proof=tests/test_launcher.py::LauncherTests.test_repository_worker_requires_declared_status_despite_ambient_success
        environment.pop("FAKE_RUN_STATUS", None)

        if run_status is not None:
            environment["FAKE_RUN_STATUS"] = str(run_status)

        return (checkout, environment)

    def test_checker_consumer_holds_image_lease_through_engine_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary, run_status=0)

            publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")
            environment["FAKE_CHECK_LEASE_DIR"] = str(checkout)

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )

            self.assertEqual(0, result.returncode, msg=result.stderr)
            self.assertEqual(2, len((checkout / "engine-log").read_text().splitlines()))
            runs = list((checkout / "tmp").glob("*_test"))

            self.assertEqual(1, len(runs))
            self.assertEqual("success", json.loads((runs[0] / "result.json").read_text())["outcome"])
            self.assertTrue((runs[0] / "inputs/repository/root-entries").is_file())
            self.assertTrue((runs[0] / "inputs/repository/git/objects").is_dir())

    def test_provider_lane_keeps_aggregate_offline_with_required_public_inputs(self):
        result = self.command("test/unit/provider")

        self.assertEqual(0, result.returncode, msg=result.stderr)
        arguments = shlex.split(result.stdout)

        self.assertEqual(["-p", "test_provider_*.py", "-v"], arguments[-3:])
        self.assertIn("--offline", arguments)
        self.assertNotIn("--network", arguments)
        self.assertIn("--read-only", arguments)
        mounts = [arguments[index + 1] for (index, value) in enumerate(arguments) if value == "--mount"]

        self.assertEqual(14, len(mounts))

        self.assertEqual(
            {
                "/workspace/Makefile",
                "/workspace/requirements",
                "/workspace/tools",
                "/workspace/tests",
                "/workspace/host",
                "/workspace/make",
                "/workspace/nmrnet_inference",
                "/workspace/nmrnet_provider",
                "/consumer/nmrnet_provider",
                "/consumer/nmrnet_inference",
                "/consumer/tools",
                "/input/provider-core-install.lock",
                "/consumer/requirements/nmr-input-install.lock",
                "/wheelhouse",
            },
            {
                mount.split("dst=", 1)[1].split(",", 1)[0]
                for mount in mounts
            },
        )

        self.assertCountEqual(
            ["/tmp:rw,nosuid,nodev,noexec,size=64m", "/runtime:rw,nosuid,nodev,exec,size=128m"],
            [
                arguments[index + 1]
                for (index, value) in enumerate(arguments)
                if value == "--tmpfs"
            ],
        )

        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        self.assertNotIn("docker.sock", " ".join(mounts))

    def test_geometry_lane_selects_its_focused_process_tests_offline(self):
        result = self.command("test/unit/provider-geometry-worker")

        self.assertEqual(0, result.returncode, msg=result.stderr)
        arguments = shlex.split(result.stdout)

        self.assertEqual(["-p", "test_provider_geometry*.py", "-v"], arguments[-3:])
        self.assertIn("--offline", arguments)
        self.assertNotIn("--network", arguments)
        self.assertIn("--init", arguments)
        self.assertIn("--read-only", arguments)
        mounts = [arguments[i + 1] for (i, value) in enumerate(arguments) if value == "--mount"]

        self.assertEqual(12, len(mounts))

        self.assertEqual(
            {
                "/workspace/tools",
                "/workspace/tests",
                "/workspace/host",
                "/workspace/make",
                "/workspace/nmrnet_inference",
                "/workspace/nmrnet_provider",
                "/consumer/nmrnet_provider",
                "/consumer/nmrnet_inference",
                "/consumer/tools",
                "/input/provider-core-install.lock",
                "/consumer/requirements/nmr-input-install.lock",
                "/wheelhouse",
            },
            {
                mount.split("dst=", 1)[1].split(",", 1)[0]
                for mount in mounts
            },
        )

        self.assertCountEqual(
            ["/tmp:rw,nosuid,nodev,noexec,size=64m", "/runtime:rw,nosuid,nodev,exec,size=128m"],
            [
                arguments[index + 1]
                for (index, value) in enumerate(arguments)
                if value == "--tmpfs"
            ],
        )

        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        self.assertNotIn("docker.sock", " ".join(mounts))

    def test_pure_reader_lanes_select_only_their_tests_without_native_or_engine_grants(self):
        for source_format in ("pdb", "mol2"):
            with self.subTest(source_format=source_format):
                result = self.command(f"test/unit/provider/{source_format}")

                self.assertEqual(0, result.returncode, msg=result.stderr)
                arguments = shlex.split(result.stdout)

                self.assertEqual(["-p", f"test_provider_{source_format}.py", "-v"], arguments[-3:])
                self.assertIn("--offline", arguments)
                self.assertNotIn("--network", arguments)
                self.assertIn("--read-only", arguments)
                mounts = [arguments[i + 1] for (i, argument) in enumerate(arguments) if argument == "--mount"]

                self.assertEqual(12, len(mounts))

                self.assertEqual(
                    {
                        "/workspace/tools",
                        "/workspace/tests",
                        "/workspace/host",
                        "/workspace/make",
                        "/workspace/nmrnet_inference",
                        "/workspace/nmrnet_provider",
                        "/consumer/nmrnet_provider",
                        "/consumer/nmrnet_inference",
                        "/consumer/tools",
                        "/input/provider-core-install.lock",
                        "/consumer/requirements/nmr-input-install.lock",
                        "/wheelhouse",
                    },
                    {
                        mount.split("dst=", 1)[1].split(",", 1)[0]
                        for mount in mounts
                    },
                )

                self.assertCountEqual(
                    ["/tmp:rw,nosuid,nodev,noexec,size=64m", "/runtime:rw,nosuid,nodev,exec,size=128m"],
                    [
                        arguments[index + 1]
                        for (index, value) in enumerate(arguments)
                        if value == "--tmpfs"
                    ],
                )

                self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
                self.assertNotIn("docker.sock", " ".join(mounts))

    def test_repository_configuration_grants_only_public_selected_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary)
            directory = checkout / "config/deployments/example"

            directory.mkdir(parents=True)
            public = directory / "provider.toml"
            private = directory / "deployment.toml"

            public.write_text('description = "public fixture"\n')
            private.write_text('PRIVATE_MACHINE_CANARY = "not a source grant"\n')

            (checkout / "tools/git_metadata.sh").write_text(
                "repository_git() { printf '%s\\n' config/deployments/example/provider.toml; }\n"
            )

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "--print", "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(0, result.returncode, msg=result.stderr)
            arguments = shlex.split(result.stdout)
            mounts = [arguments[i + 1] for (i, value) in enumerate(arguments) if value == "--mount"]

            self.assertIn(
                f"type=bind,src={public},dst=/workspace/config/deployments/example/provider.toml,readonly",
                mounts
            )

            self.assertFalse(any((str(private) in mount) for mount in mounts))
            self.assertFalse(any((f"src={checkout / 'config'}," in mount) for mount in mounts))
            self.assertNotIn("PRIVATE_MACHINE_CANARY", result.stdout + result.stderr)

    def test_native_image_pattern_preserves_curated_cases_and_grants(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout, environment = self.checker_checkout(temporary)
            command = ["bash", str(checkout / "tools/container.sh"), "--print", "test/repository/native-images"]
            full = subprocess.run(command, env=environment, text=True, capture_output=True)
            self.assertEqual(0, full.returncode, full.stderr)
            full_arguments = shlex.split(full.stdout)
            for pattern, selected in (
                ("test_inference_inputs.py", "repository_checks.test_inference_inputs"),
                ("test_source_closure.py", "repository_checks.test_source_closure.ImageSelectorDetectionTests"),
                ("test_source_inventory.py", "repository_checks.quality.test_source_inventory"),
            ):
                with self.subTest(pattern=pattern):
                    result = subprocess.run(command, env=environment | {
                        "NMRNET_TEST_PATTERN_INPUT_ORIGIN": "command line",
                        "NMRNET_TEST_PATTERN_INPUT": pattern,
                    }, text=True, capture_output=True)
                    self.assertEqual(0, result.returncode, result.stderr)
                    arguments = shlex.split(result.stdout)
                    boundary = full_arguments.index("-v")
                    self.assertEqual(full_arguments[:boundary + 1], arguments[:boundary + 1])
                    self.assertEqual([selected], arguments[boundary + 1:])
            for pattern in ("", "../test_inference_inputs.py", "test_*.py", "test_absent.py"):
                with self.subTest(refused=pattern):
                    result = subprocess.run(command, env=environment | {
                        "NMRNET_TEST_PATTERN_INPUT_ORIGIN": "command line",
                        "NMRNET_TEST_PATTERN_INPUT": pattern,
                    }, text=True, capture_output=True)
                    self.assertEqual(2, result.returncode, result.stderr)
            self.assertFalse((checkout / "engine-log").exists())
            self.assertFalse((checkout / "tmp").exists())

    def test_repository_print_has_no_record_scaffold_or_engine_effects(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary)
            before = set((checkout / ".work").iterdir())

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "--print", "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(0, result.returncode, msg=result.stderr)
            self.assertIn("CHECKER_IMAGE_ID_FROM_RECORD", shlex.split(result.stdout))
            self.assertFalse((checkout / "engine-log").exists())
            self.assertEqual(before, set((checkout / ".work").iterdir()))
            self.assertFalse((checkout / "tmp").exists())

    def test_repository_mapping_cancellation_waits_for_owner_before_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary)

            publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")
            ready = checkout / "mapping-ready"
            settled = checkout / "mapping-settled"

            (checkout / "tools/docker.sh").write_text("""#!/bin/bash
trap 'sleep 3; : > "$MAPPING_SETTLED"; exit 143' TERM
: > "$MAPPING_READY"
while :; do sleep 0.1; done
""")

            environment.update(MAPPING_READY=str(ready), MAPPING_SETTLED=str(settled))

            process = subprocess.Popen(
                ["bash", str(checkout / "tools/container.sh"), "test/repository/documentation"],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )

            try:
                deadline = time.monotonic() + 8

                while not ready.exists() and (time.monotonic() < deadline):
                    time.sleep(0.02)

                self.assertTrue(ready.exists())
                process.send_signal(signal.SIGTERM)
                time.sleep(2.3)
                self.assertIsNone(process.poll(), msg="mapping owner was not allowed to finish cleanup")
                runs = list((checkout / "tmp").glob("*_test.in-progress"))

                self.assertEqual(1, len(runs))
                captured = runs[0] / "inputs/repository"

                self.assertTrue(captured.is_dir())
                (_stdout, stderr) = process.communicate(timeout=8)

                self.assertEqual(143, process.returncode, msg=stderr)
                self.assertTrue(settled.exists())
                self.assertTrue(captured.is_dir())
                self.assertFalse((runs[0] / "result.json").exists())
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()

    def test_repository_rejects_nonexact_image_records_before_engine_access(self):
        image = b"sha256:" + b"a" * 64

        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary)
            record = publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")
            facts = json.loads(record.read_text())

            for data in (
                b"python:latest\n",
                image + b"\n",
                image + b"\n"
                    b"\n",
                image + b"\x00\n",
                image[:20] + b"\x00" + image[21:] + b"\n",
                image + b"\r\n",
            ):
                with self.subTest(data=data):
                    facts["images"][0]["id"] = data.decode("ascii")

                    record.write_text(json.dumps(facts))
                    malformed = (record.read_bytes(), record.stat().st_ino)

                    result = subprocess.run(
                        ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                        env=environment,
                        text=True,
                        capture_output=True,
                        check=False,
                    )

                    self.assertEqual(2, result.returncode, msg=result.stderr)
                    self.assertFalse((checkout / "engine-log").exists())
                    self.assertEqual(malformed, (record.read_bytes(), record.stat().st_ino))

            record.unlink()
            facts["images"][0]["id"] = image.decode("ascii")

            (checkout / "target").write_text(json.dumps(facts))
            record.symlink_to(checkout / "target")

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(2, result.returncode, msg=result.stderr)
            self.assertFalse((checkout / "engine-log").exists())

    def test_repository_requires_observed_immutable_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary)

            publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")
            environment["OBSERVED_IMAGE"] = "sha256:" + "b" * 64

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(2, result.returncode, msg=result.stderr)
            self.assertIn("identity differs", result.stderr)
            self.assertEqual(1, len((checkout / "engine-log").read_text().splitlines()))
            self.assertEqual({checkout / ".work/wheelhouse"}, set((checkout / ".work").iterdir()))

    def test_local_capture_failure_settles_without_dispatching_a_worker(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary)

            publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")

            (checkout / "tools/check_git_inputs.sh").write_text(
                '#!/bin/bash\n'
                'mkdir -p -- "$2"\n'
                'printf "captured before failure\\n" > "$2/partial"\n'
                'exit 17\n'
            )

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )

            self.assertEqual(17, result.returncode, msg=result.stderr)
            self.assertEqual(1, len((checkout / "engine-log").read_text().splitlines()))
            self.assertEqual([], list((checkout / "tmp").glob("*_test.in-progress")))
            runs = list((checkout / "tmp").glob("*_test.failed"))

            self.assertEqual(1, len(runs))
            self.assertEqual(17, json.loads((runs[0] / "result.json").read_text())["exit_status"])
            self.assertEqual("captured before failure\n", (runs[0] / "inputs/repository/git/partial").read_text())
            self.assertFalse((runs[0] / "inputs/repository/mapped-owner").exists())

    def test_cancellation_after_controller_join_settles_only_confirmed_worker(self):
        for (receipt, suffix) in (("retired", ".failed"), ("unconfirmed", ".in-progress")):
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as temporary:
                (checkout, environment) = self.checker_checkout(temporary, run_status=0)

                publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")
                (checkout / "bin/cmp").symlink_to(Path(__file__).resolve())
                marker = checkout / "signal-sent"

                environment.update(FAKE_RETIREMENT_TEXT=receipt, RETIREMENT_SIGNAL_MARKER=str(marker))

                result = subprocess.run(
                    ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )

                self.assertEqual(143, result.returncode, msg=result.stderr)
                self.assertTrue(marker.is_file())
                runs = list((checkout / "tmp").glob("*_test*"))

                self.assertEqual(1, len(runs))
                self.assertTrue(runs[0].name.endswith(suffix), msg=str(runs))
                self.assertEqual(receipt + "\n", (runs[0] / "inputs/acquisition-retired").read_text())
                self.assertTrue((runs[0] / "inputs/repository/root-entries").is_file())

                if receipt == "retired":
                    self.assertEqual(143, json.loads((runs[0] / "result.json").read_text())["exit_status"])

    def test_repository_failure_keeps_status_and_retains_captured_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary, run_status=19)
            image = "sha256:" + "a" * 64

            publish_image(checkout, "checker", image, "unix:///var/run/docker.sock")

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(19, result.returncode, msg=result.stderr)
            invocations = (checkout / "engine-log").read_text().splitlines()

            self.assertEqual(2, len(invocations))
            self.assertIn(image + " bash -eu -c", invocations[-1])
            self.assertEqual({checkout / ".work/wheelhouse"}, set((checkout / ".work").iterdir()))
            runs = list((checkout / "tmp").glob("*_test.failed"))

            self.assertEqual(1, len(runs))
            self.assertTrue((runs[0] / "inputs/repository/root-entries").is_file())
            self.assertEqual(19, json.loads((runs[0] / "result.json").read_text())["exit_status"])

    def test_repository_worker_requires_declared_status_despite_ambient_success(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"FAKE_RUN_STATUS": "0"}):
            (checkout, environment) = self.checker_checkout(temporary)
            image = "sha256:" + "a" * 64

            publish_image(checkout, "checker", image, "unix:///var/run/docker.sock")
            environment["FAKE_INSPECT_OUTPUT"] = "normal"

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(1, result.returncode, msg=result.stderr)
            self.assertEqual("", result.stdout)
            self.assertIn("KeyError: 'FAKE_RUN_STATUS'", result.stderr)
            invocations = (checkout / "engine-log").read_text().splitlines()

            self.assertEqual(["image", "run"], [shlex.split(line)[4] for line in invocations])
            self.assertIn(image + " bash -eu -c", invocations[-1])

    def test_inspection_output_kind_is_owned_despite_ambient_fault(self):
        image = "sha256:" + "a" * 64

        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"FAKE_INSPECT_OUTPUT": "nul"}):
            (checkout, environment) = self.checker_checkout(temporary, run_status=0)

            publish_image(checkout, "checker", image, "unix:///var/run/docker.sock")

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )

            self.assertEqual(0, result.returncode, msg=result.stderr)
            self.assertEqual("", result.stdout)
            self.assertEqual("", result.stderr)
            invocations = (checkout / "engine-log").read_text().splitlines()

            self.assertEqual(["image", "run"], [shlex.split(line)[4] for line in invocations])

    def test_missing_inspection_output_kind_preserves_logged_attempt_and_blocks_worker(self):
        image = "sha256:" + "a" * 64

        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary, run_status=0)

            publish_image(checkout, "checker", image, "unix:///var/run/docker.sock")
            del environment["FAKE_INSPECT_OUTPUT"]

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                env=environment,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )

            self.assertEqual(1, result.returncode, msg=result.stderr)
            self.assertEqual("", result.stdout)
            invocations = (checkout / "engine-log").read_text().splitlines()

            self.assertEqual(["image"], [shlex.split(line)[4] for line in invocations])
            retained = [self.inspection_receipts(result.stderr)]

            self.assertEqual(b"", (retained[0] / "observed-id").read_bytes())
            self.assertIn(b"KeyError: 'FAKE_INSPECT_OUTPUT'", (retained[0] / "diagnostic").read_bytes())
            self.assertNotIn("KeyError", result.stderr)

    def test_repository_rejects_nonexact_observed_receipts_and_keeps_native_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            (checkout, environment) = self.checker_checkout(temporary)

            publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")

            for (suffix, expected_status) in (
                ("nul", 2),
                ("extra-lf", 2),
                ("missing-lf", 2),
                ("native-failure", 7),
                ("oversized", None),
                ("hang", 124),
            ):
                with self.subTest(suffix=suffix):
                    environment["FAKE_INSPECT_OUTPUT"] = suffix

                    result = subprocess.run(
                        ["bash", str(checkout / "tools/container.sh"), "test/repository"],
                        env=environment,
                        text=True,
                        capture_output=True,
                        check=False,
                    )

                    if expected_status is None:
                        self.assertNotEqual(result.returncode, 0, msg=result.stderr)
                    else:
                        self.assertEqual(expected_status, result.returncode, msg=result.stderr)

                    self.assertNotIn("private fixture diagnostic", result.stderr)

                    # Failed inspection is operator evidence after retirement;
                    # keep its literal private cause, not a live worker input.
                    retained = [self.inspection_receipts(result.stderr)]

                    evidence = retained[0]

                    self.assertTrue(evidence.is_dir())
                    self.assertFalse(evidence.is_symlink())
                    self.assertEqual(0o700, evidence.stat().st_mode & 0o777)
                    observed = evidence / "observed-id"
                    diagnostic = evidence / "diagnostic"

                    for receipt in (observed, diagnostic):
                        self.assertTrue(receipt.is_file())
                        self.assertFalse(receipt.is_symlink())
                        self.assertEqual(0o600, receipt.stat().st_mode & 0o777)
                        self.assertLessEqual(receipt.stat().st_size, 4096)

                    raw = observed.read_bytes()

                    if suffix == "oversized":
                        self.assertGreater(len(raw), 0)
                        self.assertEqual(b"x" * len(raw), raw)
                    else:
                        expected = {
                            "nul": ("sha256:" + "a" * 64).encode() + b"\0\n",
                            "extra-lf": ("sha256:" + "a" * 64).encode() + b"\n"
                                b"\n",
                            "missing-lf": ("sha256:" + "a" * 64).encode(),
                            "native-failure": b"",
                            "hang": b"",
                        }

                        self.assertEqual(expected[suffix], raw)

                    if suffix == "native-failure":
                        self.assertEqual(b"private fixture diagnostic\n", diagnostic.read_bytes())

                    observed.unlink()
                    diagnostic.unlink()
                    evidence.rmdir()
                    log = checkout / "engine-log"

                    self.assertEqual(1, len(log.read_text().splitlines()))
                    log.unlink()

    def test_required_source_links_reject_before_engine_or_print_grants(self):
        for (lane, names) in (
            ("test", ("tools", "tests", "nmrnet_inference", "nmrnet_provider")),
            ("test/repository", ("tools", "repository_checks", "Makefile", "nmrnet_provider")),
        ):
            for name in names:
                with self.subTest(lane=lane, name=name), tempfile.TemporaryDirectory() as temporary:
                    (checkout, environment) = self.checker_checkout(temporary)

                    publish_image(checkout, "checker", "sha256:" + "a" * 64, "unix:///var/run/docker.sock")
                    private = checkout / "private-input"

                    (checkout / name).rename(private)
                    (checkout / name).symlink_to(private, target_is_directory=private.is_dir())

                    for flags in ([], ["--print"]):
                        result = subprocess.run(
                            ["bash", str(checkout / "tools/container.sh"), *flags, lane],
                            env=environment,
                            text=True,
                            capture_output=True,
                            check=False,
                        )

                        self.assertEqual(2, result.returncode, msg=result.stderr)
                        self.assertIn("without a symlink", result.stderr)
                        self.assertEqual("", result.stdout)
                        self.assertFalse((checkout / "engine-log").exists())

    def test_download_requires_explicit_archive_and_only_writes_downloads(self):
        self.assertNotEqual(self.command("download").returncode, 0)
        self.assertNotEqual(self.command("download", "../weight.zip").returncode, 0)
        result = self.command("download", "weight.zip")

        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertIn("acquisition route: lo", result.stdout)
        arguments = shlex.split(result.stdout.split("Online worker: ", 1)[1])

        self.assertEqual(
            "docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff",
            arguments[0],
        )

        self.assertEqual(
            [
                "--read-only",
                "--env",
                "NMRNET_IN_CONTAINER=1",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--cpus",
                "2",
                "--memory",
                "512m",
                "--memory-swap",
                "512m",
                "--pids-limit",
                "64",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,noexec,size=64m",
                "--workdir",
                "/workspace",
            ],
            arguments[1:20],
        )

        self.assertNotIn("--network", arguments)
        self.assertNotIn("--user", arguments)
        self.assertEqual(28, arguments.index("--"))

        self.assertEqual(
            [
                "python3",
                "-B",
                "-m",
                "tools.artifacts",
                "download",
                "--declaration",
                "/inputs/release.json",
                "--directory",
                "/downloads",
                "--name",
                "weight.zip",
            ],
            arguments[arguments.index("--") + 1 :],
        )

        mounts = [arguments[i + 1] for (i, item) in enumerate(arguments) if item == "--mount"]

        self.assertEqual(
            {
                f"type=bind,src={Path.cwd()}/tmp/20000101-000000-000000_weights-download.in-progress/inputs/tools/artifacts.py,dst=/workspace/tools/artifacts.py,readonly",
                f"type=bind,src={Path.cwd()}/tmp/20000101-000000-000000_weights-download.in-progress/inputs/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly",
                f"type=bind,src={Path.cwd()}/tmp/20000101-000000-000000_weights-download.in-progress/inputs/artifacts/release.json,dst=/inputs/release.json,readonly",
                f"type=bind,src={Path.cwd()}/data/archives,dst=/downloads",
            },
            set(mounts),
        )

        self.assertEqual(4, len(mounts))
        self.assertNotIn("docker.sock", " ".join(mounts))
        writable = [mount for mount in mounts if not mount.endswith(",readonly")]

        self.assertEqual([f"type=bind,src={Path.cwd()}/data/archives,dst=/downloads"], writable)

    def test_ambient_archive_does_not_select_a_download(self):
        environment = {**os.environ, "ARCHIVE": "weight.zip", "NMRNET_NETWORK_INTERFACE_INPUT": "lo"}

        # silent-defaults: allow-pop-default -- Revoke forwarded selection so ambient ARCHIVE alone cannot select a download; proof=tests/test_launcher.py::LauncherTests.test_ambient_archive_does_not_select_a_download
        environment.pop("NMRNET_ARCHIVE_INPUT", None)

        result = subprocess.run(
            ["bash", "tools/container.sh", "--print", "download"],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(2, result.returncode)
        self.assertIn("make command line", result.stderr)
        self.assertEqual("", result.stdout)

    def test_check_lane_reads_downloads_offline(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary)

            for name in ("tools/artifacts.py", "tools/container_guard.py", "artifacts/release.json"):
                target = checkout / name

                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(Path(name).read_bytes())

            (checkout / "tools").mkdir(exist_ok=True)
            (checkout / "tools/container.sh").write_bytes(Path("tools/container.sh").read_bytes())

            (checkout / "tools/docker_client.sh").write_bytes(Path("tools/docker_client.sh").read_bytes())
            (checkout / "tools/docker.sh").write_bytes(Path("tools/docker.sh").read_bytes())

            (checkout / "tools/acquisition_interface.sh").write_bytes(
                Path("tools/acquisition_interface.sh").read_bytes()
            )

            (checkout / "data/archives").mkdir(parents=True)

            (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").parent.mkdir(
                parents=True,
                exist_ok=True
            )

            (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").write_bytes(
                Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes()
            )

            (checkout / "tools/operator_guidance.sh").write_bytes(Path("tools/operator_guidance.sh").read_bytes())

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "--print", "check"],
                env={
                    **os.environ,
                    "NMRNET_ARCHIVE_INPUT": "weight.zip",
                    "NMRNET_DOCKER_CONTEXT_INPUT": "test-local",
                    "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
                    "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
                    "NMRNET_SHARED_RUNTIME_IMAGE_INPUT": "sha256:" + "a" * 64,
                },
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(0, result.returncode, msg=result.stderr)
            arguments = shlex.split(result.stdout)

            self.assertIn("--offline", arguments)
            self.assertNotIn("--network", arguments)
            mounts = [arguments[i + 1] for (i, item) in enumerate(arguments) if item == "--mount"]

            self.assertEqual(4, len(mounts))
            self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
            self.assertIn("NMRNET_IN_CONTAINER=1", arguments)
            self.assertEqual("tools.artifacts", arguments[arguments.index("-m") + 1])

            self.assertIn(
                f"type=bind,src={checkout}/tmp/20000101-000000-000000_weights-check.in-progress/inputs/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly",
                mounts,
            )

            self.assertIn(
                f"type=bind,src={checkout}/tmp/20000101-000000-000000_weights-check.in-progress/inputs/tools/artifacts.py,dst=/workspace/tools/artifacts.py,readonly",
                mounts,
            )

    def test_symlink_staging_is_rejected_before_engine_access(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary)

            (checkout / "tools").mkdir()
            (checkout / "tools/container.sh").write_bytes(Path("tools/container.sh").read_bytes())

            (checkout / "tools/docker_client.sh").write_bytes(Path("tools/docker_client.sh").read_bytes())
            (checkout / "tools/docker.sh").write_bytes(Path("tools/docker.sh").read_bytes())

            (checkout / "tools/acquisition_interface.sh").write_bytes(
                Path("tools/acquisition_interface.sh").read_bytes()
            )

            (checkout / "data").symlink_to(checkout / "elsewhere", target_is_directory=True)

            (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").parent.mkdir(
                parents=True,
                exist_ok=True
            )

            (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").write_bytes(
                Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes()
            )

            (checkout / "make/bootstrap/acquisition/tools/operator.sh").write_bytes(
                Path("make/bootstrap/acquisition/tools/operator.sh").read_bytes()
            )

            (checkout / "tools/operator_guidance.sh").write_bytes(Path("tools/operator_guidance.sh").read_bytes())

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "--print", "download"],
                env={**os.environ, "NMRNET_ARCHIVE_INPUT": "weight.zip", "NMRNET_NETWORK_INTERFACE_INPUT": "lo"},
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("without a symlink", result.stderr)

    def test_extract_reads_selected_inputs_offline_and_only_writes_prepared(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary)

            for name in ("tools/artifacts.py", "tools/container_guard.py", "artifacts/release.json"):
                target = checkout / name

                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(Path(name).read_bytes())

            (checkout / "tools").mkdir(exist_ok=True)
            (checkout / "tools/container.sh").write_bytes(Path("tools/container.sh").read_bytes())

            (checkout / "tools/docker_client.sh").write_bytes(Path("tools/docker_client.sh").read_bytes())
            (checkout / "tools/docker.sh").write_bytes(Path("tools/docker.sh").read_bytes())
            (checkout / "data/archives").mkdir(parents=True)

            (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").parent.mkdir(
                parents=True,
                exist_ok=True
            )

            (checkout / "make/bootstrap/acquisition/tools/inference_native.sh").write_bytes(
                Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes()
            )

            (checkout / "tools/operator_guidance.sh").write_bytes(Path("tools/operator_guidance.sh").read_bytes())
            (checkout / "artifacts").mkdir(exist_ok=True)
            (checkout / "artifacts/weight.selection.json").write_text("{}")

            result = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "--print", "extract"],
                env={
                    **os.environ,
                    "NMRNET_ARCHIVE_INPUT": "weight.zip",
                    "NMRNET_DOCKER_CONTEXT_INPUT": "test-local",
                    "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
                    "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
                    "NMRNET_SHARED_RUNTIME_IMAGE_INPUT": "sha256:" + "a" * 64,
                },
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(0, result.returncode, msg=result.stderr)
            arguments = shlex.split(result.stdout)

            self.assertIn("--offline", arguments)
            self.assertNotIn("--network", arguments)
            mounts = [arguments[i + 1] for (i, item) in enumerate(arguments) if item == "--mount"]

            self.assertEqual(6, len(mounts))
            writable = [mount for mount in mounts if not mount.endswith(",readonly")]

            self.assertEqual([f"type=bind,src={checkout}/data/prepared,dst=/prepared"], writable)
            self.assertIn(f"type=bind,src={checkout}/data/archives,dst=/downloads,readonly", mounts)

            self.assertIn(
                f"type=bind,src={checkout}/tmp/20000101-000000-000000_weights-extract.in-progress/inputs/artifacts/weight.selection.json,dst=/inputs/selection.json,readonly",
                mounts,
            )

            self.assertEqual("/prepared/weight", arguments[arguments.index("--output") + 1])
            (checkout / "data/prepared").symlink_to(checkout / "elsewhere", target_is_directory=True)

            denied = subprocess.run(
                ["bash", str(checkout / "tools/container.sh"), "--print", "extract"],
                env={
                    **os.environ,
                    "NMRNET_ARCHIVE_INPUT": "weight.zip",
                    "NMRNET_DOCKER_CONTEXT_INPUT": "test-local",
                    "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
                    "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
                    "NMRNET_SHARED_RUNTIME_IMAGE_INPUT": "sha256:" + "a" * 64,
                },
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("without a symlink", denied.stderr)


if __name__ == "__main__":
    if Path(sys.argv[0]).name == "cmp":
        marker = Path(os.environ["RETIREMENT_SIGNAL_MARKER"])

        if any(argument.endswith("/inputs/acquisition-retired") for argument in sys.argv[1:]) and not marker.exists():
            result = subprocess.run(["/usr/bin/cmp", *sys.argv[1:]], close_fds=False, check=False)

            marker.write_text("signal after controller join\n")
            os.kill(os.getppid(), signal.SIGTERM)
            raise SystemExit(result.returncode)

        os.execv("/usr/bin/cmp", ["cmp", *sys.argv[1:]])
    elif Path(sys.argv[0]).name == "docker":
        from tools.container_guard import require_container

        require_container()
        arguments = sys.argv[1:]

        if (arguments[:1] != ["--config"]) or (arguments[2:4] != ["--host", "unix:///var/run/docker.sock"]):
            raise SystemExit(97)

        with Path(os.environ["ENGINE_LOG"]).open("a") as output:
            output.write(" ".join(arguments) + "\n")

        if "FAKE_CHECK_LEASE_DIR" in os.environ:
            probe = subprocess.run(["flock", "-n", "-x", os.environ["FAKE_CHECK_LEASE_DIR"], "true"], check=False)

            if probe.returncode == 0:
                raise SystemExit(98)

        if arguments[4:6] == ["image", "inspect"]:
            output = os.environ["OBSERVED_IMAGE"].encode("ascii")
            kind = os.environ["FAKE_INSPECT_OUTPUT"]

            if kind == "native-failure":
                sys.stderr.write("private fixture diagnostic" + "\n")
                raise SystemExit(7)

            if kind == "hang":
                import time

                time.sleep(60)

            if kind == "oversized":
                output = b"x" * 100000

            # silent-defaults: allow-contract -- Named malformed modes select NUL, extra or missing LF; other modeled output keeps the ordinary single LF; proof=tests/test_launcher.py::LauncherTests.test_repository_rejects_nonexact_observed_receipts_and_keeps_native_failure
            suffix = {
                "nul": b"\0\n",
                "extra-lf": b"\n"
                b"\n",
                "missing-lf": b""
            }.get(kind, b"\n")

            sys.stdout.buffer.write(output + suffix)
            sys.stdout.buffer.flush()
        elif arguments[4:5] == ["run"]:
            raise SystemExit(int(os.environ["FAKE_RUN_STATUS"]))
        else:
            raise SystemExit(97)
    else:
        unittest.main()
