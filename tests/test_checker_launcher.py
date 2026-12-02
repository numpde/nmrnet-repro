"""Exercise checker capture, publication and grants with a contained finite engine."""

from tools.container_guard import require_container

require_container()

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from make.bootstrap.acquisition.tools.work import allocate_run, clean_runs, complete_run, latest_output, write_record
from make import checker_cache
from tests.fixtures.image_outputs import image_output, publish_image
from tests.test_checker import CheckerDependencyFixture

# Both maintained test lanes set /workspace as the working directory; fixture
# source paths use that explicit runner contract rather than this file's layout.
ROOT = Path.cwd()


class CheckerLauncherTests(CheckerDependencyFixture):
    def setUp(self):
        super().setUp()
        native = self.root / "make/bootstrap/acquisition/tools/inference_native.sh"
        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_bytes(Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes())
        # Like LauncherFixture's engine log, only constructor-owned emptiness
        # certifies that no calls have been observed; writers cannot recreate it.
        for directory in ("tools", "requirements", "containers/checker", "state", "state/calls", "bin"):
            (self.root / directory).mkdir(parents=True)
        for name in (
            "checker.py",
            "checker_acquisition.py",
            "checker.sh",
            "artifacts.py",
            "container_guard.py",
            "docker.sh",
            "wheelhouse.py",
            "wheelhouse_acquire.py",
            "wheelhouse_path.sh",
            "user_namespace_map.sh",
            "acquisition_interface.sh",
            "acquisition_run.sh",
            "docker_client.sh",
            "image_lifecycle.sh",
            "git_metadata.sh",
        ):
            shutil.copyfile(ROOT / "tools" / name, self.root / "tools" / name)
        (self.root / "tools/docker.sh").rename(self.root / "tools/docker-real.sh")
        (self.root / "tools/docker.sh").write_text("""#!/bin/bash
if [[ ${1-} == --pool-owner && ${3-} == map-owner ]]; then
    if [[ ${CHECKER_FIXTURE_MAP_FAIL-} ]]; then exit 23; fi
    printf '%s\\n' "${CHECKER_FIXTURE_MAP_RESULT:-0:0}"
    exit
fi
exec bash "$(dirname "$0")/docker-real.sh" "$@"
""")
        installer = Path("make/bootstrap/acquisition/acquisition_tool/installer")
        helper = Path("make/bootstrap/acquisition/type_requirements.py")
        (self.root / helper).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / helper, self.root / helper)
        for name in (
            "tools/adapters/__init__.py",
            "tools/adapters/pip_install.py",
            "tools/container_guard.py",
            "tools/installer.py",
            "requirements/installer-release.json",
            "wheels/pip-26.2.2-py3-none-any.whl",
        ):
            destination = self.root / installer / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / installer / name, destination)
        for name in ("Dockerfile", "Dockerfile.dockerignore"):
            (self.root / "containers/checker" / name).write_text("fixture recipe\n")
        self.document["base"] = (
            "docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff"
        )
        self.write()
        self.complete()
        shutil.copyfile(self.path, self.root / "requirements/checker-dependencies.json")
        publish_image(self.root, "checker", "sha256:" + "c" * 64, "unix:///var/run/docker.sock")
        shutil.copyfile(ROOT / "make/checker_cache.py", self.root / "make/checker_cache.py")
        request = {"profile": "checker-dependencies", "engine": "unix:///var/run/docker.sock", "revision": "a" * 40, "dependencies": []}
        prepared = allocate_run(self.root, "prepare", request, "dependencies.json")
        (prepared / "outputs").mkdir()
        self.directory.rename(prepared / "outputs/dependencies")
        complete_run(self.root, prepared, {}, "success")
        self.dependency_output, _facts = latest_output(self.root, "prepare", request["engine"], request["profile"])
        self.directory = self.dependency_output.parent / "outputs/dependencies"
        (self.root / "bin/git").symlink_to(ROOT / "tests/fixtures/git_metadata.sh")
        pool = self.root / "pool"
        pool.mkdir()
        wheel = next(item["file"] for item in self.document["packages"] if item["name"] == "ruff")
        shutil.copyfile(self.shared / wheel, pool / wheel)
        streamer = pool / "wheelhouse-tool-1.0.0.pyz"
        streamer.write_text("""import json, pathlib, sys, tarfile
args = sys.argv
sources = json.loads(pathlib.Path(args[args.index("--source-allowlist") + 1]).read_text())
items = json.loads(pathlib.Path(args[args.index("--manifest") + 1]).read_text())
pool = pathlib.Path(args[args.index("--pool") + 1])
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
    for item in sources:
        tar.add(item["path"], arcname=item["destination"])
    for item in items:
        tar.add(pool / item["filename"], arcname=item["directory"] + "/" + item["filename"])
""")
        pin = hashlib.sha256(streamer.read_bytes()).hexdigest()
        asset = f"https://github.com/numpde/nmr-provider-tools/releases/download/v1/{streamer.name}#sha256={pin}\n"
        (self.root / "requirements/wheelhouse-tool-assets.in").write_text(asset)
        (self.root / "requirements/wheelhouse-acquirer-assets.in").write_text(asset)
        (self.root / "bin/docker").symlink_to(ROOT / "tests/test_checker_engine.py")
        self.retained = set()
        self.addCleanup(self._remove_retained)
        # Normal response inputs belong to this fixture; per-call additions
        # still supply raw malformed or mismatched responses deliberately.
        self.environment = {
            **os.environ,
            "NMRNET_DOCKER_CONTEXT_INPUT": "test-local",
            "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
            "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
            "PYTHONPATH": str(ROOT),
            "PATH": str(self.root / "bin") + ":" + str(Path(sys.executable).parent) + ":" + os.defpath,
            "CHECKER_FIXTURE_STATE": str(self.root / "state"),
            "NMRNET_TEST_GIT_REPOSITORY": str(self.root),
            "NMRNET_TEST_GIT_PARENT_HEAD": "a" * 40,
            "NMRNET_TEST_GIT_UPSTREAM_HEAD": "a" * 40,
            "NMRNET_TEST_GIT_STATE": "clean",
            "CHECKER_FIXTURE_BUILD_OUTPUT": "sha256:" + "d" * 64 + "\n",
            "CHECKER_FIXTURE_INSPECTED_ID": "sha256:" + "d" * 64,
            "NMRNET_WHEELHOUSE_INPUT": str(pool),
            "NMRNET_WHEELHOUSE_INPUT_ORIGIN": "command line",
            "NMRNET_SHARED_RUNTIME_IMAGE_INPUT": "sha256:" + "a" * 64,
        }

    # silent-defaults: allow-contract -- Omitted preview runs the finite checker client; explicit preview must print the same worker without another engine call; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_private_client_scrubs_poison_and_check_matches_printed_worker
    def launch(self, action, *, preview=False, additions=None):
        # silent-defaults: allow-contract -- Omitted additions supply no per-call overrides; supplied entries override the fixture environment and poison stimulus; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_private_client_scrubs_poison_and_check_matches_printed_worker
        environment = {
            **self.environment,
            "NMRNET_NETWORK_INTERFACE_INPUT": "lo",
            "DOCKER_HOST": "ambient-sentinel",
            "DOCKER_CONTEXT": "default",
            "BUILDX_BUILDER": "ambient-sentinel",
            "BUILDX_CONFIG": "ambient-sentinel",
            "DOCKER_BUILDKIT": "0",
            **(additions or {}),
        }
        command = ["bash", str(self.root / "tools/checker.sh")]
        if preview:
            command.append("--print")
        result = subprocess.run([*command, action], env=environment, text=True, capture_output=True, timeout=10, check=False)
        self._remember(result.stderr)
        return result

    def test_resume_stage_requires_an_explicit_valid_download_selector(self):
        for name in ("NMRNET_CHECKER_RESUME_STAGE_INPUT_ORIGIN", "NMRNET_CHECKER_RESUME_STAGE_INPUT"):
            if name in self.environment:
                del self.environment[name]
        origin = "NMRNET_CHECKER_RESUME_STAGE_INPUT_ORIGIN"
        value = "NMRNET_CHECKER_RESUME_STAGE_INPUT"
        ordinary = self.launch("download", preview=True)
        self.assertEqual(0, ordinary.returncode, msg=ordinary.stderr)
        self.assertNotIn("--resume-stage", ordinary.stdout)
        ignored = self.launch("download", preview=True, additions={origin: "environment", value: ".dependencies.pending-good"})
        self.assertEqual(0, ignored.returncode, msg=ignored.stderr)
        self.assertNotIn("--resume-stage", ignored.stdout)
        for additions in (
            {origin: "command line"},
            {origin: "command line", value: ""},
            {origin: "command line", value: "../bad"},
        ):
            with self.subTest(additions=additions):
                result = self.launch("download", preview=True, additions=additions)
                self.assertEqual(2, result.returncode)
                self.assertIn("RESUME_STAGE must name one retained", result.stderr)
        request = {"profile": "checker-dependencies", "engine": "unix:///var/run/docker.sock", "revision": "a" * 40, "dependencies": []}
        pending = allocate_run(self.root, "prepare", request, "dependencies.json")
        (pending / "outputs/.dependencies.pending-good").mkdir(parents=True)
        (pending / "inputs/acquisition-retired").write_text("retired\n")
        complete_run(self.root, pending, {"exit_status": 17}, "failure")
        resume_name = pending.name.removesuffix(".in-progress") + ".failed"
        valid = {origin: "command line", value: resume_name}
        selected = self.launch("download", preview=True, additions=valid)
        self.assertEqual(0, selected.returncode, msg=selected.stderr)
        self.assertIn("--resume-stage /output/.dependencies.pending-good", selected.stdout)
        rejected = self.launch("check", preview=True, additions=valid)
        self.assertEqual(2, rejected.returncode)
        self.assertIn("RESUME_STAGE must name one retained", rejected.stderr)
        self.assertEqual([], self.calls())

    def calls(self):
        # Iterating first preserves missing-directory failure instead of glob's
        # empty result. Published JSON remains the existing observation format.
        return [
            json.loads(path.read_text()) for path in sorted((self.root / "state/calls").iterdir()) if path.name.endswith(".json")
        ]

    def _remember(self, stderr):
        self.retained.update(
            Path(path)
            for path in re.findall(r"/tmp/nmrnet-(?:docker-client|inference-native|checker-admission)\.[A-Za-z0-9]+", stderr)
        )

    def _remove_retained(self):
        for path in self.retained:
            subprocess.run(["/bin/rm", "-rf", "--", str(path)], check=True)

    def _observe_wrappers(self, *names):
        for name in names:
            target = self.root / "bin" / name
            if not target.exists():
                target.symlink_to(ROOT / "tests/fixtures/checker_native_command.py")

    # silent-defaults: allow-contract -- Capture both streams unless a blocked-pipe scenario supplies its own descriptor; the removal-signal case checks exact stdout and quiet stderr; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_actual_removal_signal_finishes_quiet_cleanup_without_new_report
    def _start(self, action, additions, *, stdout=subprocess.PIPE, stderr=subprocess.PIPE):
        environment = self.environment | additions
        process = subprocess.Popen(
            ["/bin/bash", str(self.root / "tools/checker.sh"), action],
            env=environment,
            stdout=stdout,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )
        self.addCleanup(self._retire_failed_probe, process)
        return process

    def _wait_path(self, path, *, seconds):
        deadline = time.monotonic() + seconds
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(
            path.exists(), msg=f"Checker fixture observation {path.name!r} was not observed within {seconds} seconds."
        )

    def _check_operation_deadline(self, action, operations):
        # Shorten only the copied launcher's policy; the real native owner and
        # timeout executable still decide expiry, TERM grace and child joining.
        launcher = self.root / "tools/checker.sh"
        source = launcher.read_text()
        launcher.write_text(
            source.replace("dependency_check_seconds=60", "dependency_check_seconds=1").replace(
                "build_seconds=900", "build_seconds=1"
            )
        )
        self._observe_wrappers("rm")
        record = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        predecessor = record.read_text()
        ready = self.root / "state/client-ready"
        ready.unlink(missing_ok=True)
        order = self.root / "state/retirement-order.jsonl"
        order.unlink(missing_ok=True)
        before = len(self.calls())
        previous_captures = set((self.root / "tmp").glob("*_build.in-progress/inputs/build"))
        additions = {
            "CHECKER_FIXTURE_HOLD": operations[-1],
            "CHECKER_FIXTURE_HOLD_CALL": str(before + len(operations)),
            "CHECKER_FIXTURE_CHECK_RETIREMENT": "1",
        }
        process = self._start(action, additions)
        self._wait_path(ready, seconds=5)
        held = self.calls()[-1]
        self.assertEqual(str(held["pid"]), ready.read_text())
        client = Path(held["client_config"]).parent
        self.assertTrue(client.is_dir())
        captures = set((self.root / "tmp").glob("*_build.in-progress/inputs/build")) - previous_captures
        self.assertEqual(int(action == "build"), len(captures))
        stdout, stderr = process.communicate(timeout=7)
        self._remember(stderr)
        self.assertEqual(124, process.returncode, msg=stderr)
        self.assertEqual("", stdout)
        self.assertIn("deadline elapsed", stderr)
        self.assertEqual(operations, [call["arguments"][0] for call in self.calls()[before:]])
        self.assertEqual(predecessor, record.read_text())
        self.assertFalse(Path("/proc", str(held["pid"])).exists())
        self.assertFalse(client.exists())
        observed = [json.loads(line) for line in order.read_text().splitlines()]
        self.assertTrue(observed)
        self.assertTrue(all(item["client_stopped"] for item in observed))
        self.assertIn(str(client), [item["target"] for item in observed])
        for capture in captures:
            self.assertNotIn(str(capture), [item["target"] for item in observed])
            self.assertTrue(capture.is_dir())

    def test_actual_operation_deadlines_stop_client_before_checker_teardown(self):
        # Port dapp32 39819ec's test_target_deadline_stops_work_before_teardown:
        # stop each client before teardown and retain inputs borrowed by the engine.
        for action, operations in (
            ("check", ["run"]),
            ("build", ["run"]),
            ("build", ["run", "run"]),
            ("build", ["run", "run", "build"]),
        ):
            with self.subTest(action=action, operations=operations):
                self._check_operation_deadline(action, operations)

    def _retire_failed_probe(self, process):
        if process.poll() is None:
            # Only the held, unreaped caller identity and exact live native
            # anchors in its session admit rescue; old fixture PIDs do not.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            deadline = time.monotonic() + 3
            while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
                self.assertLess(time.monotonic(), deadline, msg="failed-probe caller death was not observed")
                time.sleep(0.01)
            calls_path = self.root / "state/calls"
            # silent-defaults: allow-contract -- A missing call ledger admits no ledger groups to rescue; reporter records remain separate candidates and every candidate still requires a live caller-matched anchor; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_actual_success_report_signals_finish_before_stdout_drain
            calls = self.calls() if calls_path.exists() else []
            groups = {call["process_group"] for call in calls}
            for name in ("report.json", "cleanup-report.json"):
                path = self.root / "state" / name
                if path.exists():
                    groups.add(json.loads(path.read_text())["anchor"])
            admitted = set()
            paths = set()
            for group in groups:
                with suppress(FileNotFoundError, ProcessLookupError):
                    arguments = Path("/proc", str(group), "cmdline").read_bytes().split(b"\0")
                    if (
                        os.getsid(group) == process.pid
                        and len(arguments) >= 6
                        and arguments[:2] == [b"bash", b"-c"]
                        and b"receipt=$1 parent=$2 budget=$3 timed_program=$4 deadline_signal=$5 grace=$6; shift 6"
                        in arguments[2]
                        and arguments[5] == str(process.pid).encode()
                    ):
                        os.killpg(group, signal.SIGKILL)
                        admitted.add(group)
                        paths.add(Path(arguments[4].decode()).parent)
                if group in admitted:
                    for call in calls:
                        if call["process_group"] == group:
                            paths.add(Path(call["client_config"]).parent)
                            if call["receipt_directory"] is not None:
                                paths.add(Path(call["receipt_directory"]))
            for group in admitted:
                while True:
                    try:
                        os.killpg(group, 0)
                    except ProcessLookupError:
                        break
                    self.assertLess(time.monotonic(), deadline, msg="failed-probe native group retirement was not observed")
                    time.sleep(0.01)
            self.retained.update(paths)
            process.communicate(timeout=3)

    def _full_pipe(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        os.set_blocking(writer, False)
        try:
            while True:
                os.write(writer, b"x" * 4096)
        # silent-defaults: allow-contract -- A nonblocking write refusal establishes the full-pipe stimulus; the reporter must later be positively observed blocked before cancellation; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_actual_success_report_signals_finish_before_stdout_drain
        except BlockingIOError:
            pass
        os.set_blocking(writer, True)
        return reader, writer

    def _wait_blocked_report(self, process, name, *, primary=None):
        path = self.root / "state" / name
        self._wait_path(path, seconds=5)
        observed = json.loads(path.read_text())
        if name == "report.json":
            program = '\n    printf "Checker image recorded: %s\\n" "$1"\n'
            data = [b"bash", ("sha256:" + "d" * 64).encode()]
        else:
            source = (self.root / "tools/checker.sh").read_text()
            start = "if inference_native 'checker cleanup reporting' untimed stdio bash -eu -c '"
            end = '\' bash "$inference_diagnostic"'
            self.assertEqual(1, source.count(start))
            self.assertEqual(1, source.count(end))
            program = source.split(start, 1)[1].split(end, 1)[0]
            receipt = self.calls()[-1]["receipt_directory"]
            data = [
                b"bash",
                (f"Cannot record checker image: local image inspection failed (status {primary}).\n"
                 f"Checker inspection receipt directory before publication: {receipt}. "
                 "Inspect the dated run if publication moved it.\n").encode(),
                b"",
                b"0",
            ]
        expected = [b"bash", b"-eu", b"-c", program.encode(), *data]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                command = Path("/proc", str(observed["pid"]), "cmdline").read_bytes().split(b"\0")[:-1]
                waiting = Path("/proc", str(observed["pid"]), "wchan").read_text().strip()
                anchor = Path("/proc", str(observed["anchor"]), "cmdline").read_bytes().split(b"\0")
                if (
                    command == expected
                    and waiting in {"pipe_write", "anon_pipe_write"}
                    and os.getpgid(observed["pid"]) == observed["anchor"]
                    and os.getsid(observed["anchor"]) == process.pid
                    and len(anchor) >= 6
                    and b"receipt=$1 parent=$2 budget=$3 timed_program=$4 deadline_signal=$5 grace=$6; shift 6" in anchor[2]
                    and anchor[5] == str(process.pid).encode()
                ):
                    return observed
            # silent-defaults: allow-contract -- A process disappearing during proc reads supplies no positive match; retry only until the existing deadline, then fail unless the exact blocked reporter and caller anchor were observed; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_actual_success_report_signals_finish_before_stdout_drain
            except (FileNotFoundError, ProcessLookupError):
                pass
            time.sleep(0.01)
        raise AssertionError("actual checker reporter was not observed waiting on its full output pipe under the held owner")

    def test_constructor_responses_override_ambient_faults(self):
        with patch.dict(
            os.environ,
            {
                "CHECKER_FIXTURE_MALFORMED_ID": "1",
                "CHECKER_FIXTURE_WRONG_ID": "1",
                "CHECKER_FIXTURE_BUILD_OUTPUT": "ambient malformed\n",
                "CHECKER_FIXTURE_INSPECTED_ID": "sha256:" + "e" * 64,
            },
        ):
            fixture = CheckerLauncherTests()
            # A manually set-up case reports cleanup failure through its bool;
            # the parent's _callCleanup ignores returns, so assert at teardown.
            # CPython 3.12.12 doCleanups/_callCleanup:
            # https://raw.githubusercontent.com/python/cpython/v3.12.12/Lib/unittest/case.py
            self.addCleanup(lambda: self.assertTrue(fixture.doCleanups(), msg="Nested checker fixture cleanup failed."))
            fixture.setUp()
            result = fixture.launch("build")
        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertEqual("Checker image recorded: sha256:" + "d" * 64 + "\n", result.stdout)
        self.assertEqual("sha256:" + "d" * 64, json.loads(image_output(fixture.root, "checker", "unix:///var/run/docker.sock").read_text())["images"][0]["id"])

    def test_missing_selected_response_fails_without_inventing_response_effects(self):
        record = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        predecessor = record.read_bytes()
        for field, cause_file, operations in (
            ("CHECKER_FIXTURE_BUILD_OUTPUT", "logs/build.log", ["run", "run", "build"]),
            ("CHECKER_FIXTURE_INSPECTED_ID", "inputs/build/admission/stderr", ["run", "run", "build", "image"]),
        ):
            with self.subTest(field=field):
                before_calls = len(self.calls())
                before_runs = set((self.root / "tmp").glob("*_build.in-progress"))
                value = self.environment.pop(field)
                try:
                    result = self.launch("build")
                    self.assertEqual(1, result.returncode, msg=result.stderr)
                    self.assertEqual("", result.stdout)
                    self.assertEqual(predecessor, record.read_bytes())
                    self.assertEqual(operations, [call["arguments"][0] for call in self.calls()[before_calls:]])
                    evidence = list(set((self.root / "tmp").glob("*_build.in-progress")) - before_runs)
                    self.assertEqual(1, len(evidence), msg=result.stderr)
                    self.assertIn(f"KeyError: '{field}'".encode(), (evidence[0] / cause_file).read_bytes())
                    if field == "CHECKER_FIXTURE_BUILD_OUTPUT":
                        self.assertFalse((self.root / "state/build.json").exists())
                        self.assertFalse((self.root / "state/label").exists())
                        failed = self.launch("build", additions={"CHECKER_FIXTURE_BUILD_FAIL": "1"})
                        self.assertEqual(7, failed.returncode, msg=failed.stderr)
                        self.assertEqual("", failed.stdout)
                        self.assertEqual(predecessor, record.read_bytes())
                    else:
                        receipt = Path(self.calls()[-1]["receipt_directory"])
                        self.assertEqual(evidence[0] / "inputs/build/admission", receipt)
                        self.assertEqual(b"", (receipt / "stdout").read_bytes())
                finally:
                    self.environment[field] = value

    def test_owned_empty_call_ledger_and_lost_ledger_have_distinct_authority(self):
        ledger = self.root / "state/calls"
        self.assertTrue(ledger.is_dir())
        self.assertEqual([], self.calls())
        ordinary = self.launch("check")
        self.assertEqual(0, ordinary.returncode, msg=ordinary.stderr)
        calls = self.calls()
        self.assertEqual(1, len(calls))
        self.assertEqual("run", calls[0]["arguments"][0])
        (ledger / "000000.json").unlink()
        ledger.rmdir()
        with self.assertRaises(FileNotFoundError):
            self.calls()
        record = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        predecessor = record.read_bytes()
        record.write_bytes(predecessor)
        rejected = self.launch("build")
        self.assertEqual(1, rejected.returncode, msg=rejected.stderr)
        self.assertEqual("", rejected.stdout)
        cause = f"FileNotFoundError: [Errno 2] No such file or directory: '{ledger}'"
        self.assertIn(cause, rejected.stderr)
        self.assertFalse(ledger.exists())
        self.assertEqual([], list((self.root / "state").iterdir()))
        self.assertEqual(predecessor, record.read_bytes())
        self.assertEqual(record, image_output(self.root, "checker", "unix:///var/run/docker.sock"))

    def test_offline_build_retains_consumed_bytes_and_records_observed_id(self):
        selected = self.root / "tools/checker.py"
        expected = hashlib.sha256(selected.read_bytes()).hexdigest()
        installer = Path("make/bootstrap/acquisition/acquisition_tool/installer")
        installer_inputs = [
            installer / name
            for name in (
                "tools/adapters/__init__.py",
                "tools/adapters/pip_install.py",
                "tools/container_guard.py",
                "tools/installer.py",
                "requirements/installer-release.json",
                "wheels/pip-26.2.2-py3-none-any.whl",
            )
        ]
        installer_inputs.append(Path("make/bootstrap/acquisition/type_requirements.py"))
        installer_hashes = {str(path): hashlib.sha256((self.root / path).read_bytes()).hexdigest() for path in installer_inputs}
        result = self.launch("build", additions={"CHECKER_FIXTURE_MUTATE": str(selected), "CHECKER_FIXTURE_PROBE_LEASE": "1"})
        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertTrue((self.root / "state/build-lease-held").exists())
        evidence = json.loads((self.root / "state/build.json").read_text())
        self.assertEqual(expected, evidence["manifest"]["tools/checker.py"])
        for path, digest in installer_hashes.items():
            self.assertEqual(digest, evidence["manifest"][path])
        declared = {item["file"] for item in self.document["packages"] if item["name"] != "ruff"}
        streamed = {
            name.removeprefix("checker-dependencies/")
            for name in evidence["manifest"]
            if name.startswith("checker-dependencies/")
        }
        self.assertEqual(declared | {".complete"}, streamed)
        self.assertNotEqual(Path(evidence["context"]), self.root)
        output = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        context = output.parent / "inputs/build/context"
        self.assertTrue(context.is_dir())
        self.assertTrue((context.parent / "dependencies").is_dir())
        self.assertEqual(expected, hashlib.sha256((context / "tools/checker.py").read_bytes()).hexdigest())
        self.assertEqual("sha256:" + "d" * 64, json.loads(output.read_text())["images"][0]["id"])
        request = json.loads((output.parent / 'inputs/request.json').read_text())
        self.assertEqual([], request['dependencies'])
        self.assertEqual(self.dependency_output.parent.name, request['source_run'])
        calls = self.calls()
        self.assertEqual(["run", "run", "build", "image"], [call["arguments"][0] for call in calls])
        self.assertTrue(all(not call["ambient_engine"] for call in calls))
        self.assertTrue(all(call["buildkit"] == "1" for call in calls))
        build = next(call["arguments"] for call in calls if call["arguments"][0] == "build")
        self.assertEqual("default", build[build.index("--builder") + 1])

    def test_build_failure_and_wrong_observed_id_preserve_predecessor_and_captured_inputs(self):
        record = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        previous = record.read_bytes()
        for additions in ({"CHECKER_FIXTURE_BUILD_FAIL": "1"}, {"CHECKER_FIXTURE_INSPECTED_ID": "sha256:" + "e" * 64}):
            with self.subTest(additions=additions):
                result = self.launch("build", additions=additions)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(previous, record.read_bytes())
                self.assertEqual(record, image_output(self.root, "checker", "unix:///var/run/docker.sock"))
                evidence = json.loads((self.root / "state/build.json").read_text())
                self.assertTrue(Path(evidence["context"]).is_dir())
                self.assertTrue(Path(evidence["dependencies"]).is_dir())
    def test_check_preview_is_offline_readonly_and_download_only_writes_owned_stage(self):
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))
        check = self.launch("check", preview=True)
        self.assertEqual(0, check.returncode, msg=check.stderr)
        arguments = shlex.split(check.stdout)
        self.assertEqual("none", arguments[arguments.index("--network") + 1])
        mounts = [arguments[index + 1] for index, value in enumerate(arguments) if value == "--mount"]
        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        download = self.launch("download", preview=True)
        self.assertEqual(0, download.returncode, msg=download.stderr)
        worker = shlex.split(download.stdout.splitlines()[-1].split("Online worker: ", 1)[1])
        mounts = [worker[index + 1] for index, value in enumerate(worker) if value == "--mount"]
        writable = [mount for mount in mounts if not mount.endswith(",readonly")]
        self.assertEqual(
            [f"type=bind,src={self.root}/tmp/20000101-000000-000000_prepare.in-progress/outputs,dst=/output", f"type=bind,src={self.root}/pool,dst=/wheelhouse"], writable
        )
        self.assertNotIn("/var/run/docker.sock", " ".join(mounts))
        self.assertEqual(before, sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")))

    def test_private_client_scrubs_poison_and_check_matches_printed_worker(self):
        poison = self.root / "poison"
        poison.mkdir()
        (poison / "config.json").write_text('{"proxies":{"default":{"httpsProxy":"poison"}}}')
        forbidden = (
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_TLS",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "DOCKER_AUTH_CONFIG",
            "DOCKER_CONFIG",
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
        result = self.launch("check", additions={**dict.fromkeys(forbidden, "poison"), "DOCKER_CONFIG": str(poison)})
        self.assertEqual(0, result.returncode, msg=result.stderr)
        call = self.calls()[-1]
        self.assertEqual([], call["config_entries"])
        self.assertEqual(0o700, call["config_mode"])
        self.assertEqual({"DOCKER_BUILDKIT": "1"}, call["environment"])
        self.assertTrue((poison / "config.json").is_file())
        self.assertFalse(Path(call["client_config"]).parent.exists())
        printed = self.launch("check", preview=True)
        self.assertEqual(0, printed.returncode, msg=printed.stderr)
        arguments = shlex.split(printed.stdout)
        arguments = arguments[arguments.index("run") :]
        self.assertEqual("<mapped-owner>", arguments[arguments.index("--user") + 1])
        arguments[arguments.index("--user") + 1] = "0:0"
        original_mount = f'type=bind,src={self.directory},dst=/dependencies,readonly'
        check_output, _facts = latest_output(self.root, 'check', 'unix:///var/run/docker.sock', 'checker-dependencies')
        snapshot = check_output.parent / 'inputs/dependencies'
        invocation_snapshot = check_output.parent.with_name(check_output.parent.name + '.in-progress') / 'inputs/dependencies'
        captured_mount = f'type=bind,src={invocation_snapshot},dst=/dependencies,readonly'
        self.assertIn(captured_mount, call['arguments'])
        for original in self.directory.iterdir():
            captured = snapshot / original.name
            self.assertEqual(original.read_bytes(), captured.read_bytes())
            self.assertNotEqual(original.stat().st_ino, captured.stat().st_ino)
        arguments[arguments.index(original_mount)] = captured_mount
        self.assertEqual(call["arguments"], arguments)
        self.assertEqual(1, len(self.calls()))

    def test_missing_selected_dependency_snapshot_does_not_fall_back(self):
        request = {'profile': 'checker-dependencies', 'engine': 'unix:///var/run/docker.sock', 'revision': 'a' * 40, 'dependencies': []}
        prepared = allocate_run(self.root, 'prepare', request, 'dependencies.json')
        (prepared / 'outputs').mkdir()
        shutil.copytree(self.directory, prepared / 'outputs/dependencies')
        complete_run(self.root, prepared, {}, 'success')
        selected, _facts = latest_output(self.root, 'prepare', request['engine'], request['profile'])
        shutil.rmtree(selected.parent)
        consumer = allocate_run(self.root, 'check', request, 'check.json')
        with self.assertRaises(KeyError):
            checker_cache.snapshot(self.root, selected, consumer)
        self.assertFalse((consumer / 'inputs/dependencies').exists())
        self.assertTrue(self.directory.is_dir())
        self.assertEqual([], self.calls())

    def test_resume_refuses_unconfirmed_retirement_without_allocating_a_retry(self):
        request = {'profile': 'checker-dependencies', 'engine': 'unix:///var/run/docker.sock', 'revision': 'a' * 40, 'dependencies': []}
        source = allocate_run(self.root, 'prepare', request, 'dependencies.json')
        (source / 'outputs/.dependencies.pending-original').mkdir(parents=True)
        before = sorted(path.name for path in (self.root / 'tmp').iterdir())
        with self.assertRaises(FileNotFoundError):
            checker_cache.begin(self.root, request['engine'], request['revision'], str(self.root / 'pool'), source.name)
        self.assertEqual(before, sorted(path.name for path in (self.root / 'tmp').iterdir()))
        self.assertEqual([], self.calls())

    def test_completed_dependency_reuse_requires_fresh_native_verification(self):
        original = self.dependency_output.parent
        before = {path.name: (path.read_bytes(), path.stat().st_ino) for path in self.directory.iterdir()}
        self.assertFalse((original / 'inputs/acquisition-retired').exists())
        retry, leaf = checker_cache.begin(
            self.root, 'unix:///var/run/docker.sock', 'b' * 40, str(self.root / 'pool'), original.name,
        )
        copied = retry / 'outputs' / leaf
        self.assertEqual('.dependencies.pending-reuse', leaf)
        self.assertEqual(set(before) - {'.complete'}, {path.name for path in copied.iterdir()})
        for path in copied.iterdir():
            self.assertEqual(before[path.name][0], path.read_bytes())
            self.assertNotEqual(before[path.name][1], path.stat().st_ino)
        self.assertEqual(before, {path.name: (path.read_bytes(), path.stat().st_ino) for path in self.directory.iterdir()})
        self.assertFalse((retry / 'dependencies.json').exists())
        self.assertEqual([], self.calls())

    def test_dependency_copy_failure_is_settled_before_native_work(self):
        before = set((self.root / 'tmp').iterdir())
        with patch.object(checker_cache, 'copy_dependencies', side_effect=OSError('copy failed')):
            with self.assertRaisesRegex(OSError, 'copy failed'):
                checker_cache.begin(
                    self.root, 'unix:///var/run/docker.sock', 'b' * 40, str(self.root / 'pool'), self.dependency_output.parent.name,
                )
        failed, = set((self.root / 'tmp').iterdir()) - before
        self.assertTrue(failed.name.endswith('.failed'))
        self.assertEqual('failure', json.loads((failed / 'dependencies.json').read_text())['outcome'])
        self.assertTrue(self.directory.is_dir())
        self.assertEqual([], self.calls())

    def test_resume_copies_retired_pending_payload_and_preserves_original(self):
        request = {'profile': 'checker-dependencies', 'engine': 'unix:///var/run/docker.sock', 'revision': 'a' * 40, 'dependencies': []}
        source = allocate_run(self.root, 'prepare', request, 'dependencies.json')
        pending = source / 'outputs/.dependencies.pending-original'
        pending.mkdir(parents=True)
        (pending / 'partial').write_bytes(b'original partial bytes')
        (source / 'inputs/acquisition-retired').write_text('retired\n')
        complete_run(self.root, source, {'exit_status': 17}, 'failure')
        original = source.with_name(source.name.removesuffix('.in-progress') + '.failed')
        retry, leaf = checker_cache.begin(self.root, request['engine'], request['revision'], str(self.root / 'pool'), original.name)
        self.assertEqual('.dependencies.pending-original', leaf)
        previous = original / 'outputs' / leaf / 'partial'
        copied = retry / 'outputs' / leaf / 'partial'
        self.assertEqual(b'original partial bytes', copied.read_bytes())
        self.assertEqual(b'original partial bytes', previous.read_bytes())
        self.assertNotEqual(previous.stat().st_ino, copied.stat().st_ino)
        retry_request = json.loads((retry / 'inputs/request.json').read_text())
        self.assertEqual([], retry_request['dependencies'])
        self.assertEqual(original.name, retry_request['source_run'])
        facts = json.loads((original / 'dependencies.json').read_text())
        facts['completed_at'] = (datetime.now(UTC) - timedelta(days=31)).isoformat()
        write_record(original / 'dependencies.json', facts)
        clean_runs(self.root)
        self.assertFalse(original.exists())
        self.assertEqual(b'original partial bytes', copied.read_bytes())
        self.assertEqual([], self.calls())

    def test_check_preserves_native_status_and_streams(self):
        expected = hashlib.sha256((self.root / "requirements/checker-dependencies.json").read_bytes()).hexdigest() + "\n"
        for status in (0, 37):
            with self.subTest(status=status):
                result = self.launch("check", additions={"CHECKER_FIXTURE_RUN_STATUS": str(status)})
                self.assertEqual(status, result.returncode, msg=result.stderr)
                self.assertEqual(expected, result.stdout)
                self.assertIn("checker run diagnostic\n", result.stderr)
                self.assertFalse(Path(self.calls()[-1]["client_config"]).parent.exists())

    def test_checker_uses_mapped_owner_and_refuses_unverified_mapping(self):
        result = self.launch("check", additions={"CHECKER_FIXTURE_MAP_RESULT": "42:43"})
        self.assertEqual(0, result.returncode, msg=result.stderr)
        arguments = self.calls()[-1]["arguments"]
        self.assertEqual("42:43", arguments[arguments.index("--user") + 1])
        for additions in ({"CHECKER_FIXTURE_MAP_FAIL": "1"}, {"CHECKER_FIXTURE_MAP_RESULT": "bad"}):
            with self.subTest(additions=additions):
                before = self.calls()
                result = self.launch("check", additions=additions)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual(before, self.calls())

    def test_failed_captured_verification_retains_borrowed_inputs(self):
        result = self.launch("build", additions={"CHECKER_FIXTURE_RUN_STATUS": "37", "CHECKER_FIXTURE_RUN_STATUS_CALL": "2"})
        self.assertEqual(37, result.returncode, msg=result.stderr)
        self.assertEqual("checker run diagnostic\n", result.stderr)
        captures = list((self.root / "tmp").glob("*_build.in-progress/inputs/build"))
        self.assertEqual(1, len(captures))
        self.assertTrue((captures[0] / "dependencies").is_dir())
        self.assertTrue(captures[0].parent.parent.name.endswith('.in-progress'))
        self.assertEqual(["run", "run"], [call["arguments"][0] for call in self.calls()])
        self.assertEqual("sha256:" + "c" * 64, json.loads(image_output(self.root, "checker", "unix:///var/run/docker.sock").read_text())["images"][0]["id"])

    def test_raw_combined_receipt_and_build_identity_gate_publication(self):
        good = self.launch("build")
        self.assertEqual(0, good.returncode, msg=good.stderr)
        self.assertEqual("Checker image recorded: sha256:" + "d" * 64 + "\n", good.stdout)
        self.assertFalse(Path(self.calls()[-1]["receipt_directory"]).exists())
        record = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        predecessor = record.read_text()
        for fault in ("malformed-build", "missing-lf", "extra-lf", "wrong-label", "cap-stdout", "cap-stderr", "link", "fifo"):
            with self.subTest(fault=fault):
                before = len(self.calls())
                # silent-defaults: allow-contract -- Malformed build output and malformed inspection receipts are explicit faults at different admission phases; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_raw_combined_receipt_and_build_identity_gate_publication
                additions = (
                    {"CHECKER_FIXTURE_BUILD_OUTPUT": "malformed\n"}
                    if fault == "malformed-build"
                    else {"CHECKER_FIXTURE_RECEIPT": fault}
                )
                result = self.launch("build", additions=additions)
                self.assertEqual(2, result.returncode, msg=result.stderr)
                self.assertEqual(predecessor, record.read_text())
                calls = self.calls()[before:]
                # silent-defaults: allow-contract -- Malformed build identity must stop before inspection; the seven inspection-receipt faults expect that one additional engine call, with the predecessor image record preserved in every case; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_raw_combined_receipt_and_build_identity_gate_publication
                self.assertEqual(
                    ["run", "run", "build"] + ([] if fault == "malformed-build" else ["image"]),
                    [call["arguments"][0] for call in calls],
                )
                evidence = json.loads((self.root / "state/build.json").read_text())
                # The fake engine consumed the stream before replying. Joined
                # local readers no longer borrow capture, even for a refused ID.
                self.assertTrue(Path(evidence["context"]).parent.is_dir())
                self.assertFalse(Path(calls[-1]["client_config"]).parent.exists())
                if fault != "malformed-build":
                    receipt = Path(calls[-1]["receipt_directory"])
                    self.retained.add(receipt)
                    self.assertTrue(receipt.is_dir())
                    self.assertIn(str(receipt), result.stderr)
                    if fault.startswith("cap-"):
                        # silent-defaults: allow-contract -- Each cap scenario names the private stream whose observed receipt must reach the byte ceiling; proof=tests/test_checker_launcher.py::CheckerLauncherTests.test_raw_combined_receipt_and_build_identity_gate_publication
                        stream = "stdout" if fault == "cap-stdout" else "stderr"
                        self.assertEqual(4096, (receipt / stream).stat().st_size)
                        self.assertIn("4096-byte limit", result.stderr)
                    elif fault in {"link", "fifo"}:
                        self.assertIn("regular files without symlinks", result.stderr)

    def test_ordinary_inspection_signal_statuses_keep_private_daemon_cause(self):
        self._observe_wrappers("bash")
        for status in (129, 130, 143):
            with self.subTest(status=status):
                reporter = self.root / "state/cleanup-report.json"
                reporter.unlink(missing_ok=True)
                additions = {"CHECKER_FIXTURE_INSPECT_STATUS": str(status)}
                if status == 130:
                    reader, writer = self._full_pipe()
                    process = self._start("build", additions, stderr=writer)
                    os.close(writer)
                    self._wait_blocked_report(process, "cleanup-report.json", primary=130)
                    self.assertIsNone(process.poll())
                    # Ordinary130 still owns a useful report; release its full
                    # pipe only after proving the actual publisher is waiting.
                    os.read(reader, 65536)
                    stdout, _ = process.communicate(timeout=5)
                    stderr = os.read(reader, 65536).decode()
                    result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
                    self._remember(stderr)
                else:
                    result = self.launch("build", additions=additions)
                self.assertEqual(status, result.returncode, msg=result.stderr)
                self.assertIn("local image inspection failed", result.stderr)
                receipt = Path(self.calls()[-1]["receipt_directory"])
                self.retained.add(receipt)
                self.assertIn(str(receipt), result.stderr)
                self.assertEqual(b"checker daemon cause\n", (receipt / "stderr").read_bytes())
                self.assertFalse(Path(self.calls()[-1]["client_config"]).parent.exists())
                self.assertTrue(Path(json.loads((self.root / "state/build.json").read_text())["context"]).parent.is_dir())
                self.assertEqual("sha256:" + "c" * 64, json.loads(image_output(self.root, "checker", "unix:///var/run/docker.sock").read_text())["images"][0]["id"])

    def test_client_removal_failures_report_attempt_truth(self):
        self._observe_wrappers("rm")
        for primary, deletion in ((0, False), (37, False), (0, True)):
            with self.subTest(primary=primary, deletion=deletion):
                additions = {
                    "CHECKER_FIXTURE_CLIENT_CLEANUP_FAIL": "delete" if deletion else "retain",
                    "CHECKER_FIXTURE_RUN_STATUS": str(primary),
                }
                result = self.launch("check", additions=additions)
                self.assertEqual(primary or 41, result.returncode, msg=result.stderr)
                target = Path(self.calls()[-1]["client_config"]).parent
                self.retained.add(target)
                self.assertEqual(not deletion, target.exists())
                self.assertIn(str(target), result.stderr)

    def test_unknown_inspection_startup_retains_all_paths_without_next_owner(self):
        self._observe_wrappers("bash", "mv")
        result = self.launch("build", additions={"CHECKER_FIXTURE_READY_FAIL": "inspect"})
        self.assertEqual(1, result.returncode, msg=result.stderr)
        self.assertEqual("ready-failure\n", (self.root / "state/ready-fault").read_text())
        self.assertEqual("4", (self.root / "state/ready-count").read_text())
        self.assertEqual(["run", "run", "build"], [call["arguments"][0] for call in self.calls()])
        self.assertIn("Checker native retirement is unconfirmed", result.stderr)
        self.assertTrue(Path(self.calls()[-1]["client_config"]).parent.is_dir())
        self.assertTrue(Path(json.loads((self.root / "state/build.json").read_text())["context"]).parent.is_dir())
        receipts = list((self.root / "tmp").glob("*_build.in-progress/inputs/build/admission"))
        self.assertEqual(1, len(receipts))
        self.assertTrue(receipts[0].is_dir())
        self.assertFalse((self.root / "state/cleanup-report.json").exists())
        self.assertFalse((self.root / "state/report.json").exists())
        self.assertEqual("sha256:" + "c" * 64, json.loads(image_output(self.root, "checker", "unix:///var/run/docker.sock").read_text())["images"][0]["id"])

    def test_actual_inspection_signals_exit_before_draining_full_stderr(self):
        self._observe_wrappers("bash")
        record = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        predecessor = record.read_text()
        for interrupt, status in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(interrupt=interrupt):
                ready = self.root / "state/client-ready"
                ready.unlink(missing_ok=True)
                reader, writer = self._full_pipe()
                process = self._start("build", {"CHECKER_FIXTURE_HOLD": "inspect"}, stderr=writer)
                os.close(writer)
                try:
                    self._wait_path(ready, seconds=5)
                except AssertionError as failure:
                    failure.add_note(f"Observed fixture calls: {self.calls()}; launcher status: {process.poll()}")
                    raise
                call = self.calls()[-1]
                self.assertEqual(["image", "inspect"], call["arguments"][:2])
                self.assertEqual(str(call["pid"]), ready.read_text())
                self.assertEqual(call["process_group"], os.getpgid(call["pid"]))
                receipt = Path(call["receipt_directory"])
                self.retained.add(receipt)
                process.send_signal(interrupt)
                self.assertEqual(status, process.wait(timeout=5))
                # The sole signal retires the actual native client and completes
                # permitted cleanup before ANY stderr bytes are drained.
                self.assertFalse(Path("/proc", str(call["pid"])).exists())
                self.assertFalse(Path(call["client_config"]).parent.exists())
                self.assertTrue(Path(json.loads((self.root / "state/build.json").read_text())["context"]).parent.is_dir())
                self.assertTrue(receipt.is_dir())
                self.assertEqual(predecessor, record.read_text())
                self.assertFalse((self.root / "state/cleanup-report.json").exists())
                process.communicate(timeout=3)
                self.assertEqual({ord("x")}, set(os.read(reader, 65536)))

    def test_actual_check_signals_retire_client_before_configuration(self):
        for interrupt, status in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(interrupt=interrupt):
                ready = self.root / "state/client-ready"
                ready.unlink(missing_ok=True)
                process = self._start("check", {"CHECKER_FIXTURE_HOLD": "run"})
                self._wait_path(ready, seconds=5)
                call = self.calls()[-1]
                process.send_signal(interrupt)
                _, stderr = process.communicate(timeout=5)
                self._remember(stderr)
                self.assertEqual(status, process.returncode, msg=stderr)
                self.assertFalse(Path("/proc", str(call["pid"])).exists())
                self.assertFalse(Path(call["client_config"]).parent.exists())
                self.assertEqual("", stderr)

    def test_actual_success_report_signals_finish_before_stdout_drain(self):
        self._observe_wrappers("bash")
        for interrupt, status in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(interrupt=interrupt):
                report = self.root / "state/report.json"
                report.unlink(missing_ok=True)
                reader, writer = self._full_pipe()
                process = self._start("build", {}, stdout=writer)
                os.close(writer)
                observed = self._wait_blocked_report(process, "report.json")
                call = self.calls()[-1]
                record = image_output(self.root, "checker", "unix:///var/run/docker.sock")
                record_inode = record.stat().st_ino
                self.assertEqual("sha256:" + "d" * 64, json.loads(record.read_text())["images"][0]["id"])
                process.send_signal(interrupt)
                self.assertEqual(status, process.wait(timeout=5))
                self.assertEqual("sha256:" + "d" * 64, json.loads(record.read_text())["images"][0]["id"])
                self.assertEqual(record_inode, record.stat().st_ino)
                self.assertFalse(Path("/proc", str(observed["pid"])).exists())
                self.assertFalse(Path(call["client_config"]).parent.exists())
                retained = record.parent / "inputs/build"
                receipt = retained / "admission"
                self.assertTrue(receipt.is_dir())
                self.assertEqual(137, (receipt / "stdout").stat().st_size)
                self.assertTrue((retained / "context").is_dir())
                _, stderr = process.communicate(timeout=3)
                self.assertEqual("", stderr)
                self.assertEqual({ord("x")}, set(os.read(reader, 65536)))

    def test_actual_removal_signal_finishes_quiet_cleanup_without_new_report(self):
        self._observe_wrappers("bash", "rm")
        process = self._start("build", {"CHECKER_FIXTURE_HOLD_REMOVAL": "1"})
        # This marker follows build completion and success reporting; allow
        # bounded setup time while cancellation must still complete in five seconds.
        self._wait_path(self.root / "state/removal-ready", seconds=15)
        call = self.calls()[-1]
        process.send_signal(signal.SIGTERM)
        (self.root / "state/removal-release").write_text("release\n")
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(143, process.returncode, msg=stderr)
        self.assertEqual("Checker image recorded: sha256:" + "d" * 64 + "\n", stdout)
        self.assertEqual("", stderr)
        self.assertFalse(Path(call["client_config"]).parent.exists())
        self.assertFalse(Path(call["receipt_directory"]).exists())
        output = image_output(self.root, "checker", "unix:///var/run/docker.sock")
        self.assertTrue((output.parent / "inputs/build/context").is_dir())
        self.assertFalse((self.root / "state/cleanup-report.json").exists())
        self.assertEqual("sha256:" + "d" * 64, json.loads(image_output(self.root, "checker", "unix:///var/run/docker.sock").read_text())["images"][0]["id"])

    def test_cleanup_report_actual_signal_overrides_primary_but_ordinary130_does_not(self):
        self._observe_wrappers("bash")
        ordinary = self.launch(
            "build", additions={"CHECKER_FIXTURE_INSPECT_STATUS": "37", "CHECKER_FIXTURE_REPORT_STATUS": "130"}
        )
        self.assertEqual(37, ordinary.returncode, msg=ordinary.stderr)
        receipt = Path(self.calls()[-1]["receipt_directory"])
        self.retained.add(receipt)
        self.assertEqual(b"checker daemon cause\n", (receipt / "stderr").read_bytes())
        (self.root / "state/cleanup-report.json").unlink()
        reader, writer = self._full_pipe()
        process = self._start("build", {"CHECKER_FIXTURE_INSPECT_STATUS": "37"}, stderr=writer)
        os.close(writer)
        observed = self._wait_blocked_report(process, "cleanup-report.json", primary=37)
        call = self.calls()[-1]
        receipt = Path(call["receipt_directory"])
        self.retained.add(receipt)
        self.assertFalse(Path(call["client_config"]).parent.exists())
        process.send_signal(signal.SIGINT)
        self.assertEqual(130, process.wait(timeout=5))
        self.assertFalse(Path("/proc", str(observed["pid"])).exists())
        self.assertEqual(b"checker daemon cause\n", (receipt / "stderr").read_bytes())
        self.assertEqual("sha256:" + "c" * 64, json.loads(image_output(self.root, "checker", "unix:///var/run/docker.sock").read_text())["images"][0]["id"])
        process.communicate(timeout=3)
        self.assertEqual({ord("x")}, set(os.read(reader, 65536)))
