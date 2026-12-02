"""Port reusable-image, offline install and native authority groups from Magnet.

https://github.com/numpde/magnet/blob/81db52dd6d2edc3a7a426cf9d71b505804342ad1/tests/repo_checks/test_dependency_layers.py
https://github.com/numpde/magnet/blob/81db52dd6d2edc3a7a426cf9d71b505804342ad1/tests/repo_checks/test_docker_build_contexts.py
https://github.com/numpde/magnet/blob/81db52dd6d2edc3a7a426cf9d71b505804342ad1/tests/repo_checks/check_rendered_compose.py

Layer PARENTS manifests, delta locks and source-specific Compose projects,
networks, volumes and datasets have no consumer here. Final-stage USER, verified
offline wheelhouse installation, no wheelhouse-triggered lock regeneration,
exact context rules and corresponding native namespace/mount/device/pull/OOM/
shm/restart/build grants retain their original assertion groups.
"""

from tools.container_guard import require_container

require_container()

import shlex
import tempfile
import unittest
from pathlib import Path

from tests.fixtures.package_outputs import publish_lock

from repository_checks.fixtures.containers.fixture import ROOT, LauncherFixture
from repository_checks.test_build_inputs_port import instructions

EXPECTED_RULES = {
    "containers/packages/Dockerfile.lock.dockerignore": """**
!tools/
!tools/container_guard.py
!tools/package_lock.py
!containers/
!containers/packages/
!containers/packages/Dockerfile.lock
!containers/packages/Dockerfile.lock.dockerignore
""",
    "containers/inference/Dockerfile.dockerignore": """**
!containers/
!containers/inference/
!containers/inference/Dockerfile
!containers/inference/Dockerfile.dockerignore
!host/
!make/
!make/bootstrap/
!make/bootstrap/acquisition/
!make/bootstrap/acquisition/acquisition_tool/
!make/bootstrap/acquisition/acquisition_tool/installer/
!make/bootstrap/acquisition/acquisition_tool/installer/requirements/
!make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json
!make/bootstrap/acquisition/acquisition_tool/installer/tools/
!make/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py
!make/bootstrap/acquisition/acquisition_tool/installer/tools/installer.py
!make/bootstrap/acquisition/acquisition_tool/installer/wheels/
!make/bootstrap/acquisition/acquisition_tool/installer/wheels/pip-26.2.2-py3-none-any.whl
!tools/
!tools/container_guard.py
!tools/artifacts.py
!tools/wheelhouse.py
!tools/build_unicore.py
!requirements/
!requirements/provider-core-native-install.lock
!requirements/inference.lock
!requirements/unicore-source.json
!NMRNetplusplus/
!NMRNetplusplus/LICENSE
!NMRNetplusplus/uninmr/
!NMRNetplusplus/uninmr/**/
!NMRNetplusplus/uninmr/**/*.py
!tools/provider_environment.py
!tools/baseline_prepare.py
!tools/container_resources.py
!nmrnet_provider/
!nmrnet_provider/**
!nmrnet_inference/
!nmrnet_inference/**
!wheelhouse/
!wheelhouse/**
""",
}


def final_stage_users(source):
    users = []
    for instruction in instructions(source):
        if instruction.startswith("FROM "):
            users = []
        elif instruction.startswith("USER "):
            users.append(instruction)
    return users


def options(arguments):
    result = {}
    for index, argument in enumerate(arguments):
        if argument.startswith("--"):
            key, separator, value = argument.partition("=")
            if not separator:
                # silent-defaults: allow-contract -- A terminal option records a missing next token as empty; its key remains available to reject forbidden authority; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
                value = arguments[index + 1] if index + 1 < len(arguments) else ""
            # silent-defaults: allow-contract -- Collect every occurrence per option so added grants cannot overwrite the rendered grant being checked; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
            result.setdefault(key, []).append(value)
    return result


def byte_size(value):
    # silent-defaults: allow-contract -- Unsuffixed integers denote bytes; k, m and g denote binary units when checking rendered resource bounds; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_offline_native_runtime_grants_preserve_all_corresponding_compose_groups
    factor = {"k": 1024, "m": 1024**2, "g": 1024**3}.get(value[-1].lower(), 1)
    return int(value[:-1] if factor != 1 else value) * factor


