#!/usr/bin/env python3
"""Observe client authority and local lifetime without an engine or network.

The executable fixture records the real caller's environment/configuration and
models a finite run. Signal tests establish only local process-group retirement.
"""

from tools.container_guard import require_container

require_container()

import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path

from tests.fixtures.acquisition import write_worker_adapter
from tests.fixtures.image_outputs import publish_image


class DockerClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

        native = self.root / "make/bootstrap/acquisition/tools/inference_native.sh"

        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_bytes(Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes())
        (self.root / "tools").mkdir()
        (self.root / "tests").mkdir()

        for name in ("nmrnet_inference", "nmrnet_provider", "requirements", "wheelhouse"):
            (self.root / name).mkdir(parents=True)

        (self.root / "bin").mkdir()
        (self.root / "Makefile").write_text("help:\n")
        (self.root / "requirements/provider-core-install.lock").touch()

        for name in (
            "container.sh",
            "acquisition_run.sh",
            "acquisition_interface.sh",
            "docker.sh",
            "docker_client.sh",
            "image_lifecycle.sh",
            "git_metadata.sh",
            "operator_guidance.sh",
            "wheelhouse_path.sh",
        ):
            (self.root / "tools" / name).write_bytes((Path("tools") / name).read_bytes())

        write_worker_adapter(self.root)

        for name in ("docker", "rm"):
            (self.root / "bin" / name).symlink_to(Path(__file__).resolve())

        self.observation = self.root / "observation.json"

        self.environment = os.environ | {
            "PATH": str(self.root / "bin") + ":" + os.environ["PATH"],
            "PYTHONPATH": str(Path.cwd()),
            "FAKE_DOCKER_OBSERVATION": str(self.observation),
            "NMRNET_TEST_CHECKOUT": str(self.root),
            "FAKE_INSPECTION_BEHAVIOR": "success",
            "FAKE_IMAGE_PRELOAD_BEHAVIOR": "available",
            "FAKE_PROBE_OWNERSHIP": "0",
            "FAKE_RUN_STATUS": "0",
            "NMRNET_WHEELHOUSE_INPUT": str(self.root / "wheelhouse"),
            "NMRNET_WHEELHOUSE_INPUT_ORIGIN": "command line",
            "NMRNET_SHARED_RUNTIME_IMAGE_INPUT": "sha256:" + "a" * 64,
            "NMRNET_DOCKER_CONTEXT_INPUT": "test-local",
            "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
            "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
        }

        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "Fixture"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "fixture@example.invalid"], check=True)
        (self.root / "fixture-source").write_text("committed source\n")
        subprocess.run(["git", "-C", str(self.root), "add", "fixture-source"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "--quiet", "-m", "fixture"], check=True)
        (self.root / ".git/modules/nmrnet/objects").mkdir(parents=True)
        publish_image(self.root, "checker", "sha256:" + "a" * 64, self.environment["NMRNET_DOCKER_ENDPOINT_INPUT"])

    def caller(self, *arguments, environment=None):
        """Run the supported caller; the test owns its expected exit status."""

        return subprocess.run(
            ["bash", str(self.root / "tools/container.sh"), *arguments],
            env=self.environment if environment is None else environment,
            text=True,
            capture_output=True,
            timeout=12,
            check=False,
        )

    def require_images(self, behavior):
        return subprocess.run(
            [
                "bash",
                str(self.root / "tools/docker.sh"),
                "require-images",
                "docker.io/library/python:3.14.10-slim-bookworm@sha256:" + "a" * 64,
            ],
            env=self.environment | {"FAKE_IMAGE_PRELOAD_BEHAVIOR": behavior},
            text=True,
            capture_output=True,
            timeout=12,
            check=False,
        )

    def test_source_and_print_are_inert(self):
        sentinel = self.root / "ambient-config"

        sentinel.mkdir()
        environment = self.environment | {"docker_client_directory": str(sentinel)}

        result = subprocess.run(
            [
                "bash",
                "-euc",
                'before=$(trap -p); source "$1"; [[ $(trap -p) == "$before" ]]; [[ $docker_client_directory == "$2" ]]',
                "bash",
                str(self.root / "tools/docker_client.sh"),
                str(sentinel),
            ],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(0, result.returncode, msg=result.stderr)
        result = self.caller("--print", "test", environment=environment)

        self.assertEqual(0, result.returncode, msg=result.stderr)
        arguments = shlex.split(result.stdout)

        self.assertIn("--offline", arguments)
        self.assertNotIn("--config", arguments)
        self.assertTrue(sentinel.is_dir())
        self.assertFalse(Path("/tmp/nmrnet-docker-client.PRINT").exists())
        self.assertFalse(self.observation.exists())

    def preparation(self, root, stimulus):
        """Observe failed setup, cleanup and the next PRINT call in one shell."""

        program = (
            """
root=$2
docker_client_directory=
source "$1"
mktemp() {
    local selected
    if selected=$(command mktemp "$@"); then :; else return "$?"; fi
    printf '%s\\n' "$selected" > "$root/allocated"
    printf '%s\\n' "$selected"
}
"""
            + stimulus
            + """
if docker_client_prepare run; then exit 95; else status=$?; fi
printf '%s' "$docker_client_directory" > "$root/client-binding"
printf '%s' "$docker_client_diagnostic" > "$root/diagnostic"
docker_client_cleanup
docker_client_diagnostic=stale
docker_client_prepare print
[[ -z "$docker_client_diagnostic" && -z "$docker_client_directory" ]] || exit 94
exit "$status"
"""
        )

        result = subprocess.run(
            ["bash", "-euc", program, "bash", str(self.root / "tools/docker_client.sh"), str(root)],
            env=self.environment,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )

        if (root / "allocated").exists():
            directory = Path((root / "allocated").read_text().strip())

            self.assertEqual(Path("/tmp"), directory.parent)
            self.assertTrue(directory.name.startswith("nmrnet-docker-client."))
            self.addCleanup(subprocess.run, ["/bin/rm", "-rf", "--", str(directory)], check=True)

        return result

    def test_failed_preparation_preserves_cause_without_failed_output_authority(self):
        canary = "private-preparation-cause"

        for (phase, status) in (("allocation", 28), ("config", 42)):
            with self.subTest(phase=phase):
                root = self.root / phase

                root.mkdir()
                sentinel = root / "sentinel"

                sentinel.mkdir()
                marker = sentinel / "keep"

                marker.write_bytes(b"keep\n")
                before = (marker.read_bytes(), marker.stat().st_ino, sentinel.stat().st_ino)

                # silent-defaults: allow-contract -- Allocation and config scenarios inject failures in their respective utilities; status, private cause and untouched sentinel effects are checked separately; proof=tests/test_docker_client.py::DockerClientTests.test_failed_preparation_preserves_cause_without_failed_output_authority
                stimulus = (
                    'mktemp() { printf "%s\\n" "$root/sentinel"; printf "allocation-private-cause\\n" >&2; return 28; }'
                    if phase == "allocation"
                    else f'mkdir() {{ printf "{canary}\\n" >&2; return 42; }}'
                )

                result = self.preparation(root, stimulus)

                self.assertEqual(status, result.returncode, msg=result.stderr)
                self.assertEqual("", result.stdout)
                self.assertEqual("", result.stderr)
                diagnostic = (root / "diagnostic").read_text()

                self.assertEqual(b"", (root / "client-binding").read_bytes())
                self.assertEqual(before, (marker.read_bytes(), marker.stat().st_ino, sentinel.stat().st_ino))
                self.assertIn(f"status {status}", diagnostic)
                self.assertNotIn(canary, diagnostic)
                self.assertNotIn("allocation-private-cause", diagnostic)
                self.assertFalse(self.observation.exists())

                if phase == "allocation":
                    self.assertIn("no private cause receipt was established", diagnostic)
                    self.assertFalse((root / "allocated").exists())
                else:
                    directory = Path((root / "allocated").read_text().strip())
                    receipt = directory / "preparation.log"

                    self.assertEqual(0o700, stat.S_IMODE(directory.stat().st_mode))
                    self.assertTrue(receipt.is_file())
                    self.assertFalse(receipt.is_symlink())
                    self.assertEqual(0o600, stat.S_IMODE(receipt.stat().st_mode))
                    self.assertEqual((canary + "\n").encode(), receipt.read_bytes())
                    self.assertIn(str(receipt), diagnostic)

    def test_preparation_capture_failures_stop_or_bound_mkdir_and_reset_print(self):
        for fault in ("cap", "open", "oversized"):
            with self.subTest(fault=fault):
                root = self.root / fault

                root.mkdir()

                stimulus = """
mkdir() {
    printf 'started\\n' > "$root/mkdir-started"
    printf 'oversized-private-cause:%8192s' x >&2
    return 42
}
"""

                if fault == "cap":
                    # A real hard limit prevents the helper from raising its
                    # cap. Conditional-call errexit must not dispatch mkdir.
                    stimulus += "ulimit -f 1\n"
                elif fault == "open":
                    stimulus += """
mktemp() {
    local selected
    if selected=$(command mktemp "$@"); then :; else return "$?"; fi
    printf '%s\\n' "$selected" > "$root/allocated"
    command mkdir "$selected/preparation.log"
    printf '%s\\n' "$selected"
}
"""

                result = self.preparation(root, stimulus)

                # silent-defaults: allow-contract -- Oversized cause output expects SIGXFSZ status; cap/open setup faults expect 1 before mkdir, with actual marker and receipt effects checked separately; proof=tests/test_docker_client.py::DockerClientTests.test_preparation_capture_failures_stop_or_bound_mkdir_and_reset_print
                expected = 128 + signal.SIGXFSZ if fault == "oversized" else 1

                self.assertEqual(expected, result.returncode, msg=result.stderr)
                self.assertEqual("", result.stdout)
                self.assertEqual("", result.stderr)
                diagnostic = (root / "diagnostic").read_text()

                self.assertEqual(b"", (root / "client-binding").read_bytes())
                self.assertIn(f"status {expected}", diagnostic)
                self.assertIn("attempted at", diagnostic)
                self.assertIn("absent or incomplete", diagnostic)
                self.assertNotIn("oversized-private-cause", diagnostic)
                directory = Path((root / "allocated").read_text().strip())

                self.assertTrue(directory.is_dir())
                receipt = directory / "preparation.log"

                if fault == "oversized":
                    self.assertEqual(b"started\n", (root / "mkdir-started").read_bytes())
                    self.assertTrue(receipt.is_file())
                    self.assertEqual(4096, receipt.stat().st_size)
                    self.assertTrue(receipt.read_bytes().startswith(b"oversized-private-cause:"))
                else:
                    self.assertFalse((root / "mkdir-started").exists())
                    self.assertEqual(fault == "open", receipt.is_dir())
                    self.assertFalse(receipt.is_file())

                self.assertFalse(self.observation.exists())

    def test_preparation_exits_cannot_remove_an_ambient_named_path(self):
        sentinel = self.root / "ambient-config"

        sentinel.mkdir()
        retained = sentinel / "retained"

        retained.write_bytes(b"owned elsewhere")
        environment = self.environment | {"docker_client_directory": str(sentinel)}

        for arguments in ((), ("pull",), ("unknown",), ("check",), ("--print", "check"), ("test", "extra")):
            with self.subTest(arguments=arguments):
                result = self.caller(*arguments, environment=environment)

                self.assertNotEqual(0, result.returncode)
                self.assertEqual(b"owned elsewhere", retained.read_bytes())
                self.assertFalse(self.observation.exists())


    def test_missing_run_status_fails_after_observed_dispatch_without_inventing_success(self):
        environment = self.environment.copy()

        del environment["FAKE_RUN_STATUS"]
        result = self.caller("test/unit/smiles-worker", environment=environment)

        self.assertEqual(1, result.returncode, msg=result.stderr)
        self.assertEqual("", result.stdout)
        self.assertIn("KeyError: 'FAKE_RUN_STATUS'", result.stderr)
        observed = json.loads(self.observation.read_text())

        self.assertEqual([], observed["config_entries"])
        self.assertTrue(Path(observed["config"]).parent.exists())
        self.assertIn("retirement is unconfirmed", result.stderr)


    def supply_probe_mapping(self):
        """The engine mapping port returns this isolated caller's observed UID/GID."""

        (self.root / "tools/docker.sh").write_text(
            'set -eu\n'
            '[[ $# == 4 && $1 == --pool-owner && $3 == map-owner ]] || exit 97\n'
            'printf "%s\\n" "$2"\n'
        )

    def test_probe_metadata_failure_reports_the_operation_and_cleans_owned_state(self):
        self.supply_probe_mapping()
        result = self.caller("probe")

        self.assertEqual(1, result.returncode, msg=result.stderr)
        self.assertIn("Cannot verify probe output ownership", result.stderr)
        runs = list((self.root / "tmp").glob("*_probe.failed"))

        self.assertEqual(1, len(runs))
        run = runs[0]

        self.assertEqual("probe", json.loads((run / "inputs/request.json").read_text())["operation"])
        self.assertTrue((run / "outputs").is_dir())
        self.assertFalse((run / "outputs/ownership").exists())
        self.assertEqual(1, json.loads((run / "result.json").read_text())["exit_status"])
        observed = json.loads(self.observation.read_text())

        self.assertFalse(Path(observed["config"]).parent.exists())

    def test_image_inspection_failure_does_not_claim_the_image_is_missing(self):
        for behavior in ("missing", "daemon-unavailable"):
            with self.subTest(behavior=behavior):
                result = self.require_images(behavior)

                self.assertEqual(2, result.returncode, msg=result.stderr)
                self.assertIn("Cannot verify pinned image availability", result.stderr)

                self.assertIn(
                    "does not show whether the image is absent or the Docker daemon is unavailable",
                    result.stderr
                )

                self.assertIn("If the image is missing, preload it", result.stderr)
                self.assertNotIn("the pinned image must be preloaded", result.stderr)
                self.assertNotIn("private fixture", result.stdout + result.stderr)
                observed = json.loads(self.observation.read_text())

                self.assertEqual("image-preload-inspect", observed["action"])
                self.assertEqual(behavior, observed["inspection_behavior"])

                retained = next(
                    line
                    for line in result.stderr.splitlines()
                    if "Acquisition private receipts retained at " in line
                )

                scratch = Path(retained.rsplit(" ", 1)[-1].strip("'."))

                self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
                self.assertEqual(b"private fixture inspection cause\n", (scratch / "preload-1.stderr").read_bytes())


    def _assert_process_retired(self, pid):
        """Allow init to reap a killed group member before inspecting disappearance."""
        process_path = Path("/proc", str(pid))
        deadline = time.monotonic() + 2

        while process_path.exists() and (time.monotonic() < deadline):
            time.sleep(0.01)

        self.assertFalse(process_path.exists(), msg=f"owned fixture process {pid} remained live")


    def test_preparation_cause_survives_container_failure_without_engine_dispatch(self):
        observation = self.root / "preparation-config"

        fault = (
            '() { if [[ $# == 4 && "$1" == -m && "$2" == 700 && "$3" == -- '
            '&& "$4" == /tmp/nmrnet-docker-client.*/config ]]; then '
            'printf "%s\\n" "$4" > "$NMRNET_PREPARATION_OBSERVATION"; '
            'printf "private config setup cause\\n" >&2; return 42; fi; command mkdir "$@"; }'
        )

        result = self.caller(
            "test/unit/smiles-worker",
            environment=self.environment
            | {"BASH_FUNC_mkdir%%": fault, "NMRNET_PREPARATION_OBSERVATION": str(observation)},
        )

        self.assertEqual(42, result.returncode, msg=result.stderr)
        self.assertEqual("", result.stdout)
        self.assertFalse(self.observation.exists())
        configuration = Path(observation.read_text().strip())
        parent = configuration.parent

        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", "--", str(parent)], check=True)
        receipt = parent / "preparation.log"

        self.assertFalse(configuration.exists())
        self.assertEqual(0o700, stat.S_IMODE(parent.stat().st_mode))
        self.assertEqual(0o600, stat.S_IMODE(receipt.stat().st_mode))
        self.assertEqual(b"private config setup cause\n", receipt.read_bytes())
        self.assertIn("private config creation failed (status 42)", result.stderr)
        self.assertIn(str(parent), result.stderr)
        self.assertIn(str(receipt), result.stderr)
        self.assertNotIn("private config setup cause", result.stderr)


    def checker_inputs(self, program):
        """Supply a real selected checker image and controlled Git capture."""
        (self.root / "repository_checks").mkdir()
        self.environment["FAKE_RECORD_INSPECTION"] = "1"

        (self.root / "Makefile").write_text("help:\n")
        (self.root / "tools/check_git_inputs.sh").write_text("set -eu\n" + program)

    def native_anchor(self, group, parent):
        """Admit only an observed held anchor in this unreaped caller's session."""

        try:
            arguments = Path("/proc", str(group), "cmdline").read_bytes().split(b"\0")

            if (
                (os.getsid(group) == parent) and
                (arguments[:2] == [b"bash", b"-c"]) and
                (len(arguments) > 10) and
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

    def unread_caller(self, lane, environment, stream):
        """Fill the actual public pipe before the supported caller starts."""
        (descriptor, writer) = os.pipe()

        self.addCleanup(os.close, descriptor)
        os.set_blocking(writer, False)
        prefill = b""

        while True:
            try:
                count = os.write(writer, b"z" * 4096)
                prefill += b"z" * count
            except BlockingIOError:
                break

        os.set_blocking(writer, True)

        process = subprocess.Popen(
            ["bash", str(self.root / "tools/container.sh"), lane],
            env=environment,
            stdout=writer if stream == "stdout" else subprocess.PIPE,
            stderr=writer if stream == "stderr" else subprocess.PIPE,
            start_new_session=True,
        )

        os.close(writer)
        admitted = set()

        self.addCleanup(self.rescue_observed, process, admitted)

        return (process, descriptor, prefill, admitted)

    def rescue_observed(self, process, admitted):
        """Rescue only already observed anchors after positive unreaped death."""

        if process.returncode is not None:
            return

        with suppress(ProcessLookupError):
            os.kill(process.pid, signal.SIGTERM)

        deadline = time.monotonic() + 3

        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
            if time.monotonic() >= deadline:
                os.killpg(process.pid, signal.SIGKILL)
                break

            time.sleep(0.01)

        deadline = time.monotonic() + 3

        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
            self.assertLess(time.monotonic(), deadline, msg="failed caller death was not observed")
            time.sleep(0.01)

        for group in admitted:
            if self.native_anchor(group, process.pid) is not None:
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)

                while True:
                    try:
                        os.killpg(group, 0)
                    except ProcessLookupError:
                        break

                    self.assertLess(time.monotonic(), deadline, msg="observed anchor did not retire")
                    time.sleep(0.01)

        process.communicate(timeout=3)

    def observe_file(self, path):
        deadline = time.monotonic() + 5

        while not path.exists() and (time.monotonic() < deadline):
            time.sleep(0.01)

        self.assertTrue(path.exists(), msg=f"actual phase did not publish {path.name}")

        return path.read_text()

    def observe_publisher(self, process, expected, admitted):
        deadline = time.monotonic() + 5

        while time.monotonic() < deadline:
            children = Path("/proc", str(process.pid), "task", str(process.pid), "children").read_text().split()
            anchors = [int(child) for child in children if self.native_anchor(int(child), process.pid) is not None]

            admitted.update(anchors)

            for group in anchors:
                child = str(group)

                try:
                    publishers = Path("/proc", child, "task", child, "children").read_text().split()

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
                            self.assertEqual([group], anchors)

                            return (int(publisher), group)
                except (FileNotFoundError, ProcessLookupError):
                    continue

            time.sleep(0.01)

        raise self.failureException("actual fixed publisher did not block on the unread public pipe")

    def finish_unread(self, process, descriptor, prefill, admitted):
        os.kill(process.pid, signal.SIGTERM)

        # Keep the caller unreaped through actual death and held-group
        # disappearance. An assertion failure can still use observed rescue.
        deadline = time.monotonic() + 6

        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
            self.assertLess(time.monotonic(), deadline, msg="sole signal did not finish the caller before drain")
            time.sleep(0.01)

        for group in admitted:
            while True:
                try:
                    os.killpg(group, 0)
                except ProcessLookupError:
                    break

                self.assertLess(time.monotonic(), deadline, msg="observed native group did not retire before drain")
                time.sleep(0.01)

        self.assertEqual(143, process.wait(timeout=1))
        (stdout, stderr) = process.communicate(timeout=3)

        self.assertIn(stdout, (None, b""))
        self.assertIn(stderr, (None, b""))
        os.set_blocking(descriptor, False)
        drained = b""

        while True:
            chunk = os.read(descriptor, 65536)

            if not chunk:
                break

            drained += chunk

        self.assertEqual(prefill, drained, msg="actual cancellation published new public bytes")

    def test_inspection_cancel_retains_private_cause_before_worker(self):
        self.checker_inputs("exit 96\n")
        private = self.root / "private-receipts"

        private.mkdir(mode=0o700)

        environment = self.environment | {
            "FAKE_INSPECTION_BEHAVIOR": "hold",
            "TMPDIR": str(private),
        }

        (process, descriptor, prefill, admitted) = self.unread_caller("test/repository", environment, "stderr")
        observed = json.loads(self.observe_file(self.observation))
        receipts = list(private.iterdir())

        self.assertEqual(1, len(receipts))
        receipt = receipts[0]

        self.assertEqual(0o700, stat.S_IMODE(receipt.stat().st_mode))
        self.assertEqual(0o600, stat.S_IMODE((receipt / "diagnostic").stat().st_mode))
        self.assertEqual(b"private inspection cause\n", (receipt / "diagnostic").read_bytes())
        group = observed["process_group"]
        anchor = self.native_anchor(group, process.pid)

        self.assertIsNotNone(anchor)
        admitted.add(group)
        self.finish_unread(process, descriptor, prefill, admitted)
        self._assert_process_retired(group)
        self.assertEqual("inspect", observed["action"])
        self._assert_process_retired(observed["pid"])
        self.assertFalse(Path(observed["config"]).parent.exists())
        self.assertEqual([receipt], list(private.iterdir()))
        self.assertEqual(b"private inspection cause\n", (receipt / "diagnostic").read_bytes())
        self.assertEqual([], list((self.root / "tmp").glob("*_test.in-progress")))

    def test_held_git_preparation_preserves_cause_and_cancels_before_worker(self):
        phase = self.root / "preparation-phase"

        self.checker_inputs(
            '[[ $# == 2 && "$1" == "$NMRNET_PREPARATION_ROOT" && "$2" == "$1"/tmp/*_test.in-progress/inputs/repository/git ]] || exit 97\n'
            'printf "private Git preparation cause\\n" >&2\n'
            'printf "%s\\n%s\\n" "$BASHPID" "$2" > "$NMRNET_PREPARATION_PHASE.pending"\n'
            '/bin/mv -- "$NMRNET_PREPARATION_PHASE.pending" "$NMRNET_PREPARATION_PHASE"\n'
            'if [[ "$NMRNET_PREPARATION_BEHAVIOR" == failure ]]; then exit 37; fi\n'
            '[[ "$NMRNET_PREPARATION_BEHAVIOR" == hold ]] || exit 97\n'
            "while :; do sleep 60; done\n"
        )

        for behavior in ("failure", "hold"):
            with self.subTest(behavior=behavior):
                phase.unlink(missing_ok=True)
                self.observation.unlink(missing_ok=True)

                environment = self.environment | {
                    "NMRNET_PREPARATION_ROOT": str(self.root),
                    "NMRNET_PREPARATION_PHASE": str(phase),
                    "NMRNET_PREPARATION_BEHAVIOR": behavior,
                }

                if behavior == "failure":
                    result = self.caller("test/repository", environment=environment)

                    self.assertEqual(37, result.returncode, msg=result.stderr)
                    self.assertNotIn("private Git preparation cause", result.stderr)
                    paths = re.findall(r"/tmp/nmrnet-inference-native\.[A-Za-z0-9]+/command.log", result.stderr)

                    self.assertEqual(1, len(paths))
                    log = Path(paths[0])

                    self.addCleanup(subprocess.run, ["/bin/rm", "-rf", "--", str(log.parent)], check=True)
                    self.assertEqual(0o700, stat.S_IMODE(log.parent.stat().st_mode))
                    self.assertEqual(0o600, stat.S_IMODE(log.stat().st_mode))
                    self.assertEqual(b"private Git preparation cause\n", log.read_bytes())
                    (identifier, destination) = phase.read_text().splitlines()
                else:
                    (process, descriptor, prefill, admitted) = self.unread_caller(
                        "test/repository",
                        environment,
                        "stderr"
                    )

                    (identifier, destination) = self.observe_file(phase).splitlines()
                    group = os.getpgid(int(identifier))
                    anchor = self.native_anchor(group, process.pid)

                    self.assertIsNotNone(anchor)
                    admitted.add(group)
                    self.finish_unread(process, descriptor, prefill, admitted)
                    self._assert_process_retired(group)
                    log = Path(os.fsdecode(anchor[4])).parent / "command.log"

                    self.addCleanup(subprocess.run, ["/bin/rm", "-rf", "--", str(log.parent)], check=True)
                    self.assertTrue(log.read_bytes().startswith(b"private Git preparation cause\n"))
                    self.assertLessEqual(log.stat().st_size, 8388608)
                    self.assertEqual(0o700, stat.S_IMODE(log.parent.stat().st_mode))
                    self.assertEqual(0o600, stat.S_IMODE(log.stat().st_mode))

                self._assert_process_retired(int(identifier))
                self.assertFalse(Path(destination).exists())
                run = Path(destination).parents[2]

                self.assertFalse(run.exists())
                failed_run = run.with_name(run.name.removesuffix(".in-progress") + ".failed")

                self.assertTrue((failed_run / "inputs/request.json").is_file())
                failure = json.loads((failed_run / "result.json").read_text())

                self.assertEqual("failure", failure["outcome"])
                self.assertEqual(37 if behavior == "failure" else 143, failure["exit_status"])
                observed = json.loads(self.observation.read_text())

                self.assertEqual("inspect", observed["action"])
                self._assert_process_retired(observed["pid"])
                self._assert_process_retired(observed["process_group"])
                self.assertFalse(Path(observed["config"]).parent.exists())

    def test_probe_publishes_dated_output_before_cancellable_stdout_report(self):
        self.supply_probe_mapping()
        environment = self.environment | {"FAKE_PROBE_OWNERSHIP": "1"}
        (process, descriptor, prefill, admitted) = self.unread_caller("probe", environment, "stdout")
        observed = json.loads(self.observe_file(self.observation))
        owner = f"{os.getuid()}:{os.getgid()}"

        expected = [
            b"bash",
            b"-eu",
            b"-c",
            b'printf "Probe output ownership: %s\\n" "$1"',
            b"bash",
            owner.encode(),
            b"",
        ]

        (publisher, group) = self.observe_publisher(process, expected, admitted)

        self._assert_process_retired(observed["pid"])
        self._assert_process_retired(observed["process_group"])
        self.assertFalse(Path(observed["config"]).parent.exists())
        staged_probe = Path(observed["probe_output"])

        self.assertRegex(staged_probe.parent.name, r"^[0-9]{8}-[0-9]{6}-[0-9]{6}_probe\.in-progress$")
        run = staged_probe.parent.with_name(staged_probe.parent.name.removesuffix(".in-progress"))
        probe = run / "outputs"

        self.assertEqual(
            owner,
            subprocess.run(
                ["stat", "-c", "%u:%g", str(probe / "ownership")],
                capture_output=True,
                text=True,
                check=True
            ).stdout.strip(),
        )

        self.finish_unread(process, descriptor, prefill, admitted)
        self._assert_process_retired(publisher)
        self._assert_process_retired(group)
        self.assertFalse(Path(observed["config"]).parent.exists())
        self.assertTrue(probe.is_dir())
        run = probe.parent

        self.assertRegex(run.name, r"^[0-9]{8}-[0-9]{6}-[0-9]{6}_probe$")
        self.assertEqual("probe", json.loads((run / "inputs/request.json").read_text())["operation"])
        self.assertTrue((probe / "ownership").is_file())
        result = json.loads((run / "result.json").read_text())

        self.assertEqual("outputs/ownership", result["ownership_file"])
        self.assertEqual("success", result["outcome"])

    def test_failed_inspection_receipt_allocation_cannot_admit_stdout_as_cleanup_authority(self):
        self.checker_inputs("exit 96\n")
        sentinel = self.root / "unowned"

        sentinel.mkdir()
        marker = sentinel / "keep"

        marker.write_bytes(b"not owned by launcher\n")
        before = (sentinel.stat().st_ino, marker.stat().st_ino, marker.read_bytes())
        config_card = self.root / "allocated-client"

        fault = (
            """() {
    if [[ $# == 1 && "$1" == -d ]]; then
        printf '%s\n"""
            """' "$NMRNET_UNOWNED_SENTINEL"
        printf 'private allocation cause\n"""
            """' >&2
        return 28
    fi
    local selected status
    if selected=$(command mktemp "$@"); then :; else status=$?; return "$status"; fi
    if [[ "$2" == /tmp/nmrnet-docker-client.XXXXXXXX ]]; then
        printf '%s\n"""
            """' "$selected" > "$NMRNET_ALLOCATED_CLIENT"
    fi
    printf '%s\n"""
            """' "$selected"
}"""
        )

        result = self.caller(
            "test/repository",
            environment=self.environment
            | {
                "BASH_FUNC_mktemp%%": fault,
                "NMRNET_UNOWNED_SENTINEL": str(sentinel),
                "NMRNET_ALLOCATED_CLIENT": str(config_card),
            },
        )

        self.assertEqual(28, result.returncode, msg=result.stderr)
        self.assertEqual(before, (sentinel.stat().st_ino, marker.stat().st_ino, marker.read_bytes()))
        self.assertIn("no private cause receipt was established", result.stderr)
        self.assertNotIn("private allocation cause", result.stderr)
        self.assertEqual("", result.stdout)
        self.assertFalse(Path(config_card.read_text().strip()).exists())
        self.assertFalse(self.observation.exists())

    def test_unreadable_selected_image_output_cleans_client_before_return(self):
        self.checker_inputs("exit 96\n")
        output = next((self.root / "tmp").glob("*_build/images.json"))

        output.write_text("{ malformed image output")
        config_card = self.root / "allocated-client"

        environment = self.environment | {
            "NMRNET_ALLOCATED_CLIENT": str(config_card),
            "BASH_FUNC_mktemp%%": """() {
    local selected status
    if selected=$(command mktemp "$@"); then :; else status=$?; return "$status"; fi
    if [[ $# == 2 && "$1" == -d && "$2" == /tmp/nmrnet-docker-client.XXXXXXXX ]]; then
        printf '%s\n"""
            """' "$selected" > "$NMRNET_ALLOCATED_CLIENT"
    fi
    printf '%s\n"""
            """' "$selected"
}""",
        }

        result = self.caller("test/repository", environment=environment)

        self.assertEqual(2, result.returncode, msg=result.stderr)
        self.assertIn("Cannot read retained image output", result.stderr)
        self.assertFalse(Path(config_card.read_text().strip()).exists())
        self.assertFalse(self.observation.exists())


def _fake_command():
    """Model caller Docker run and the real shared owner's control-file effects."""
    arguments = sys.argv[1:]
    name = Path(sys.argv[0]).name

    if name == "rm":
        if (len(arguments) >= 3) and (arguments[:2] == ["-f", "--"]):
            paths = [Path(value) for value in arguments[2:]]
            directory = paths[0].parent

            if (
                (directory.parent == Path("/tmp")) and
                directory.name.startswith("nmrnet-inference-native.") and
                all(
                    ((path.parent == directory) and ((path.name == "output") or path.name.startswith("status")))
                    for path in paths
                )
            ):
                return subprocess.run(["/bin/rm", *arguments], check=False).returncode

        if (len(arguments) != 3) or (arguments[1] != "--"):
            return 97

        destination = Path(arguments[2])
        configuration = (arguments[0] == "-rf") and destination.name.startswith("nmrnet-docker-client.")

        native_control = (
            (arguments[0] == "-rf") and
            (destination.parent == Path("/tmp")) and
            destination.name.startswith("nmrnet-inference-native.")
        )

        probe_output = (arguments[0] == "-f") and (destination.name == "ownership")

        inspection_receipt = (
            (arguments[0] == "-rf") and
            (destination.parent == Path(os.environ.get("TMPDIR", "/tmp"))) and
            re.fullmatch(r"tmp\.[A-Za-z0-9]+", destination.name) and
            (sorted(
                path.name
                for path in destination.iterdir()
            ) == ["diagnostic", "observed-id"])
        )

        if not (configuration or native_control or probe_output or inspection_receipt):
            return 97

        if configuration:
            cleanup_failure = os.environ.get("FAKE_CLIENT_CLEANUP_FAILURE")

            if cleanup_failure == "after-removal":
                subprocess.run(["/bin/rm", *arguments], check=True)

                return 23

            if cleanup_failure == "1":
                return 23

        return subprocess.run(["/bin/rm", *arguments], check=False).returncode

    inspection = (len(arguments) == 9) and (arguments[4:8] == ["image", "inspect", "--format", "{{.Id}}"])
    preload_inspection = (len(arguments) == 7) and (arguments[4:6] == ["image", "inspect"])

    if (
        (arguments[:1] != ["--config"]) or
        (arguments[2:4] != ["--host", "unix:///var/run/docker.sock"]) or
        ((not inspection) and (not preload_inspection) and (arguments[4:5] != ["run"]))
    ):
        return 97

    config = Path(arguments[1])

    observed = {
        "pid": os.getpid(),
        "process_group": os.getpgrp(),
        "sigint_ignored": signal.getsignal(signal.SIGINT) == signal.SIG_IGN,
        "config": str(config),
        "config_mode": stat.S_IMODE(config.stat().st_mode),
        "config_entries": sorted(
            path.name
            for path in config.iterdir()
        ),
        "client_environment": {
            key: value
            for (key, value) in os.environ.items()
            if key.startswith(("DOCKER_", "BUILDX_", "COMPOSE_")) or key.lower().endswith("_proxy")
        },
    }

    observation = Path(os.environ["FAKE_DOCKER_OBSERVATION"])

    staged = observation.with_suffix(".pending")

    if preload_inspection:
        if arguments[6] != ("docker.io/library/python:3.14.10-slim-bookworm@sha256:" + "a" * 64):
            return 97

        behavior = os.environ["FAKE_IMAGE_PRELOAD_BEHAVIOR"]

        if behavior not in {"available", "missing", "daemon-unavailable"}:
            return 97

        observed.update(action="image-preload-inspect", inspection_behavior=behavior)
        staged.write_text(json.dumps(observed))
        staged.replace(observation)

        if behavior == "available":
            os.write(1, (arguments[6] + "\n").encode())

            return 0

        os.write(2, b"private fixture inspection cause\n")

        if behavior == "missing":
            return 1

        return 125

    if inspection:
        if arguments[8] != ("sha256:" + "a" * 64):
            return 97

        behavior = os.environ["FAKE_INSPECTION_BEHAVIOR"]

        if behavior not in {"success", "hold"}:
            return 97

        observed["action"] = "inspect"

        if behavior != "success":
            os.write(2, b"private inspection cause\n")

        if (os.environ.get("FAKE_RECORD_INSPECTION") == "1") or (behavior == "hold"):
            staged.write_text(json.dumps(observed))
            staged.replace(observation)

        if behavior == "hold":
            while True:
                time.sleep(60)

        os.write(1, (arguments[8] + "\n").encode())

        return 0

    probe_ownership = os.environ["FAKE_PROBE_OWNERSHIP"]

    if probe_ownership not in {"0", "1"}:
        return 97

    if probe_ownership == "1":
        mounts = [arguments[index + 1] for (index, value) in enumerate(arguments) if value == "--mount"]
        outputs = [mount for mount in mounts if mount.endswith(",dst=/output")]

        if (len(outputs) != 1) or not outputs[0].startswith("type=bind,src="):
            return 97

        output = Path(outputs[0].removeprefix("type=bind,src=").removesuffix(",dst=/output"))

        if (
            (output.parent.parent != (observation.parent / "tmp")) or
            not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9]{6}_probe\.in-progress", output.parent.name) or
            (output.name != "outputs")
        ):
            return 97

        (output / "ownership").write_text("probe ownership fixture\n")
        observed["probe_output"] = str(output)

    staged.write_text(json.dumps(observed))
    staged.replace(observation)

    return int(os.environ["FAKE_RUN_STATUS"])


if __name__ == "__main__":
    if Path(sys.argv[0]).name in {"docker", "rm"}:
        raise SystemExit(_fake_command())

    unittest.main()
