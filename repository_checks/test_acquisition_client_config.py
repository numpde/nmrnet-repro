#!/usr/bin/env python3
"""Observe acquisition CLI ownership with finite clients inside the checker.

The actual shared native helper owns local lifetime. These cases exercise raw
CID/stdout admission, private client state and public pipe cancellation without
accessing an engine, starting a real proxy or transferring scientific inputs.
"""

from tools.container_guard import require_container

require_container()

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path

from repository_checks.fixtures.containers.engine_log import read_engine_calls
from repository_checks.fixtures.containers.fixture import LauncherFixture
from repository_checks.quality.sources import ROOT


class AcquisitionClientTests(unittest.TestCase):
    def test_real_runner_preserves_worker_result_and_retires_its_three_roles(self):
        receipt = self.root / "scope-retired"

        result = self.fixture.run(
            "acquisition_run.sh",
            "--retired-receipt",
            str(receipt),
            "--image",
            self.worker_image,
            "--",
            "--read-only",
            "--",
            "python3",
            "-c",
            "pass",
            additions=self.environment
            | {
                "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                "NMRNET_FAKE_IDENTITY_OWNER": "1200 1300",
                "NMRNET_FAKE_WORKER_STATUS": "17",
                "NMRNET_FAKE_WORKER_STDOUT": "worker bytes\n",
                "NMRNET_FAKE_WORKER_STDERR": "worker diagnostic\n",
            },
        )

        self.assertEqual(17, result.returncode, msg=result.stderr)
        self.assertEqual("worker bytes\n", result.stdout)
        self.assertEqual("worker diagnostic\n", result.stderr)
        self.assertEqual("retired\n", receipt.read_text())
        identity = (self.root / "identity-calls").read_bytes().split(b"\0")

        self.assertEqual(16, len(identity))
        self.assertEqual([b"", b""], identity[-2:])

        self.assertEqual(
            [
                "-I",
                "-S",
                "-B",
                str(self.root / "make/bootstrap/acquisition/acquisition_tool/identity.py"),
                "--endpoint",
                "unix:///var/run/docker.sock",
                "--image",
                self.bootstrap_image,
                "--host-uid",
                "1000",
                "--host-gid",
                "1000",
                "--retired-receipt",
            ],
            [
                value.decode()
                for value in identity[:-3]
            ],
        )

        self.assertEqual("retired", Path(identity[-3].decode()).name)
        self.assertFalse(Path(identity[-3].decode()).exists())
        calls = self.fixture.calls()
        creates = [call["arguments"] for call in calls if call["arguments"][:1] == ["create"]]

        self.assertEqual(
            ["gateway", "relay", "worker-1"],
            [
                Path(command[command.index("--cidfile") + 1]).parent.name
                for command in creates
            ],
        )

        self.assertEqual(
            ["host", "none", "container:" + "2" * 64],
            [
                command[command.index("--network") + 1]
                for command in creates
            ]
        )

        self.assertTrue(all((command[command.index("--user") + 1] == "1200:1300") for command in creates))

        self.assertEqual(
            ["3" * 64, "2" * 64, "1" * 64],
            [
                call["arguments"][-1]
                for call in calls
                if call["arguments"][:1] == ["rm"]
            ]
        )

        self.assertEqual({}, json.loads((self.root / "acquisition-containers.json").read_text()))
        self.assertTrue(all(not Path(call["client_config"]["path"]).parent.exists() for call in calls))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = LauncherFixture(self.root)

        self.addCleanup(self.fixture.dispose)
        self.retained = set()

        self.addCleanup(self._remove_retained)
        self.observed = {}

        self.environment = self.fixture.environment | {
            "NMRNET_NETWORK_INTERFACE_INPUT": "lo",
            "NMRNET_ACQUISITION_FIXTURE_ROOT": str(self.root),
        }

        image = "docker.io/library/python"
        worker_version = "3.14.10-slim-bookworm"
        worker_sha = "59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff"
        self.worker_image = f"{image}:{worker_version}@sha256:{worker_sha}"
        self.bootstrap_image = (
            "docker.io/library/python:3.12.12-slim-bookworm@sha256:"
            "593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c"
        )

    def _intercept(self, *names):
        for name in names:
            (self.root / "bin" / name).symlink_to(Path(__file__).resolve())

    def _remove_retained(self):
        for path in self.retained:
            subprocess.run(["/bin/rm", "-rf", "--", str(path)], check=True)

    def _remember(self, stderr=""):
        for path in re.findall(r"/tmp/nmrnet-(?:docker-client|inference-native|preflight|proxy)\.[A-Za-z0-9]+", stderr):
            self.retained.add(Path(path))

        for call in self.fixture.calls():
            if call["client_config"] is not None:
                self.retained.add(Path(call["client_config"]["path"]).parent)

            if call["arguments"][:1] == ["create"]:
                values = call["arguments"]

                self.retained.add(Path(values[values.index("--cidfile") + 1]).parent)

    def caller(self, *arguments, additions=None):
        # silent-defaults: allow-contract -- Omitted additions supply no per-call overrides; supplied entries override the fixture environment; proof=repository_checks/test_acquisition_client_config.py::AcquisitionClientTests.test_every_engine_phase_uses_private_client_and_preserves_live_worker_bytes
        result = self.fixture.run("docker.sh", *arguments, additions=self.environment | (additions or {}))

        self._remember(result.stderr)

        return result

    def _anchor(self, group, parent):
        try:
            arguments = Path("/proc", str(group), "cmdline").read_bytes().split(b"\0")

            if (
                (os.getsid(group) == parent) and
                (len(arguments) >= 6) and
                (arguments[:2] == [b"bash", b"-c"]) and
                (
                    b"receipt=$1 parent=$2 budget=$3 timed_program=$4 deadline_signal=$5 grace=$6; shift 6"
                    in arguments[2]
                ) and
                (arguments[5] == str(parent).encode())
            ):
                return arguments
        except (FileNotFoundError, ProcessLookupError):
            return None

        return None

    def _observe_client(self, process, path):
        deadline = time.monotonic() + 15

        while not path.exists() and (time.monotonic() < deadline):
            time.sleep(0.01)

        self.assertTrue(path.exists(), msg="actual finite client did not publish its phase")
        identifier = int(path.read_text().splitlines()[-1])
        group = os.getpgid(identifier)

        self.assertIsNotNone(self._anchor(group, process.pid))

        # silent-defaults: allow-contract -- Initialize a caller registry only after its live native anchor matches; rescue rechecks each recorded anchor before admitting it; proof=repository_checks/test_acquisition_client_config.py::AcquisitionClientTests.test_scope_attach_interrupt_finishes_without_draining_full_stderr
        self.observed.setdefault(process.pid, set()).add(group)

        return identifier

    def _rescue(self, process):
        if process.returncode is not None:
            return

        # Preserve the unreaped caller identity while positively observing its
        # death, then admit ONLY anchors already observed for this exact caller.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)

        deadline = time.monotonic() + 3

        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
            self.assertLess(time.monotonic(), deadline, msg="failed-probe caller death was not observed")
            time.sleep(0.01)

        admitted = set()
        paths = set()

        # silent-defaults: allow-contract -- An absent caller entry supplies no previously observed anchors to admit; each recorded anchor is rechecked before rescue; proof=repository_checks/test_acquisition_client_config.py::AcquisitionClientTests.test_scope_attach_interrupt_finishes_without_draining_full_stderr
        for group in self.observed.get(process.pid, set()):
            arguments = self._anchor(group, process.pid)

            if arguments is not None:
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)
                    admitted.add(group)
                    paths.add(Path(arguments[4].decode()).parent)

        for group in admitted:
            while True:
                try:
                    os.killpg(group, 0)
                except ProcessLookupError:
                    break

                self.assertLess(time.monotonic(), deadline, msg="failed-probe admitted group did not retire")
                time.sleep(0.01)

        process.communicate(timeout=3)
        self.retained.update(paths)
        self._remember()

    def _start_command(self, command, additions, *, full_stderr):
        read_descriptor = None
        prefill = b""
        stderr = subprocess.PIPE

        if full_stderr:
            (read_descriptor, stderr) = os.pipe()

            self.addCleanup(os.close, read_descriptor)
            os.set_blocking(stderr, False)

            while True:
                try:
                    count = os.write(stderr, b"z" * 4096)
                    prefill += b"z" * count
                except BlockingIOError:
                    break

            os.set_blocking(stderr, True)

        process = subprocess.Popen(
            command,
            env=self.environment | additions,
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=stderr,
            start_new_session=True,
        )

        if full_stderr:
            os.close(stderr)

        self.addCleanup(self._rescue, process)

        return (process, read_descriptor, prefill)

    def _finish_full_pipe(self, process, descriptor, prefill, interrupt, status):
        process.send_signal(interrupt)

        # No byte is drained before the sole signal has completed the caller.
        self.assertEqual(status, process.wait(timeout=5))

        (stdout, _) = process.communicate(timeout=3)

        self.assertEqual(b"", stdout)
        os.set_blocking(descriptor, False)
        drained = b""

        while True:
            chunk = os.read(descriptor, 65536)

            if not chunk:
                break

            drained += chunk

        self.assertEqual(prefill, drained, msg="actual cancellation started another public reporter")
        self._remember()

    def _observe_reporter(self, process, expected):
        deadline = time.monotonic() + 5

        while time.monotonic() < deadline:
            children = Path("/proc", str(process.pid), "task", str(process.pid), "children").read_text().split()

            for child in children:
                group = int(child)

                if self._anchor(group, process.pid) is None:
                    continue

                # silent-defaults: allow-contract -- Register only a verified caller anchor; rescue verifies it again before acting; proof=repository_checks/test_acquisition_client_config.py::AcquisitionClientTests.test_scope_cleanup_report_sigint_before_stderr_drain
                self.observed.setdefault(process.pid, set()).add(group)

                try:
                    publishers = Path("/proc", child, "task", child, "children").read_text().split()
                    frontier = publishers[:]

                    for _ in range(2):
                        frontier = [
                            descendant
                            for intermediary in frontier
                            for descendant in Path("/proc", intermediary, "task", intermediary, "children")
                            .read_text()
                            .split()
                        ]

                        publishers.extend(frontier)

                    for publisher in publishers:
                        arguments = Path("/proc", publisher, "cmdline").read_bytes().split(b"\0")

                        if (
                            (arguments == expected) and
                            (
                                Path("/proc", publisher, "wchan").read_text().strip()
                                in {
                                    "pipe_write",
                                    "anon_pipe_write",
                                }
                            )
                        ):
                            self.assertEqual(group, os.getpgid(int(publisher)))
                            self.assertEqual(process.pid, os.getsid(int(publisher)))

                            return int(publisher)
                except (FileNotFoundError, ProcessLookupError):
                    continue

            time.sleep(0.01)

        raise self.failureException("actual fixed cleanup publisher did not block on the unread pipe")

    def test_print_and_inert_admission_do_not_prepare_client(self):
        ambient = self.root / "ambient-owner"

        ambient.mkdir()

        for arguments in (
            ("check-interface",),
            ("require-images",),
            ("--print", "require-images", "sha256:" + "b" * 64),
            ("--print", "--pool-owner", "1000:1000", "map-owner", self.worker_image),
        ):
            with self.subTest(arguments=arguments):
                result = self.caller(*arguments, additions={"docker_client_directory": str(ambient)})

                self.assertEqual(0, result.returncode, msg=result.stderr)
                self.assertFalse(self.fixture.calls())
                self.assertTrue(ambient.is_dir())

        self.assertIn("image inspect", self.caller("--print", "require-images", "sha256:" + "b" * 64).stdout)

    def test_unavailable_image_reports_preflight_uncertainty(self):
        result = self.caller("require-images", self.worker_image, additions={"NMRNET_FAKE_INSPECT_STATUS": "1"})

        self.assertEqual(2, result.returncode)
        self.assertIn("inspection status 1", result.stderr)
        self.assertIn("does not show whether the image is absent or the Docker daemon is unavailable", result.stderr)
        self.assertIn("preload it through an independently interface-bound process", result.stderr)

        self.assertEqual(
            [["image", "inspect", self.worker_image]],
            [
                call["arguments"]
                for call in self.fixture.calls()
            ]
        )

    def test_python_base_download_print_needs_no_interface_or_existing_image(self):
        result = self.fixture.run("container.sh", "--print", "download-base-image")

        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertEqual("", result.stderr)
        self.assertEqual(1, len(result.stdout.splitlines()))
        self.assertEqual(["image", "pull", self.worker_image], shlex.split(result.stdout)[-3:])
        self.assertFalse(self.fixture.calls())
        invalid = self.fixture.run("container.sh", "download-base-image", "unexpected")

        self.assertEqual(2, invalid.returncode)
        self.assertFalse(self.fixture.calls())

    def test_python_base_download_preserves_failure_and_keeps_daemon_effects(self):
        for status in (0, 37):
            with self.subTest(status=status):
                result = self.fixture.run(
                    "container.sh",
                    "download-base-image",
                    additions={"NMRNET_FAKE_ENGINE_STATUS": str(status)}
                )

                self.assertEqual(status, result.returncode, msg=result.stderr)

                if status:
                    self.assertIn("registry transfer failed", result.stderr)
                    self.assertIn("Docker may retain", result.stderr)
                    self.assertIn("packages/base-images/python/download", result.stderr)
                else:
                    self.assertIn("make packages/wheelhouse", result.stderr)

        for call in self.fixture.calls():
            self.assertEqual(["image", "pull", self.worker_image], call["arguments"])
            self.assertEqual([], call["client_config"]["entries"])
            self.assertFalse(Path(call["client_config"]["path"]).parent.exists())

    def test_python_base_download_make_target_works_without_interface_selection(self):
        result = subprocess.run(
            ["make", "--no-print-directory", "packages/base-images/python/download", "DOCKER_CONTEXT=fixture-local"],
            cwd=self.root,
            env=self.fixture.environment,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )

        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertEqual([["image", "pull", self.worker_image]], [call["arguments"] for call in self.fixture.calls()])

    def test_scope_success_note_requires_worker_success_and_retirement(self):
        note = "Next, build the image."
        payload = '{"fixture":"complete"}\n'

        for (worker_status, failed_role, receipt_name) in (
            ("0", "", "success"),
            ("37", "", "worker-failed"),
            ("0", "worker-1", "removal-failed"),
        ):
            with self.subTest(worker=worker_status, removal=failed_role):
                receipt = self.root / receipt_name
                before = len(self.fixture.calls())

                result = self.fixture.run(
                    "acquisition_run.sh",
                    "--retired-receipt",
                    str(receipt),
                    "--success-note",
                    note,
                    "--image",
                    self.worker_image,
                    "--",
                    "--read-only",
                    "--",
                    "python3",
                    "-c",
                    "pass",
                    additions=self.environment
                    | {
                        "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                        "NMRNET_FAKE_WORKER_STATUS": worker_status,
                        "NMRNET_FAKE_ACQ_REMOVE_FAIL": failed_role,
                        "NMRNET_FAKE_WORKER_STDOUT": payload,
                    },
                    timeout=30,
                )

                self._remember(result.stderr)
                self.assertEqual(payload, result.stdout)
                self.assertEqual((worker_status == "0") and (not failed_role), result.returncode == 0)
                self.assertEqual(result.returncode == 0, note in result.stderr)
                self.assertEqual(not failed_role, receipt.exists())

                if not failed_role:
                    self.assertEqual("retired\n", receipt.read_text())

                if failed_role:
                    self.assertIn("Cannot confirm acquisition retirement", result.stderr)
                    calls = self.fixture.calls()[before:]
                    create = [call["arguments"] for call in calls if call["arguments"][:1] == ["create"]][-1]

                    self.retained.add(Path(create[create.index("--cidfile") + 1]).parent.parent)
                    registry = json.loads((self.root / "acquisition-containers.json").read_text())

                    self.assertEqual({"1" * 64, "2" * 64, "3" * 64}, set(registry))
                    self.assertEqual(1, sum((call["arguments"] == ["rm", "--force", "3" * 64]) for call in calls))

    def test_every_engine_phase_uses_private_client_and_preserves_live_worker_bytes(self):
        poison = self.root / "poison"

        poison.mkdir()
        (poison / "config.json").write_text('{"proxies":{"default":{"httpsProxy":"private-poison"}}}')

        forbidden = (
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_TLS",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "DOCKER_CONFIG",
            "DOCKER_AUTH_CONFIG",
            "DOCKER_CUSTOM_HEADERS",
            "DOCKER_API_VERSION",
            "DOCKER_DEFAULT_PLATFORM",
            "BUILDX_BUILDER",
            "BUILDX_CONFIG",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
        )

        for status in (0, 37, 143):
            with self.subTest(status=status):
                result = self.fixture.run(
                    "acquisition_run.sh",
                    "--image",
                    self.worker_image,
                    "--",
                    "--read-only",
                    "--",
                    "python3",
                    "-c",
                    "pass",
                    additions=self.environment
                    | dict.fromkeys(forbidden, "private-poison")
                    | {
                        "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                        "DOCKER_CONFIG": str(poison),
                        "DOCKER_BUILDKIT": "0",
                        "NMRNET_FAKE_WORKER_STATUS": str(status),
                        "NMRNET_FAKE_WORKER_STDOUT": "live worker output\n",
                        "NMRNET_FAKE_WORKER_STDERR": "live worker error\n",
                    },
                )

                self.assertEqual(status, result.returncode, msg=result.stderr)
                self.assertEqual("live worker output\n", result.stdout)
                self.assertEqual("live worker error\n", result.stderr)
                worker = [call["arguments"] for call in self.fixture.calls() if call["arguments"][:1] == ["create"]][-1]

                self.assertIn("--read-only", worker)
                self.assertEqual([self.worker_image, "python3", "-c", "pass"], worker[-4:])

        for call in self.fixture.calls():
            configuration = call["client_config"]

            self.assertEqual([], configuration["entries"])
            self.assertEqual(0o700, configuration["mode"])
            self.assertEqual(os.getuid(), configuration["uid"])
            self.assertEqual("directory", configuration["kind"])
            self.assertEqual("1", call["environment"]["DOCKER_BUILDKIT"])
            self.assertTrue(set(forbidden).isdisjoint(call["environment"]))
            self.assertFalse(Path(configuration["path"]).parent.exists())

        self.assertTrue((poison / "config.json").is_file())

    def test_silent_preflight_status_keeps_private_cause_after_config_cleanup(self):
        allocation = (
            '() { local selected; if selected=$(command mktemp "$@"); then :; else return "$?"; fi; '
            'if [[ $# == 2 && "$1" == -d && "$2" == /tmp/nmrnet-preflight.XXXXXXXX ]]; then '
            'printf "%s\\n" "$selected" > "$NMRNET_ACQUISITION_SCRATCH_OBSERVATION"; fi; '
            'printf "%s\\n" "$selected"; }'
        )

        observation = self.root / "preflight-scratch"
        canary = "private-preflight-native-cause"

        for status in (130, 143):
            with self.subTest(status=status):
                observation.unlink(missing_ok=True)
                before = len(self.fixture.calls())

                result = self.caller(
                    "require-images",
                    "sha256:" + "b" * 64,
                    additions={
                        "BASH_FUNC_mktemp%%": allocation,
                        "NMRNET_ACQUISITION_SCRATCH_OBSERVATION": str(observation),
                        "NMRNET_FAKE_INSPECT_STATUS": str(status),
                        "NMRNET_FAKE_INSPECT_PRIVATE_ERROR": canary,
                    },
                )

                self.assertEqual(status, result.returncode)
                self.assertEqual("", result.stdout)
                self.assertEqual("", result.stderr)
                scratch = Path(observation.read_text().strip())

                self.assertEqual(Path("/tmp"), scratch.parent)
                self.assertTrue(scratch.name.startswith("nmrnet-preflight."))
                self.retained.add(scratch)
                self.assertEqual(0o700, scratch.stat().st_mode & 0o777)
                diagnostic = scratch / "preload-1.stderr"

                self.assertTrue(diagnostic.is_file())
                self.assertFalse(diagnostic.is_symlink())
                self.assertEqual(0o600, diagnostic.stat().st_mode & 0o777)
                self.assertEqual((canary + "\n").encode(), diagnostic.read_bytes())
                calls = self.fixture.calls()[before:]

                self.assertEqual([["image", "inspect", "sha256:" + "b" * 64]], [call["arguments"] for call in calls])
                self.assertFalse(Path(calls[0]["client_config"]["path"]).parent.exists())

    def test_scope_readiness_stopped_reports_stopped(self):
        self._scope_readiness_failure("stopped", "0", "container stopped before becoming ready", 1)

    def test_scope_readiness_inspection_failure_does_not_report_stopped(self):
        self._scope_readiness_failure("inspect-failed", "23", "container running state could not be verified", 1)

    def test_scope_readiness_malformed_state_does_not_report_stopped(self):
        self._scope_readiness_failure("malformed", "0", "container running state could not be verified", 1)

    def test_scope_readiness_exhaustion_collects_logs_before_removal(self):
        self._scope_readiness_failure("exhausted", "37", "container did not become ready after 100 checks", 100)

    def _scope_readiness_failure(self, scenario, log_status, reason, polls):
        retired = self.root / "scope-retired"

        result = self.fixture.run(
            "acquisition_run.sh",
            "--retired-receipt",
            str(retired),
            "--image",
            self.worker_image,
            "--",
            "--read-only",
            "--",
            "python3",
            "-c",
            "pass",
            additions=self.environment
            | {
                "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                "NMRNET_FAKE_ACQ_READINESS_ROLE": "gateway",
                "NMRNET_FAKE_ACQ_READINESS_SCENARIO": scenario,
                "NMRNET_FAKE_ACQ_READINESS_LOG_STATUS": log_status,
            },
            timeout=90,
        )

        calls = self.fixture.calls()
        arguments = [call["arguments"] for call in calls]
        create = next(call for call in arguments if call[:1] == ["create"])
        scratch = Path(create[create.index("--cidfile") + 1]).parent.parent

        self.retained.add(scratch)
        self.assertEqual(2, result.returncode, msg=result.stderr)
        self.assertEqual("", result.stdout)
        self.assertIn(reason, result.stderr)

        if scenario in {"inspect-failed", "malformed"}:
            self.assertNotIn("stopped before becoming ready", result.stderr)

        if scenario == "inspect-failed":
            self.assertIn("inspect status 37", result.stderr)

        if log_status != "0":
            self.assertIn(f"logs (status {log_status})", result.stderr)

        self.assertNotIn("private container", result.stderr)
        self.assertNotIn("private inspect cause", result.stderr)
        self.assertNotIn("private malformed state", result.stderr)
        inspect = ["inspect", "--format", "{{.State.Running}}", "1" * 64]
        logs = ["logs", "--tail", "80", "1" * 64]
        remove = ["rm", "--force", "1" * 64]

        self.assertEqual(polls, arguments.count(inspect))
        self.assertEqual(1, arguments.count(logs))
        self.assertEqual(1, arguments.count(remove))
        self.assertLess(arguments.index(logs), arguments.index(remove))
        evidence = scratch / "gateway"

        state = {
            "stopped": b"false\n",
            "inspect-failed": b"",
            "malformed": b"private malformed state\n",
            "exhausted": b"true\n",
        }

        self.assertEqual(state[scenario], (evidence / "state").read_bytes())

        # silent-defaults: allow-contract -- Only the inspect-failed scenario emits the private inspect cause; other scenarios retain empty inspect stderr.
        expected_error = b"private inspect cause\n" if scenario == "inspect-failed" else b""

        self.assertEqual(expected_error, (evidence / "state.stderr").read_bytes())
        self.assertEqual(b"private container stdout\n", (evidence / "logs").read_bytes())
        self.assertEqual(b"private container stderr\n", (evidence / "logs.stderr").read_bytes())
        self.assertEqual((log_status + "\n").encode(), (evidence / "log-status").read_bytes())
        self.assertEqual(0o700, scratch.stat().st_mode & 0o777)

        for name in ("state", "state.stderr", "logs", "logs.stderr", "log-status"):
            self.assertEqual(0o600, (evidence / name).stat().st_mode & 0o777)

        self.assertEqual("retired\n", retired.read_text())
        self.assertEqual({}, json.loads((self.root / "acquisition-containers.json").read_text()))
        self.assertTrue(all(not Path(call["client_config"]["path"]).parent.exists() for call in calls))

    def test_scope_removal_startup_failure_retains_all_roles(self):
        self._intercept("mv")
        receipt = self.root / "scope-retired"

        result = self.fixture.run(
            "acquisition_run.sh",
            "--retired-receipt",
            str(receipt),
            "--success-note",
            "unexpected success",
            "--image",
            self.worker_image,
            "--",
            "--read-only",
            "--",
            "python3",
            "-c",
            "pass",
            additions=self.environment
            | {
                "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                "NMRNET_FAKE_WORKER_STATUS": "0",
                "NMRNET_ACQUISITION_READY_FAULT": "scope-removal",
            },
            timeout=55,
        )

        calls = self.fixture.calls()
        creates = [call["arguments"] for call in calls if call["arguments"][:1] == ["create"]]
        scratch = Path(creates[0][creates[0].index("--cidfile") + 1]).parent.parent

        self.retained.add(scratch)
        self.retained.add(Path(calls[-1]["client_config"]["path"]).parent)
        self.assertNotEqual(0, result.returncode)
        self.assertTrue((self.root / "ready-fault").is_file(), msg=result.stderr)
        self.assertIn("Cannot confirm acquisition retirement", result.stderr)
        self.assertNotIn("unexpected success", result.stdout + result.stderr)
        self.assertFalse(receipt.exists())
        registry = json.loads((self.root / "acquisition-containers.json").read_text())

        self.assertEqual(["1" * 64, "2" * 64, "3" * 64], list(registry))
        self.assertFalse(any((call["arguments"][0] in {"rm", "ps"}) for call in calls))

        self.assertEqual(
            ["inspect", "--format", "{{.State.Running}} {{.State.ExitCode}}", "3" * 64],
            calls[-1]["arguments"]
        )

        for role in ("gateway", "relay", "worker-1"):
            self.assertTrue((scratch / role / "cid").is_file())
            self.assertTrue((scratch / role / "stdout").is_file())

        self.assertTrue(Path(calls[-1]["client_config"]["path"]).is_dir())

    def test_ordinary_post_start_corruption_still_reports_cause_even_at_status143(self):
        retired = self.root / "scope-retired"

        result = self.fixture.run(
            "acquisition_run.sh",
            "--retired-receipt",
            str(retired),
            "--image",
            self.worker_image,
            "--",
            "--read-only",
            "--",
            "python3",
            "-c",
            "pass",
            additions=self.environment
            | {
                "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                "NMRNET_FAKE_CORRUPT_COMPLETED_WORKER_RECEIPT": "damaged-started-worker",
                "NMRNET_FAKE_WORKER_STATUS": "143",
            },
            timeout=30,
        )

        self._remember(result.stderr)
        self.assertEqual(143, result.returncode, msg=result.stderr)
        self.assertNotIn("Acquisition was interrupted", result.stderr)
        self.assertTrue((self.root / "attach-completed").is_file())

        self.assertIn(
            "Cannot remove acquisition worker-1: its container identity no longer matches its creation receipt.",
            result.stderr,
        )

        self.assertIn("Acquisition worker-1 completed with status 143; its removal also failed.", result.stderr)
        self.assertIn("Cannot confirm acquisition retirement", result.stderr)
        self.assertEqual([], [call["arguments"] for call in self.fixture.calls() if call["arguments"][0] == "rm"])
        receipt = Path((self.root / "worker-cid-path").read_text())

        self.retained.add(receipt.parent.parent)
        self.assertEqual(b"damaged-started-worker\n", receipt.read_bytes())
        self.assertEqual(("3" * 64 + "\n").encode(), (receipt.parent / "stdout").read_bytes())
        self.assertFalse(retired.exists())

        self.assertEqual(
            {"1" * 64, "2" * 64, "3" * 64},
            set(json.loads((self.root / "acquisition-containers.json").read_text()))
        )

        self.assertTrue(Path(self.fixture.calls()[-1]["client_config"]["path"]).is_dir())

    def test_scope_attach_interrupt_finishes_without_draining_full_stderr(self):
        receipt = self.root / "scope-retired"

        command = [
            "bash",
            str(self.root / "tools/acquisition_run.sh"),
            "--retired-receipt",
            str(receipt),
            "--image",
            self.worker_image,
            "--",
            "--read-only",
            "--",
            "python3",
            "-c",
            "pass",
        ]

        (process, descriptor, prefill) = self._start_command(
            command,
            {"NMRNET_FAKE_ACQUISITION_SCOPE": "1", "NMRNET_FAKE_HOLD_ATTACH": "1"},
            full_stderr=True,
        )

        client = self._observe_client(process, self.root / "attach-ready")
        group = os.getpgid(client)
        calls = self.fixture.calls()
        create = next(call["arguments"] for call in calls if call["arguments"][:1] == ["create"])
        scratch = Path(create[create.index("--cidfile") + 1]).parent.parent

        self.retained.add(scratch)
        self._finish_full_pipe(process, descriptor, prefill, signal.SIGINT, 130)
        self.assertEqual(str(client), (self.root / "attach-retired").read_text())
        self.assertFalse(Path("/proc", str(client)).exists())
        self.assertFalse(Path("/proc", str(group)).exists())
        calls = self.fixture.calls()

        self.assertEqual(
            [
                ["rm", "--force", value * 64]
                for value in ("3", "2", "1")
            ],
            [
                call["arguments"]
                for call in calls
                if call["arguments"][0] == "rm"
            ],
        )

        self.assertEqual({}, json.loads((self.root / "acquisition-containers.json").read_text()))
        self.assertEqual("retired\n", receipt.read_text())
        self.assertFalse(scratch.exists())
        self.assertTrue(all(not Path(call["client_config"]["path"]).parent.exists() for call in calls))

    def test_scope_cleanup_report_sighup_before_stderr_drain(self):
        self._scope_cleanup_report_signal(signal.SIGHUP)

    def test_scope_cleanup_report_sigint_before_stderr_drain(self):
        self._scope_cleanup_report_signal(signal.SIGINT)

    def test_scope_cleanup_report_sigterm_before_stderr_drain(self):
        self._scope_cleanup_report_signal(signal.SIGTERM)

    def _scope_cleanup_report_signal(self, interrupt):
        owner = (self.root / "make/bootstrap/acquisition/acquisition_tool/owner.sh").read_text()
        marker = "python3 -I -S -B -c '\n"

        self.assertEqual(1, owner.count(marker))
        program = ("\n" + owner.split(marker)[1].split('\' "$_acq_diagnostic"', 1)[0]).encode()

        (self.root / "attach-completed").unlink(missing_ok=True)
        receipt = self.root / f"scope-retired-{interrupt.value}"

        command = [
            "bash",
            str(self.root / "tools/acquisition_run.sh"),
            "--retired-receipt",
            str(receipt),
            "--image",
            self.worker_image,
            "--",
            "--read-only",
            "--",
            "python3",
            "-c",
            "pass",
        ]

        before = len(self.fixture.calls())

        (process, descriptor, prefill) = self._start_command(
            command,
            {
                "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                "NMRNET_FAKE_WORKER_STATUS": "0",
                "NMRNET_FAKE_CORRUPT_COMPLETED_WORKER_RECEIPT": "damaged-started-worker",
            },
            full_stderr=True,
        )

        deadline = time.monotonic() + 15

        while not (self.root / "attach-completed").exists() and (time.monotonic() < deadline):
            try:
                children = Path("/proc", str(process.pid), "task", str(process.pid), "children").read_text().split()

                for child in children:
                    group = int(child)

                    if self._anchor(group, process.pid) is not None:
                        # silent-defaults: allow-contract -- Register only a verified caller anchor; rescue verifies it again before acting; proof=repository_checks/test_acquisition_client_config.py::AcquisitionClientTests.test_scope_cleanup_report_sigint_before_stderr_drain
                        self.observed.setdefault(process.pid, set()).add(group)
            except FileNotFoundError:
                break

            time.sleep(0.01)

        self.assertTrue((self.root / "attach-completed").exists())
        worker_cid = Path((self.root / "worker-cid-path").read_text())
        scratch = worker_cid.parent.parent

        self.retained.add(scratch)
        self._remember()

        diagnostic = (
            "Cannot remove acquisition worker-1: its container identity no longer matches its creation receipt.\n" * 2
            + f"Cannot confirm acquisition retirement; retained operation {scratch}.\n"
        )

        expected = [
            os.fsencode(self.environment["NMRNET_FIXTURE_PYTHON"]),
            b"-B",
            b"-I",
            b"-S",
            b"-B",
            b"-c",
            program,
            diagnostic.encode(),
            b"",
            os.fsencode(scratch / "failure.stderr"),
            b"",
        ]

        publisher = self._observe_reporter(process, expected)
        group = os.getpgid(publisher)

        self.assertEqual(
            diagnostic + f"Rendered acquisition error retained at {scratch}/failure.stderr.\n",
            (scratch / "failure.stderr").read_text(),
        )

        self._finish_full_pipe(process, descriptor, prefill, interrupt, -interrupt)
        self.assertFalse(Path("/proc", str(publisher)).exists())
        self.assertFalse(Path("/proc", str(group)).exists())
        self.assertEqual(b"damaged-started-worker\n", worker_cid.read_bytes())
        self.assertEqual(("3" * 64 + "\n").encode(), (worker_cid.parent / "stdout").read_bytes())
        self.assertFalse(receipt.exists())
        calls = self.fixture.calls()[before:]

        self.assertFalse(any((call["arguments"][0] == "rm") for call in calls))
        self.assertTrue(Path(calls[-1]["client_config"]["path"]).is_dir())

        self.assertEqual(
            {"1" * 64, "2" * 64, "3" * 64},
            set(json.loads((self.root / "acquisition-containers.json").read_text()))
        )

    def test_scope_client_cleanup_failure_retains_config_after_success(self):
        self._scope_client_cleanup_failure(0, "retain", 41)

    def test_scope_client_cleanup_failure_retains_primary_worker_failure(self):
        self._scope_client_cleanup_failure(37, "retain", 37)

    def test_scope_client_cleanup_failure_reports_deleted_config_after_success(self):
        self._scope_client_cleanup_failure(0, "delete", 41)

    def test_scope_client_cleanup_failure_reports_deleted_config_after_worker_failure(self):
        self._scope_client_cleanup_failure(37, "delete", 37)

    def _scope_client_cleanup_failure(self, worker_status, effect, expected_status):
        self._intercept("rm")
        receipt = self.root / "scope-retired"

        result = self.fixture.run(
            "acquisition_run.sh",
            "--retired-receipt",
            str(receipt),
            "--image",
            self.worker_image,
            "--",
            "--read-only",
            "--",
            "python3",
            "-c",
            "pass",
            additions=self.environment
            | {
                "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                "NMRNET_FAKE_WORKER_STATUS": str(worker_status),
                "NMRNET_ACQUISITION_RM_FAULT": effect,
            },
            timeout=30,
        )

        calls = self.fixture.calls()
        directory = Path(calls[-1]["client_config"]["path"]).parent
        create = next(call["arguments"] for call in calls if call["arguments"][:1] == ["create"])
        scratch = Path(create[create.index("--cidfile") + 1]).parent.parent

        self.retained.update((directory, scratch))
        self.assertEqual(expected_status, result.returncode, msg=result.stderr)
        self.assertEqual(effect == "retain", directory.exists())
        self.assertIn(f"Cannot confirm Docker client configuration removal for {directory} (status 41).", result.stderr)
        self.assertNotIn("configuration retained", result.stderr)
        self.assertEqual("retired\n", receipt.read_text())
        self.assertEqual({}, json.loads((self.root / "acquisition-containers.json").read_text()))

        self.assertEqual(
            [
                ["rm", "--force", value * 64]
                for value in ("3", "2", "1")
            ],
            [
                call["arguments"]
                for call in calls
                if call["arguments"][:1] == ["rm"]
            ],
        )

        report = scratch / "failure.stderr"

        self.assertEqual(0o700, scratch.stat().st_mode & 0o777)
        self.assertEqual(0o600, report.stat().st_mode & 0o777)
        self.assertEqual(result.stderr.encode(), report.read_bytes())

    def _checker_inputs(self):
        # The checker joins the same real controller through the native owner;
        # these additional inputs belong to its isolated checkout.
        for name in (
            "tools/checker.sh",
            "tools/checker.py",
            "tools/checker_acquisition.py",
            "requirements/checker-dependencies.json",
            "make/checker_cache.py",
        ):
            (self.root / name).write_bytes((ROOT / name).read_bytes())

    def _admit_checker_client(self, process, identifier):
        group = os.getpgid(identifier)
        ancestor = identifier
        owner = None

        while ancestor != process.pid:
            parent = Path('/proc', str(ancestor))
            command = (parent / 'cmdline').read_bytes().split(b'\0')

            if command[:2] == [b'bash', os.fsencode(self.root / 'tools/acquisition_run.sh')]:
                owner = ancestor

                self.assertEqual(b'--retired-receipt', command[2])
                self.assertEqual([b'--image', self.worker_image.encode(), b'--'], command[4:7])

            status_fields = (parent / 'status').read_text().splitlines()
            ancestor = int(next(line.split()[1] for line in status_fields if line.startswith('PPid:')))

            self.assertGreater(ancestor, 1, msg='Native acquisition client escaped the checker owner ancestry')

        self.assertIsNotNone(owner)
        outer = os.getpgid(owner)

        self.assertIsNotNone(self._anchor(outer, process.pid))
        self.observed.setdefault(process.pid, set()).add(outer)
        arguments = Path('/proc', str(group), 'cmdline').read_bytes().split(b'\0')

        self.assertEqual(process.pid, os.getsid(group))
        self.assertEqual([b'bash', b'-c'], arguments[:2])

        self.assertIn(
            b'receipt=$1 parent=$2 budget=$3 timed_program=$4 deadline_signal=$5 grace=$6; shift 6',
            arguments[2]
        )

        self.assertEqual(str(owner).encode(), arguments[5])
        group_start = Path('/proc', str(group), 'stat').read_text().rsplit(')', 1)[1].split()[19]
        owner_start = Path('/proc', str(owner), 'stat').read_text().rsplit(')', 1)[1].split()[19]
        caller_start = Path('/proc', str(process.pid), 'stat').read_text().rsplit(')', 1)[1].split()[19]

        self.addCleanup(
            self._rescue_checker_anchor,
            process,
            group,
            owner,
            group_start,
            owner_start,
            caller_start,
            arguments
        )

        return group

    def _rescue_checker_anchor(self, process, group, owner, group_start, owner_start, caller_start, arguments):
        try:
            current_group = Path('/proc', str(group), 'stat').read_text().rsplit(')', 1)[1].split()[19]

            if (current_group != group_start) or (os.getsid(group) != process.pid):
                return

            for (identifier, started) in ((owner, owner_start), (process.pid, caller_start)):
                identity = Path('/proc', str(identifier), 'stat')

                if identity.exists() and (identity.read_text().rsplit(')', 1)[1].split()[19] != started):
                    return

            if Path('/proc', str(group), 'cmdline').read_bytes().split(b'\0') != arguments:
                return

            os.killpg(group, signal.SIGKILL)
            deadline = time.monotonic() + 3

            while True:
                try:
                    os.killpg(group, 0)
                except ProcessLookupError:
                    break

                self.assertLess(time.monotonic(), deadline, msg='Observed checker SDK group survived bounded rescue')
                time.sleep(0.01)

            self.retained.add(Path(arguments[4].decode()).parent)
        except (FileNotFoundError, ProcessLookupError):
            return

    def test_scope_checker_sighup_before_stderr_drain(self):
        self._scope_checker_signal(signal.SIGHUP, 129)

    def test_scope_checker_sigint_before_stderr_drain(self):
        self._scope_checker_signal(signal.SIGINT, 130)

    def test_scope_checker_sigterm_before_stderr_drain(self):
        self._scope_checker_signal(signal.SIGTERM, 143)

    def _scope_checker_signal(self, interrupt, status):
        self._checker_inputs()
        command = ["bash", str(self.root / "tools/checker.sh"), "download"]

        (process, descriptor, prefill) = self._start_command(
            command,
            {"NMRNET_FAKE_ACQUISITION_SCOPE": "1", "NMRNET_FAKE_HOLD_ATTACH": "1"},
            full_stderr=True
        )

        ready = self.root / 'attach-ready'
        deadline = time.monotonic() + 15

        while not ready.exists() and (time.monotonic() < deadline):
            time.sleep(0.01)

        self.assertTrue(ready.exists(), msg='Checker acquisition client did not reach attach')
        client = int(ready.read_text().splitlines()[-1])
        group = self._admit_checker_client(process, client)
        arguments = Path("/proc", str(process.pid), "cmdline").read_bytes().split(b"\0")

        self.assertEqual(
            [
                b"bash",
                os.fsencode(self.root / "tools/checker.sh"),
                b"download",
            ],
            arguments[:3],
        )

        worker_cid = Path((self.root / "worker-cid-path").read_text())
        scratch = worker_cid.parent.parent

        self.retained.add(scratch)
        self._finish_full_pipe(process, descriptor, prefill, interrupt, status)
        self.assertEqual(str(client), (self.root / "attach-retired").read_text())
        self.assertFalse(Path("/proc", str(client)).exists())
        self.assertFalse(Path("/proc", str(group)).exists())
        calls = self.fixture.calls()

        self.assertEqual(
            [
                ["rm", "--force", value * 64]
                for value in ("3", "2", "1")
            ],
            [
                call["arguments"]
                for call in calls
                if call["arguments"][0] == "rm"
            ],
        )

        self.assertEqual({}, json.loads((self.root / "acquisition-containers.json").read_text()))
        self.assertFalse(scratch.exists())
        self.assertTrue(all(not Path(call["client_config"]["path"]).parent.exists() for call in calls))
        retained = list((self.root / 'tmp').glob('*_prepare.in-progress'))

        self.assertEqual(1, len(retained))
        self.assertFalse((retained[0] / 'dependencies.json').exists())

    def test_checker_download_preserves_ordinary_worker_signal_numbers(self):
        self._checker_inputs()

        for status in (129, 130, 143):
            with self.subTest(status=status):
                before_calls = len(self.fixture.calls())

                result = self.fixture.run(
                    "checker.sh",
                    "download",
                    additions=self.environment
                    | {
                        "NMRNET_FAKE_ACQUISITION_SCOPE": "1",
                        "NMRNET_FAKE_WORKER_STATUS": str(status),
                        "NMRNET_FAKE_WORKER_STDOUT": "checker worker output\n",
                        "NMRNET_FAKE_WORKER_STDERR": "checker worker error\n",
                    },
                )

                self._remember(result.stderr)
                self.assertEqual(status, result.returncode, msg=result.stderr)
                self.assertEqual("checker worker output\n", result.stdout)
                self.assertEqual("checker worker error\n", result.stderr)
                calls = self.fixture.calls()[before_calls:]

                self.assertEqual(
                    [["rm", "--force", "3" * 64], ["rm", "--force", "2" * 64], ["rm", "--force", "1" * 64]],
                    [
                        call["arguments"]
                        for call in calls
                        if call["arguments"][0] == "rm"
                    ],
                )

                for call in calls:
                    self.assertFalse(Path(call["client_config"]["path"]).parent.exists())

                failures = [
                    path
                    for path in (self.root / 'tmp').glob('*_prepare.failed')
                    if json.loads((path / 'dependencies.json').read_text())['exit_status'] == status
                ]

                self.assertEqual(1, len(failures))
                self.assertEqual('retired\n', (failures[0] / 'inputs/acquisition-retired').read_text())

    def test_checker_download_records_settled_failure_and_retains_its_evidence(self):
        self._checker_inputs()

        result = self.fixture.run(
            'checker.sh',
            'download',
            additions=self.environment | {'NMRNET_FAKE_ACQUISITION_SCOPE': '1', 'NMRNET_FAKE_WORKER_STATUS': '17'},
        )

        self.assertEqual(17, result.returncode, msg=result.stderr)
        failed = list((self.root / 'tmp').glob('*_prepare.failed'))

        self.assertEqual(1, len(failed))
        self.assertEqual('retired\n', (failed[0] / 'inputs/acquisition-retired').read_text())
        facts = json.loads((failed[0] / 'dependencies.json').read_text())

        self.assertEqual('failure', facts['outcome'])
        self.assertEqual(17, facts['exit_status'])
        self.assertEqual({}, json.loads((self.root / 'acquisition-containers.json').read_text()))

    def test_checker_cancellation_waits_for_held_sdk_cleanup(self):
        """A retired-engine receipt cannot replace controller cleanup completion."""
        self._checker_inputs()
        self._intercept('rm')

        (process, _descriptor, _prefill) = self._start_command(
            ['bash', str(self.root / 'tools/checker.sh'), 'download'],
            {
                'NMRNET_FAKE_ACQUISITION_SCOPE': '1',
                'NMRNET_FAKE_WORKER_STATUS': '17',
                'NMRNET_ACQUISITION_RM_FAULT': 'hold',
            },
            full_stderr=False,
        )

        ready = self.root / 'client-cleanup-ready.json'
        release = self.root / 'client-cleanup-release'

        try:
            deadline = time.monotonic() + 15

            while not ready.exists() and (time.monotonic() < deadline):
                time.sleep(0.01)

            self.assertTrue(ready.exists(), msg='Checker acquisition did not enter SDK client cleanup')
            removing = json.loads(ready.read_text())
            configuration = Path(self.fixture.calls()[-1]['client_config']['path']).parent

            self.assertEqual(str(configuration), removing['directory'])
            command = Path('/proc', str(removing['pid']), 'cmdline').read_bytes().split(b'\0')

            self.assertEqual(
                [os.fsencode(self.root / 'bin/rm'), b'-rf', b'--', os.fsencode(configuration)],
                command[-5:-1]
            )

            status_fields = Path('/proc', str(removing['pid']), 'status').read_text().splitlines()
            parent = int(next(line.split()[1] for line in status_fields if line.startswith('PPid:')))

            self.assertEqual(removing['owner'], parent)
            owner = Path('/proc', str(removing['owner']), 'cmdline').read_bytes().split(b'\0')

            self.assertEqual([b'bash', os.fsencode(self.root / 'tools/acquisition_run.sh')], owner[:2])
            group = os.getpgid(removing['pid'])

            self.assertEqual(group, os.getpgid(removing['owner']))
            self.assertIsNotNone(self._anchor(group, process.pid))
            self.observed.setdefault(process.pid, set()).add(group)
            removal_start = Path('/proc', str(removing['pid']), 'stat').read_text().rsplit(')', 1)[1].split()[19]
            owner_start = Path('/proc', str(removing['owner']), 'stat').read_text().rsplit(')', 1)[1].split()[19]
            retained = list((self.root / 'tmp').glob('*_prepare.in-progress'))

            self.assertEqual(1, len(retained))
            run = retained[0]

            process.send_signal(signal.SIGTERM)
            held_until = time.monotonic() + 2.2

            while time.monotonic() < held_until:
                self.assertIsNone(os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG))
                self.assertTrue(Path('/proc', str(removing['pid'])).exists())

                self.assertEqual(
                    removal_start,
                    Path('/proc', str(removing['pid']), 'stat').read_text().rsplit(')', 1)[1].split()[19]
                )

                self.assertEqual(
                    owner_start,
                    Path('/proc', str(removing['owner']), 'stat').read_text().rsplit(')', 1)[1].split()[19]
                )

                self.assertEqual('retired\n', (run / 'inputs/acquisition-retired').read_text())
                self.assertFalse((run / 'dependencies.json').exists())
                time.sleep(0.02)

            release.write_text('release\n')
            (stdout, stderr) = process.communicate(timeout=10)

            self.assertEqual(143, process.returncode, msg=stderr.decode())
            self.assertEqual(b'', stdout)
            self.assertEqual('retired\n', (run / 'inputs/acquisition-retired').read_text())
            self.assertFalse((run / 'dependencies.json').exists())
            self.assertFalse(list((self.root / 'tmp').glob('*_prepare.failed')))
            self.assertEqual({}, json.loads((self.root / 'acquisition-containers.json').read_text()))

            self.assertTrue(
                all(
                    not Path(call['client_config']['path']).parent.exists()
                    for call in self.fixture.calls()
                )
            )
        finally:
            if not release.exists():
                release.write_text('release\n')

            if process.returncode is None:
                process.communicate(timeout=10)

            self._remember()

    def test_checker_download_print_preserves_worker_request_without_effects(self):
        self._checker_inputs()
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))
        allocation = self.root / "unexpected-allocation"

        result = self.fixture.run(
            "checker.sh",
            "--print",
            "download",
            additions=self.environment
            | {
                "NMRNET_CHECKER_ALLOCATION_OBSERVATION": str(allocation),
                "BASH_FUNC_mktemp%%": '() { printf "unexpected allocation\\n" > "$NMRNET_CHECKER_ALLOCATION_OBSERVATION"; return 97; }',
            },
        )

        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertEqual("", result.stderr)
        lines = result.stdout.splitlines()

        self.assertEqual(2, len(lines))
        self.assertEqual("Docker context: fixture-local (unix:///var/run/docker.sock), acquisition route: lo", lines[0])
        self.assertTrue(lines[1].startswith("Online worker: "))
        worker = shlex.split(lines[1].removeprefix("Online worker: "))

        self.assertEqual(self.worker_image, worker[0])
        self.assertNotIn("--user", worker)
        self.assertEqual("never", worker[worker.index("--pull") + 1])
        separator = worker.index("--")

        self.assertEqual(
            [
                "--pull",
                "never",
                "--read-only",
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
                "--env",
                "NMRNET_IN_CONTAINER=1",
                "--workdir",
                "/workspace",
                *[
                    value
                    for name in (
                        "checker.py",
                        "checker_acquisition.py",
                        "artifacts.py",
                        "wheelhouse.py",
                        "wheelhouse_acquire.py",
                        "container_guard.py",
                    )
                    for value in (
                        "--mount",
                        f"type=bind,src={self.root}/tools/{name},dst=/workspace/tools/{name},readonly",
                    )
                ],
                "--mount",
                f"type=bind,src={self.root}/requirements/checker-dependencies.json,dst=/input/dependencies.json,readonly",
                "--mount",
                f"type=bind,src={self.root}/requirements/wheelhouse-acquirer-assets.in,dst=/input/tool-assets.in,readonly",
                "--mount",
                f"type=bind,src={self.root}/requirements/wheelhouse-tool-assets.in,dst=/input/stream-assets.in,readonly",
                "--mount",
                f"type=bind,src={self.root}/tmp/20000101-000000-000000_prepare.in-progress/outputs,dst=/output",
                "--mount",
                f"type=bind,src={self.root}/.work/wheelhouse,dst=/wheelhouse",
            ],
            worker[1:separator],
        )

        self.assertEqual(
            [
                "python3",
                "-B",
                "-m",
                "tools.checker",
                "download",
                "--declaration",
                "/input/dependencies.json",
                "--directory",
                "/output/dependencies",
                "--base",
                self.worker_image,
                "--wheelhouse",
                "/wheelhouse",
                "--tool-assets",
                "/input/tool-assets.in",
                "--stream-assets",
                "/input/stream-assets.in",
            ],
            worker[separator + 1 :],
        )

        self.assertIn(
            f"type=bind,src={self.root}/tmp/20000101-000000-000000_prepare.in-progress/outputs,dst=/output",
            worker
        )

        for (name, target) in (
            ("checker.py", "/workspace/tools/checker.py"),
            ("checker_acquisition.py", "/workspace/tools/checker_acquisition.py"),
            ("artifacts.py", "/workspace/tools/artifacts.py"),
            ("wheelhouse.py", "/workspace/tools/wheelhouse.py"),
            ("wheelhouse_acquire.py", "/workspace/tools/wheelhouse_acquire.py"),
            ("container_guard.py", "/workspace/tools/container_guard.py"),
        ):
            self.assertIn(f"type=bind,src={self.root}/tools/{name},dst={target},readonly", worker)

        self.assertIn(
            f"type=bind,src={self.root}/requirements/checker-dependencies.json,dst=/input/dependencies.json,readonly",
            worker,
        )

        self.assertIn(
            f"type=bind,src={self.root}/requirements/wheelhouse-acquirer-assets.in,dst=/input/tool-assets.in,readonly",
            worker,
        )

        self.assertIn(
            f"type=bind,src={self.root}/requirements/wheelhouse-tool-assets.in,dst=/input/stream-assets.in,readonly",
            worker,
        )

        self.assertIn(f"type=bind,src={self.root}/.work/wheelhouse,dst=/wheelhouse", worker)
        self.assertFalse(self.fixture.calls())
        self.assertFalse(allocation.exists())
        self.assertEqual(before, sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")))

    def test_preparation_failure_retains_cause_before_cancellable_full_pipe_report(self):
        observation = self.root / "preparation-config"

        fault = (
            '() { if [[ $# == 4 && "$1" == -m && "$2" == 700 && "$3" == -- '
            '&& "$4" == /tmp/nmrnet-docker-client.*/config ]]; then '
            'printf "%s\\n" "$4" > "$NMRNET_PREPARATION_OBSERVATION"; '
            'printf "private config setup cause\\n" >&2; return 42; fi; command mkdir "$@"; }'
        )

        command = ["bash", str(self.root / "tools/docker.sh"), "require-images", self.worker_image]

        (process, descriptor, prefill) = self._start_command(
            command,
            {"BASH_FUNC_mkdir%%": fault, "NMRNET_PREPARATION_OBSERVATION": str(observation)},
            full_stderr=True
        )

        deadline = time.monotonic() + 5

        while not observation.exists() and (time.monotonic() < deadline):
            time.sleep(0.01)

        self.assertTrue(observation.exists(), msg="actual config setup did not publish its owned path")
        configuration = Path(observation.read_text().strip())
        parent = configuration.parent

        self.retained.add(parent)
        receipt = parent / "preparation.log"

        diagnostic = (
            f"Cannot prepare Docker client configuration: private config creation failed (status 42); "
            f"private state was allocated at {parent}, with capped diagnostic receipt attempted at {receipt} "
            f"(up to 4096 bytes; it may be absent or incomplete).\n"
        )

        source = (self.root / "tools/docker.sh").read_text()
        start = "if inference_native 'image preflight reporting' untimed stdio bash -eu -c '"

        self.assertEqual(1, source.count(start))
        program = source.split(start)[1].split("' bash ", 1)[0].encode()
        expected = [b"bash", b"-eu", b"-c", program, b"bash", b"", diagnostic.encode(), b""]
        publisher = self._observe_reporter(process, expected)
        anchor = os.getpgid(publisher)
        children = Path("/proc", str(process.pid), "task", str(process.pid), "children").read_text().split()

        self.assertEqual(
            [anchor],
            [
                int(child)
                for child in children
                if self._anchor(int(child), process.pid) is not None
            ]
        )

        self.assertFalse(self.fixture.calls())
        self.assertFalse(configuration.exists())
        self.assertEqual(0o700, parent.stat().st_mode & 0o777)
        self.assertEqual(0o600, receipt.stat().st_mode & 0o777)
        self.assertEqual(b"private config setup cause\n", receipt.read_bytes())
        before = (receipt.read_bytes(), receipt.stat().st_ino)

        self._finish_full_pipe(process, descriptor, prefill, signal.SIGTERM, 143)
        self.assertFalse(Path("/proc", str(publisher)).exists())
        self.assertFalse(Path("/proc", str(anchor)).exists())
        self.assertTrue(parent.is_dir())
        self.assertEqual(before, (receipt.read_bytes(), receipt.stat().st_ino))
        self.assertFalse(self.fixture.calls())


def fake_command(name):
    """Intercept only the precise owned utility fault selected by a case."""
    root = Path(os.environ["NMRNET_ACQUISITION_FIXTURE_ROOT"])
    arguments = sys.argv[1:]
    destination = Path(arguments[-1])

    if name == "rm":
        if (arguments[:2] == ["-rf", "--"]) and destination.name.startswith("nmrnet-docker-client."):
            fault = os.environ["NMRNET_ACQUISITION_RM_FAULT"]

            if fault == 'hold':
                ready = root / 'client-cleanup-ready.json'
                pending = ready.with_suffix('.pending')

                pending.write_text(
                    json.dumps({'pid': os.getpid(), 'owner': os.getppid(), 'directory': str(destination)})
                )

                pending.replace(ready)
                release = root / 'client-cleanup-release'

                while not release.exists():
                    time.sleep(0.01)

                if release.is_symlink() or (release.read_bytes() != b'release\n'):
                    return 97

                os.execv('/bin/rm', ['rm', *arguments])

            if fault == "delete":
                subprocess.run(["/bin/rm", *arguments], check=True)
            elif fault != "retain":
                return 97

            return 41

        os.execv("/bin/rm", ["rm", *arguments])

    if name == "mv":
        calls = read_engine_calls(root / "engine.jsonl")

        if (
            (destination.name == "status.ready") and
            (calls) and
            (calls[-1]["arguments"] == ["inspect", "--format", "{{.State.Running}} {{.State.ExitCode}}", "3" * 64]) and
            (os.environ.get("NMRNET_ACQUISITION_READY_FAULT") == "scope-removal") and
            not (root / "ready-fault").exists()
        ):
            (root / "ready-fault").write_text(str(destination))

            return 47

        if (
            (destination.name == "status.ready") and
            (calls) and
            (calls[-1]["arguments"] == ["start", "--attach", "d" * 64])
        ):
            if os.environ["NMRNET_ACQUISITION_READY_FAULT"] != "1":
                return 97

            (root / "ready-fault").write_text(str(destination))

            return 47

        os.execv("/bin/mv", ["mv", *arguments])

    return 97


if __name__ == "__main__":
    executable = Path(sys.argv[0]).name

    if executable in {"rm", "mv"}:
        sys.exit(fake_command(executable))

    unittest.main()