# silent-defaults: allow-contract -- The checker profile admits network none, tmpfs up to 256 MiB and memory up to 2 GiB; reviewed lanes override resource bounds; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
def assert_runtime_grants(
    case, arguments, *, tmpfs_max=256 * 1024**2, memory_max=2 * 1024**3, network="none", runtime_tmpfs=False
):
    values = options(arguments)
    forbidden = {
        "--privileged",
        "--device",
        "--device-cgroup-rule",
        "--gpus",
        "--runtime",
        "--dns",
        "--dns-option",
        "--dns-search",
        "--add-host",
        "--link",
        "--group-add",
        "--oom-kill-disable",
        "--publish",
        "--publish-all",
        "--sysctl",
        "--ulimit",
        "--volumes-from",
        "--cap-add",
        "--cgroup-parent",
        "--volume",
    }
    case.assertFalse(forbidden & values.keys(), msg="Native runtime acquired forbidden authority.")
    for namespace in ("--cgroupns", "--ipc", "--pid", "--uts"):
        # silent-defaults: allow-contract -- Omission requests no explicit namespace override; every supplied override must be private; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
        case.assertTrue(all(value == "private" for value in values.get(namespace, [])))
    # silent-defaults: allow-contract -- An absent user-namespace option requests no override; an explicit host namespace is rejected; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
    case.assertNotIn("host", values.get("--userns", []))
    # Absence leaves image acquisition to the engine's pull policy.
    case.assertIn("--pull", values, msg="Native runtime must explicitly forbid image pulls.")
    case.assertTrue(all(value == "never" for value in values["--pull"]))
    # silent-defaults: allow-contract -- Omission has no explicit restart request to inspect; supplied restart policies must be no; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
    case.assertTrue(all(value == "no" for value in values.get("--restart", [])))
    # silent-defaults: allow-contract -- Omission has no explicit OOM-score adjustment to inspect; supplied adjustments must be nonnegative; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
    case.assertTrue(all(int(value) >= 0 for value in values.get("--oom-score-adj", [])))
    # silent-defaults: allow-contract -- Omission has no explicit shared-memory size to inspect; supplied requests must not exceed 64 MiB; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
    case.assertTrue(all(byte_size(value) <= 64 * 1024**2 for value in values.get("--shm-size", [])))
    case.assertIn("--read-only", values)
    case.assertEqual(["ALL"], values.get("--cap-drop"))
    case.assertEqual(["no-new-privileges:true"], values.get("--security-opt"))
    case.assertTrue(0 < int(values["--pids-limit"][0]) <= 128)
    case.assertTrue(0 < float(values["--cpus"][0]) <= 2)
    case.assertTrue(0 < byte_size(values["--memory"][0]) <= memory_max)
    case.assertEqual(values["--memory-swap"], values["--memory"])
    case.assertEqual([network], values["--network"])
    # silent-defaults: allow-contract -- Omission supplies no explicit bind mounts to inspect; every supplied mount must pass the authority checks below; proof=repository_checks/test_build_magnet_layers_port.py::NativeRenderedAuthorityChecks.test_native_grant_detector_rejects_each_extra_authority_group
    for mount in values.get("--mount", []):
        case.assertTrue(mount.startswith("type=bind,"))
        case.assertNotIn("bind-propagation=", mount)
        case.assertNotIn("bind-recursive=writable", mount)
        case.assertNotIn("selinux=", mount)
        case.assertNotIn("docker.sock", mount)
    # The provider test environment needs an executable, bounded runtime area.
    expected_tmpfs = {"/tmp": (tmpfs_max, False)}
    if runtime_tmpfs:
        expected_tmpfs["/runtime"] = (128 * 1024**2, True)
    # silent-defaults: allow-contract -- Missing tmpfs options produce an empty list so the expected mount count fails.
    mounts = values.get("--tmpfs", [])
    case.assertEqual(len(expected_tmpfs), len(mounts))
    seen = set()
    for tmpfs in mounts:
        target, settings = tmpfs.split(":", 1)
        case.assertIn(target, expected_tmpfs)
        case.assertNotIn(target, seen)
        seen.add(target)
        limit, executable = expected_tmpfs[target]
        flags = set(settings.split(","))
        # silent-defaults: allow-contract -- The expected tmpfs profile selects whether execution must be enabled.
        case.assertTrue({"rw", "nosuid", "nodev", "exec" if executable else "noexec"} <= flags)
        # silent-defaults: allow-contract -- The opposite execution flag is forbidden for the selected tmpfs profile.
        case.assertFalse({"suid", "dev", "noexec" if executable else "exec"} & flags)
        sizes = [setting.split("=", 1)[1] for setting in flags if setting.startswith("size=")]
        case.assertEqual(1, len(sizes), msg="Writable tmpfs has no single finite owned size.")
        case.assertTrue(0 < byte_size(sizes[0]) <= limit)


