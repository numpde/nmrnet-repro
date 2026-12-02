"""Check tool admission and the maintained launchers without network or builds."""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from make.bootstrap.acquisition.tools.work import allocate_run, publish_images
from tests.fixtures.package_outputs import publish_lock

MODULES = (
    "checker",
    "checker_acquisition",
    "artifacts",
    "build_unicore",
    "package_lock",
    "probe",
    "provider_environment",
    "provider_consumer_tests",
    "provider_test_environment",
    "rdkit_environment",
    "rdkit_runtime_tests",
    "wheelhouse",
    "wheelhouse_acquire",
)


class GuardedToolingTests(unittest.TestCase):
    def test_plain_file_entrypoints_reject_without_package_search_path(self):
        """Unsupported file invocation must stop, even before guard resolution.

        These fresh processes remain inside the test container. Importable-path
        tests separately establish the shared guard's diagnostic contract.
        """
        environment = dict(os.environ)
        # silent-defaults: allow-pop-default -- Remove inherited admission for the unsupported fresh-file invocation; proof=tests/test_guarded_tooling.py::GuardedToolingTests.test_plain_file_entrypoints_reject_without_package_search_path
        environment.pop("NMRNET_IN_CONTAINER", None)
        # silent-defaults: allow-pop-default -- Remove inherited package search paths so unsupported file invocation must reject without work; proof=tests/test_guarded_tooling.py::GuardedToolingTests.test_plain_file_entrypoints_reject_without_package_search_path
        environment.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as directory:
            for path in sorted(Path("tools").glob("*.py")):
                # The shared guard defines admission; importing it owns no work.
                if path.name == "container_guard.py":
                    continue
                with self.subTest(tool=path.name):
                    result = subprocess.run(
                        [sys.executable, "-B", str(path.resolve())],
                        cwd=directory,
                        env=environment,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual("", result.stdout)
                    self.assertEqual([], list(Path(directory).iterdir()))

    def test_missing_or_invalid_marker_blocks_import_and_entrypoints(self):
        with tempfile.TemporaryDirectory() as directory:
            for module in MODULES:
                invocations = (
                    ["-c", f"import tools.{module}"],
                    ["-m", f"tools.{module}", "--help"],
                    [str(Path("tools", module + ".py").resolve()), "--help"],
                )
                for marker in (None, "0"):
                    environment = {**os.environ, "PYTHONPATH": str(Path.cwd())}
                    # silent-defaults: allow-pop-default -- Remove inherited admission before checking the shared guard's absent and invalid marker diagnostics; proof=tests/test_guarded_tooling.py::GuardedToolingTests.test_missing_or_invalid_marker_blocks_import_and_entrypoints
                    environment.pop("NMRNET_IN_CONTAINER", None)
                    if marker is not None:
                        environment["NMRNET_IN_CONTAINER"] = marker
                    for invocation in invocations:
                        with self.subTest(module=module, marker=marker, invocation=invocation):
                            result = subprocess.run(
                                [sys.executable, "-B", *invocation],
                                cwd=directory,
                                env=environment,
                                text=True,
                                capture_output=True,
                                check=False,
                            )
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("maintained Make target", result.stderr)
                            self.assertNotIn("Traceback", result.stderr)
                            self.assertEqual("", result.stdout)
                            self.assertEqual([], list(Path(directory).iterdir()))

    def test_exact_marker_permits_fresh_import_without_running_commands(self):
        for module in MODULES:
            with self.subTest(module=module):
                result = subprocess.run(
                    [
                        str(Path(sys.base_prefix) / "bin/python") if module == "rdkit_environment" else sys.executable,
                        "-B",
                        "-c",
                        f"import tools.{module}",
                    ],
                    env={**os.environ, "NMRNET_IN_CONTAINER": "1"},
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(0, result.returncode, msg=result.stderr)
                self.assertEqual("", result.stdout)
                self.assertEqual("", result.stderr)


class ToolingLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "tools").mkdir()
        (self.root / "make").mkdir()
        shutil.copytree(Path("make/bootstrap"), self.root / "make/bootstrap")
        (self.root / "make/images.py").write_bytes(Path("make/images.py").read_bytes())
        for name in (
            "container",
            "core_image",
            "docker",
            "docker_client",
            "user_namespace_map",
            "packages",
            "package_inputs",
            "git_inputs",
            "git_metadata",
            "wheelhouse",
            "wheelhouse_path",
            "operator_guidance",
            "acquisition_interface",
            "acquisition_run",
        ):
            (self.root / f"tools/{name}.sh").write_bytes(Path(f"tools/{name}.sh").read_bytes())
        (self.root / "requirements").mkdir()
        for name in (
            "inference.in",
            "build.in",
            "unicore-source.json",
            "inference.lock",
            "preparation.lock",
            "provider-core-install.lock",
            "nmr-input-install.lock",
            "nmr-input-assets.in",
            "provider-core-native-install.lock",
            "provider-core-assets.in",
            "wheelhouse-acquirer-assets.in",
            "wheelhouse-tool-assets.in",
        ):
            (self.root / f"requirements/{name}").write_text("fixture")
        (self.root / ".work/wheelhouse").mkdir(parents=True)
        self.package_stage = publish_lock(self.root, "inference", "unix:///var/run/docker.sock", "sha256:" + "a" * 64)

    def commands(self, owner, lane, *arguments):
        # An incorrect ambient marker must not alter the fixed container grant.
        result = subprocess.run(
            ["bash", str(self.root / f"tools/{owner}.sh"), "--print", lane, *arguments],
            env={
                **os.environ,
                "NMRNET_IN_CONTAINER": "0",
                "NMRNET_DOCKER_CONTEXT_INPUT": "test-local",
                "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
                "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
                "NMRNET_WHEELHOUSE_INPUT": str(self.root / ".work/wheelhouse"),
                "NMRNET_WHEELHOUSE_INPUT_ORIGIN": "command line",
                "NMRNET_NETWORK_INTERFACE_INPUT": "lo",
                "NMRNET_SHARED_RUNTIME_IMAGE_INPUT": "sha256:" + "a" * 64,
                "NMRNET_STAGE_INPUT": self.package_stage.parents[1].name,
            },
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(0, result.returncode, msg=result.stderr)
        lines = result.stdout.splitlines()
        if owner == "wheelhouse" and lane == "download":
            prefix = "If missing, acquire: "
            workers = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
            self.assertEqual(1, len(workers), msg=result.stdout)
            return [shlex.split(workers[0])]
        return [shlex.split(line) for line in lines]

    def geometry_output(self, identity):
        run = allocate_run(self.root, "build", {"profile": "geometry", "engine": "unix:///var/run/docker.sock", "dependencies": []}, "images.json")
        receipt = run / "inputs/build/built-image-id"
        receipt.parent.mkdir()
        receipt.write_text(identity + "\n")
        publish_images(self.root, run, receipt, ["nmrnet-repro/geometry:local"])
        return run.with_name(run.name.removesuffix(".in-progress")) / "images.json"

    def test_rdkit_runtime_lane_keeps_native_installation_offline_and_ephemeral(self):
        for directory in ("tests/integration/rdkit_runtime",):
            (self.root / directory).mkdir(parents=True)
        (self.root / "requirements/preparation.lock").write_text("fixture\n")
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))
        (command,) = self.commands("container", "test/integration/rdkit-runtime")
        self.assertEqual("none", command[command.index("--network") + 1])
        self.assertIn("--read-only", command)
        self.assertIn("--init", command)
        self.assertIn("/runtime:rw,nosuid,nodev,exec,size=512m", command)
        self.assertIn("/tmp:rw,nosuid,nodev,noexec,size=64m", command)
        mounts = [command[index + 1] for index, value in enumerate(command) if value == "--mount"]
        self.assertEqual(4, len(mounts))
        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        self.assertIn(f"type=bind,src={self.root}/.work/wheelhouse,dst=/runtime-deps,readonly", mounts)
        self.assertEqual(["python3", "-B", "-m", "tools.rdkit_runtime_tests", "temporary"], command[-5:])
        self.assertEqual(before, sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")))

    def test_rdkit_worker_build_has_only_frozen_inputs_and_no_network(self):
        for directory in ("containers/geometry",):
            (self.root / directory).mkdir(parents=True)
        (self.root / "tools/geometry_image.sh").write_bytes(Path("tools/geometry_image.sh").read_bytes())
        (self.root / "requirements/preparation.lock").write_text("fixture\n")
        commands = self.commands("container", "geometry/image/build")
        command = next(command for command in commands if "build" in command)
        self.assertIn("build", command)
        self.assertIn("--pull=false", command)
        self.assertEqual("none", command[command.index("--network") + 1])
        self.assertEqual("default", command[command.index("--builder") + 1])
        capture = self.root / "tmp/20000101-000000-000000_build.in-progress/inputs/build"
        self.assertEqual("-", command[-1])
        self.assertNotIn("--build-context", command)
        self.assertFalse(capture.exists())

    def test_rdkit_worker_checks_use_recorded_image_without_wheels_or_installation(self):
        for directory in ("tests/integration/rdkit_runtime",):
            (self.root / directory).mkdir(parents=True)
        (self.root / "tools/geometry_image.sh").write_bytes(Path("tools/geometry_image.sh").read_bytes())
        image_id = "sha256:" + "c" * 64
        record = self.geometry_output(image_id)
        (self.root / "requirements/preparation.lock").write_text("fixture\n")
        (command,) = self.commands("container", "test/integration/rdkit-worker")
        self.assertEqual("none", command[command.index("--network") + 1])
        self.assertIn("--read-only", command)
        self.assertIn("--init", command)
        self.assertIn(image_id, command)
        self.assertEqual("runtime", command[-1])
        mounts = [command[index + 1] for index, value in enumerate(command) if value == "--mount"]
        self.assertEqual(3, len(mounts))
        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        self.assertFalse(any("wheelhouse" in mount for mount in mounts))
        self.assertNotIn("/runtime:rw,nosuid,nodev,exec,size=512m", command)
        record.write_bytes((image_id + "\x00\n").encode())
        result = subprocess.run(
            ["bash", str(self.root / "tools/container.sh"), "--print", "test/integration/rdkit-worker"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)

    def test_molecular_readers_add_only_read_only_source_and_fixture_mounts(self):
        for directory in (
            "tests/integration/rdkit_runtime",
            "tests/fixtures/preparation",
            "nmrnet_provider",
            "nmrnet_inference",
        ):
            (self.root / directory).mkdir(parents=True)
        (self.root / "tools/geometry_image.sh").write_bytes(Path("tools/geometry_image.sh").read_bytes())
        self.geometry_output("sha256:" + "c" * 64)
        (self.root / "requirements/preparation.lock").write_text("fixture\n")
        for lane, suite in (
            ("mol-reader", "mol"),
            ("sdf-reader", "sdf"),
            ("native-geometry-worker", "geometry_worker"),
            ("native-smiles-worker", "smiles_worker"),
        ):
            with self.subTest(suite=suite):
                (command,) = self.commands("container", f"test/integration/{lane}")
                self.assertEqual(suite, command[-1])
                self.assertEqual("none", command[command.index("--network") + 1])
                self.assertIn("--read-only", command)
                mounts = [command[index + 1] for index, value in enumerate(command) if value == "--mount"]
                self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
                self.assertFalse(any("docker.sock" in mount for mount in mounts))
                if suite in ("geometry_worker", "smiles_worker"):
                    self.assertEqual(8, len(mounts))
                    self.assertIn(f"type=bind,src={self.root}/requirements/provider-core-release.json,dst=/input/provider-core-release.json,readonly", mounts)
                    self.assertIn(f"type=bind,src={self.root}/.work/wheelhouse,dst=/wheelhouse,readonly", mounts)
                else:
                    self.assertEqual(6, len(mounts))
                    self.assertFalse(any("wheelhouse" in mount for mount in mounts))

    def test_wheelhouse_preparation_tests_read_the_captured_recipe_and_requirements(self):
        (self.root / "host").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "containers/packages").mkdir(parents=True)
        (self.root / "containers/packages/Dockerfile.lock").write_text("FROM scratch\n")
        (command,) = self.commands("container", "test/unit/packages/wheelhouse")
        mounts = [command[index + 1] for index, value in enumerate(command) if value == "--mount"]
        self.assertEqual(6, len(mounts))
        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))
        self.assertIn(f"type=bind,src={self.root}/requirements,dst=/workspace/requirements,readonly", mounts)
        self.assertIn(f"type=bind,src={self.root}/make,dst=/workspace/make,readonly", mounts)
        self.assertIn(
            f"type=bind,src={self.root}/containers/packages/Dockerfile.lock,dst=/workspace/containers/packages/Dockerfile.lock,readonly",
            mounts,
        )
        self.assertEqual("none", command[command.index("--network") + 1])

    def test_ambient_stage_does_not_authorize_apply(self):
        environment = {**os.environ, "STAGE": "lock.TEST"}
        # silent-defaults: allow-pop-default -- Revoke the forwarded stage so ambient STAGE alone cannot authorize apply; proof=tests/test_guarded_tooling.py::ToolingLauncherTests.test_ambient_stage_does_not_authorize_apply
        environment.pop("NMRNET_STAGE_INPUT", None)
        result = subprocess.run(
            ["bash", str(self.root / "tools/packages.sh"), "--print", "apply"],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertIn("make packages/lock/apply", result.stderr)

    def test_invalid_stage_alias_rejects_before_command_or_state_write(self):
        for stage in ("../lock.TEST", "lock.TEST/../", "lock.$(private-input)"):
            with self.subTest(stage=stage):
                result = subprocess.run(
                    ["bash", str(self.root / "tools/packages.sh"), "--print", "apply"],
                    env={**os.environ, "NMRNET_STAGE_INPUT": stage},
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(2, result.returncode)
                self.assertEqual("", result.stdout)
                self.assertNotIn("private-input", result.stderr)
                self.assertEqual([self.package_stage.parents[1]], list((self.root / "tmp").glob("*_lock*")))

    def assert_guarded_module(self, command, module, writable, source_root):
        self.assertIn("NMRNET_IN_CONTAINER=1", command)
        self.assertNotIn("NMRNET_IN_CONTAINER=0", command)
        self.assertEqual("/workspace", command[command.index("--workdir") + 1])
        self.assertEqual(f"tools.{module}", command[command.index("-m") + 1])
        mounts = [command[index + 1] for index, item in enumerate(command) if item == "--mount"]
        self.assertEqual(
            [f"type=bind,src={source_root}/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly"],
            [mount for mount in mounts if "container_guard.py" in mount],
        )
        self.assertIn(f"type=bind,src={source_root}/tools/{module}.py,dst=/workspace/tools/{module}.py,readonly", mounts)
        self.assertEqual(writable, [mount for mount in mounts if not mount.endswith(",readonly")])

    def test_probe_reads_guard_and_source_and_only_writes_ownership_output(self):
        self.assert_guarded_module(
            self.commands("container", "probe")[0],
            "probe",
            [f"type=bind,src={self.root}/tmp/20000101-000000-000000_probe.in-progress/outputs,dst=/output"],
            self.root,
        )

    def test_package_apply_reads_guard_stage_and_only_writes_requirements(self):
        self.assert_guarded_module(
            self.commands("packages", "apply")[0],
            "package_lock",
            [f"type=bind,src={self.root}/requirements,dst=/output"],
            self.root / "tmp/20000101-000000-000000_lock-apply.in-progress/inputs/apply/context",
        )

    def test_package_stage_supplies_fixed_marker_to_image_entrypoint(self):
        commands = self.commands("packages", "stage")
        worker = next(command for command in commands if "sha256:LOCK_IMAGE_ID" in command)
        self.assertIn("NMRNET_IN_CONTAINER=1", worker)
        self.assertNotIn("NMRNET_IN_CONTAINER=0", worker)

    def test_wheelhouse_lanes_read_guard_and_keep_their_write_boundary(self):
        for lane in ("check", "download"):
            with self.subTest(lane=lane):
                module = "wheelhouse_acquire"
                command = next(command for command in self.commands("wheelhouse", lane) if f"tools.{module}" in command)
                # silent-defaults: allow-contract -- Check has no writable mounts; download grants only the wheelhouse output mount in the rendered command; proof=tests/test_guarded_tooling.py::ToolingLauncherTests.test_wheelhouse_lanes_read_guard_and_keep_their_write_boundary
                writable = [] if lane == "check" else [f"type=bind,src={self.root}/.work/wheelhouse,dst=/wheelhouse"]
                self.assert_guarded_module(command, module, writable, self.root)
                self.assertEqual(
                    [command[index + 1] for index, value in enumerate(command) if value == "--lock"],
                    [
                        "/input/inference.lock",
                        "/input/preparation.lock",
                        "/input/provider-core-native-install.lock",
                        "/input/provider-core-install.lock",
                        "/input/nmr-input-install.lock",
                    ],
                )
                self.assertEqual("/input/wheelhouse-tool-assets.in", command[command.index("--stream-assets") + 1])

    def test_preparation_acquisition_grants_only_the_selected_shared_root(self):
        self.assert_wheel_profile("preparation")

    def test_provider_core_acquisition_grants_only_the_selected_shared_root(self):
        self.assert_wheel_profile("provider-core")

    def assert_wheel_profile(self, profile):
        # silent-defaults: allow-contract -- The provider-core profile uses provider-core-install.lock; other tested profiles use their own lock stem.
        name = "provider-core-install" if profile == "provider-core" else profile
        (self.root / f"requirements/{name}.lock").write_text("fixture==1\n")
        if profile == "provider-core":
            (self.root / "requirements/provider-core-assets.in").write_text("fixture origin pin\n")
        for lane, writable in (
            ("download", [f"type=bind,src={self.root}/.work/wheelhouse,dst=/wheelhouse"]),
            ("check", []),
        ):
            module = "wheelhouse_acquire"
            command = next(command for command in self.commands("wheelhouse", lane, profile) if f"tools.{module}" in command)
            self.assert_guarded_module(command, module, writable, self.root)
            self.assertNotIn("/input/unicore-source.json", command)
            self.assertEqual("/wheelhouse", command[command.index("--pool") + 1])
            self.assertEqual("--check" in command, lane == "check")
            self.assertNotIn(f"/wheelhouse/{profile}", command)
            if profile == "provider-core":
                self.assertEqual(
                    [command[index + 1] for index, value in enumerate(command) if value == "--lock"],
                    ["/input/provider-core-install.lock", "/input/nmr-input-install.lock"],
                )
            else:
                self.assertEqual(
                    [command[index + 1] for index, value in enumerate(command) if value == "--lock"],
                    ["/input/preparation.lock", "/input/provider-core-native-install.lock", "/input/nmr-input-install.lock"],
                )


if __name__ == "__main__":
    unittest.main()