class DependencyLayerChecks(unittest.TestCase):
    def test_reusable_images_default_to_nonroot_in_the_final_stage(self):
        for relative in ("containers/inference/Dockerfile", "containers/packages/Dockerfile.lock"):
            with self.subTest(relative=relative):
                users = final_stage_users((ROOT / relative).read_text())
                self.assertTrue(users, msg="Final image stage has no owned USER instruction.")
                self.assertEqual("USER 65532:65532", users[-1])

    def test_final_stage_identity_does_not_inherit_an_earlier_stage_user(self):
        self.assertEqual([], final_stage_users("FROM python AS earlier\nUSER 65532:65532\nFROM python\n"))
        self.assertEqual(
            ["USER 65532:65532"], final_stage_users("FROM python AS earlier\nUSER root\nFROM python\nUSER 65532:65532\n")
        )

    def test_image_installs_science_dependencies_offline_with_hashes(self):
        source = (ROOT / "containers/inference/Dockerfile").read_text()
        install = next(line for line in instructions(source) if "pip install" in line)
        for flag in ("--no-index", "--require-hashes", "--only-binary=:all:", "--find-links /wheelhouse"):
            self.assertIn(flag, install)
        self.assertNotIn("pip sync", install)
        self.assertIn("python3 -m pip check", install)

    def test_wheelhouse_target_does_not_depend_on_lock_generation(self):
        source = (ROOT / "Makefile").read_text()
        target = source.split("\npackages/wheelhouse:\n", 1)[1].split("\n\n", 1)[0]
        self.assertNotIn("packages/lock/", target)
        self.assertIn("tools/wheelhouse.sh download", target)
        launcher = (ROOT / "tools/wheelhouse.sh").read_text()
        for forbidden in ("packages.sh", "package_lock", "uv pip compile"):
            self.assertNotIn(forbidden, launcher)


class DockerBuildContextChecks(unittest.TestCase):
    def test_build_contexts_expose_only_reviewed_inputs(self):
        for relative, expected in EXPECTED_RULES.items():
            with self.subTest(relative=relative):
                self.assertEqual(tuple(expected.splitlines()), tuple((ROOT / relative).read_text().splitlines()))

    def test_added_non_tool_secret_leaf_breaks_the_reviewed_context_tuple(self):
        for expected in EXPECTED_RULES.values():
            self.assertNotEqual(tuple(expected.splitlines()), tuple((expected + "!requirements/private.json\n").splitlines()))


class NativeRenderedAuthorityChecks(unittest.TestCase):
    def test_offline_native_runtime_grants_preserve_all_corresponding_compose_groups(self):
        # Numeric profiles follow each reviewed target's actual workload;
        # the original resource and swap bounds remain assertions, while
        # a scientific run is not assigned a different lane's 2-GiB budget.
        lanes = (
            ("container.sh", "test", {}, 64 * 1024**2, 512 * 1024**2),
            ("container.sh", "test/repository", {}, 64 * 1024**2, 512 * 1024**2),
            ("inference_image.sh", "import", {}, 256 * 1024**2, 2 * 1024**3),
            ("packages.sh", "apply", {}, 1024**3, 2 * 1024**3),
            ("wheelhouse.sh", "check", {}, 64 * 1024**2, 512 * 1024**2),
            ("baseline.sh", "prepare", {}, 256 * 1024**2, 2 * 1024**3),
            ("baseline.sh", "run", {}, 256 * 1024**2, 4 * 1024**3),
        )
        for launcher, action, lane_additions, tmpfs_max, memory_max in lanes:
            with self.subTest(launcher=launcher, action=action), tempfile.TemporaryDirectory() as directory:
                fixture = LauncherFixture(Path(directory))
                baseline = fixture.baseline_inputs()
                stage = publish_lock(fixture.root, "inference", "unix:///var/run/docker.sock", "sha256:" + "b" * 64)
                additions = baseline if launcher == "baseline.sh" and action == "run" else lane_additions
                if launcher == "packages.sh":
                    additions = additions | {"NMRNET_STAGE_INPUT": stage.parents[1].name}
                before = len(fixture.calls())
                printed = launcher == "container.sh" and action == "test/repository"
                prepared = fixture.root / ".work/baseline/prepared"
                saved = fixture.root / ".work/baseline/prepared.prerequisite"
                if launcher == "baseline.sh" and action == "prepare":
                    # This target creates prepared output; the later run
                    # needs the separately seeded prepared prerequisite.
                    prepared.rename(saved)
                try:
                    # silent-defaults: allow-contract -- Only the repository-test launcher prints its command; other lanes execute their action.
                    result = fixture.run(launcher, *(("--print", action) if printed else (action,)), additions=additions)
                finally:
                    if saved.exists():
                        saved.rename(prepared)
                self.assertEqual(0, result.returncode, msg=result.stderr)
                if printed:
                    arguments = shlex.split(result.stdout)
                    runs = [arguments[arguments.index("run") :]]
                else:
                    calls = fixture.calls()[before:]
                    runs = [call["arguments"] for call in calls if call["arguments"][:1] == ["run"]]
                self.assertEqual(1, len(runs))
                assert_runtime_grants(
                    self,
                    runs[0],
                    tmpfs_max=tmpfs_max,
                    memory_max=memory_max,
                    runtime_tmpfs=launcher == "container.sh" and action == "test",
                )

    def test_native_grant_detector_rejects_each_extra_authority_group(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = LauncherFixture(Path(directory))
            result = fixture.run("inference_image.sh", "import")
            self.assertEqual(0, result.returncode, msg=result.stderr)
            arguments = next(call["arguments"] for call in fixture.calls() if call["arguments"][:1] == ["run"])
            assert_runtime_grants(self, arguments)
            pull_index = arguments.index("--pull")
            self.assertEqual("never", arguments[pull_index + 1])
            with self.subTest(authority="implicit image pull"), self.assertRaises(AssertionError):
                assert_runtime_grants(self, [*arguments[:pull_index], *arguments[pull_index + 2 :]])
            for additions in (
                ["--pid=host"],
                ["--ipc=host"],
                ["--cgroupns=host"],
                ["--userns=host"],
                ["--device=/dev/null"],
                ["--gpus=all"],
                ["--sysctl=kernel.foo=1"],
                ["--oom-kill-disable"],
                ["--oom-score-adj=-1"],
                ["--shm-size=65m"],
                ["--restart=always"],
                ["--pull=always"],
                ["--mount=type=bind,src=/input,dst=/input,bind-propagation=shared"],
                ["--cap-add=SYS_ADMIN"],
            ):
                with self.subTest(additions=additions), self.assertRaises(AssertionError):
                    assert_runtime_grants(self, arguments + additions)

    def test_missing_oversized_or_extra_writable_tmpfs_breaks_owned_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = LauncherFixture(Path(directory))
            result = fixture.run("inference_image.sh", "import")
            self.assertEqual(0, result.returncode, msg=result.stderr)
            arguments = next(call["arguments"] for call in fixture.calls() if call["arguments"][:1] == ["run"])
            index = arguments.index("--tmpfs") + 1
            with self.subTest(authority="missing writable tmpfs"), self.assertRaises(AssertionError):
                assert_runtime_grants(self, [*arguments[: index - 1], *arguments[index + 1 :]])
            for value in ("/tmp:rw,nosuid,nodev,noexec", "/tmp:rw,nosuid,nodev,noexec,size=257m"):
                with self.subTest(value=value), self.assertRaises(AssertionError):
                    assert_runtime_grants(self, [*arguments[:index], value, *arguments[index + 1 :]])
            with self.assertRaises(AssertionError):
                assert_runtime_grants(self, [*arguments, "--tmpfs", "/extra:rw,nosuid,nodev,noexec,size=1m"])

    def test_native_build_has_no_extra_grants_and_uses_streamed_context(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = LauncherFixture(Path(directory))
            result = fixture.run("inference_image.sh", "--print", "build")
            self.assertEqual(0, result.returncode, msg=result.stderr)
            rendered = shlex.split(result.stdout)
            arguments = rendered[rendered.index("build") :]
            values = options(arguments)
            self.assertEqual(["none"], values["--network"])
            self.assertEqual(["false"], values["--pull"])
            forbidden = {
                "--cache-from",
                "--cache-to",
                "--allow",
                "--add-host",
                "--privileged",
                "--output",
                "--secret",
                "--shm-size",
                "--ssh",
                "--ulimit",
            }
            self.assertFalse(forbidden & values.keys())
            self.assertEqual(["nmrnet-repro/inference:local"], values["--tag"])
            self.assertEqual(["containers/inference/Dockerfile"], values["--file"])
            self.assertEqual("-", arguments[-1], msg="Inference build must consume its streamed context.")
            self.assertNotIn("--build-context", values)


if __name__ == "__main__":
    unittest.main()
