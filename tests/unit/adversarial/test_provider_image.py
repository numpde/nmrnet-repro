"""Unverified dependency bytes never reach the controller image installer."""

from tools.container_guard import require_container

require_container()

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.unit.provider_image_ports import ImageSource
from tests.unit.wheel_pool_fixtures import locked, wheel
from make.bootstrap.acquisition.tools.work import require_settled_engine_runs

from tools.provider_environment import install_provider_into


class ProviderDependencyAdmissionTests(unittest.TestCase):
    def test_failed_host_capture_releases_cleanup_only_after_owner_retirement(self):
        for capture_case in ("capture-retired", "capture-unconfirmed"):
            with self.subTest(capture=capture_case), ImageSource() as fixture:
                (fixture.repository / ".work/provider").mkdir()
                (fixture.repository / "nmrnet_provider/process.py").write_text("uncommitted source\n")
                capture = subprocess.run(
                    ["bash", "tests/fixtures/provider_image_build.sh", str(fixture.repository), capture_case],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(2, capture.returncode, msg=capture.stderr)
                self.assertEqual(
                    ["controller image input capture"],
                    (fixture.repository / ".work/provider/native-calls").read_text().splitlines(),
                )
                (retained_run,) = fixture.repository.glob("tmp/*_build*")
                self.assertTrue((retained_run / "inputs/build").is_dir())
                if capture_case == "capture-retired":
                    self.assertTrue(retained_run.name.endswith(".failed"))
                    self.assertEqual(2, json.loads((retained_run / "images.json").read_text())["exit_status"])
                    require_settled_engine_runs(fixture.repository, "unix:///fixture.sock")
                else:
                    self.assertTrue(retained_run.name.endswith(".in-progress"))
                    with self.assertRaisesRegex(RuntimeError, "unfinished"):
                        require_settled_engine_runs(fixture.repository, "unix:///fixture.sock")

    def test_existing_scientific_dependency_conflict_is_refused_before_any_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"

            (source / "requirements").mkdir(parents=True)
            environment = Path(directory) / "environment"

            subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(environment)], check=True)
            python = environment / "bin/python"

            site = Path(
                subprocess
                .check_output(
                    [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                    text=True,
                )
                .strip()
            )

            metadata = site / "example-1.dist-info"

            metadata.mkdir()

            original = (
                b"Metadata-Version: 2.1\n"
                b"Name: example\n"
                b"Version: 1\n"
            )

            (metadata / "METADATA").write_bytes(original)
            wheels = Path(directory) / "wheels"

            wheels.mkdir()
            candidate = wheel(wheels, "example", "2")

            locked(source / "requirements/provider-core-install.lock", [("example", "2", [candidate])])

            with (
                patch("tools.provider_environment.subprocess.run", wraps=subprocess.run) as effects,
                self.assertRaisesRegex(
                    ValueError,
                    "installed example==1 differs from provider-core-install.lock version 2"
                ),
            ):
                install_provider_into(
                    python,
                    source,
                    source / "requirements/provider-core-install.lock",
                    wheels,
                    environment
                )

            # check_output delegates the read-only metadata probe to run. No
            # pip/build process or target mutation may follow that observation.
            effects.assert_called_once()

            self.assertEqual(effects.call_args.args[0][:4], [str(python), "-I", "-B", "-c"])
            self.assertEqual((metadata / "METADATA").read_bytes(), original)
            self.assertFalse((environment / "dependency-inputs.json").exists())

    def test_missing_or_invalid_build_identity_failed_build_and_mismatches_preserve_prior_record(self):
        for form in (
            "missing",
            "link",
            "fifo",
            "nul",
            "trailing",
            "oversized",
            "malformed",
            "failed",
            "unconfirmed",
            "inspect",
            "label",
            "wheel-label",
            "missing-tool",
            "corrupt-tool",
        ):
            with self.subTest(form=form), ImageSource() as fixture:
                directory = fixture.repository / ".work/provider"

                directory.mkdir()
                record = directory / "image-id"
                previous = b"previous image evidence\n"

                record.write_bytes(previous)
                tool = fixture.wheelhouse / "wheelhouse-tool-1.0.0.pyz"

                if form == "missing-tool":
                    tool.unlink()
                elif form == "corrupt-tool":
                    tool.write_bytes(b"damaged tool")

                result = subprocess.run(
                    ["bash", "tests/fixtures/provider_image_build.sh", str(fixture.repository), form],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(record.read_bytes(), previous)
                self.assertEqual([], list(fixture.repository.glob("tmp/*_build/images.json")))
                calls = (directory / "native-calls").read_text().splitlines()

                if form not in ("inspect", "label", "wheel-label"):
                    self.assertNotIn("controller built-image admission", calls)
                    self.assertNotIn("controller image-input admission", calls)

                if form == "failed":
                    self.assertEqual(7, result.returncode)

    def test_missing_local_base_or_changed_label_never_replaces_image_record(self):
        for failure in ("base", "label"):
            with self.subTest(failure=failure), ImageSource() as fixture:
                directory = fixture.repository / ".work/provider"

                directory.mkdir()
                record = directory / "image-id"
                previous = b"prior immutable image evidence\n"

                record.write_bytes(previous)
                stub = 'container_native() { inference_result="sha256:wrong-label"; return 0; }; require_core_inputs provider controller "sha256:example" "sha256:expected"'

                if failure == "base":
                    stub = 'container_native() { if [[ $1 == "controller image input capture" ]]; then shift 3; "$@"; else printf "local-base-inspection-only\\n"; return 42; fi; }; build_provider_image'

                result = subprocess.run(
                    [
                        "bash",
                        "-eu",
                        "-c",
                        'repository_root=$1; wheelhouse_directory=$repository_root/.work/wheelhouse; image_input_directory=; image=PINNED_BASE; engine=(fixture); print_command=false; pending_diagnostic=; inference_diagnostic=; NMRNET_DOCKER_ENDPOINT_INPUT=unix:///fixture.sock; source "$repository_root/tools/provider_image.sh"; '
                        + stub,
                        "image-admission",
                        str(fixture.repository),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(record.read_bytes(), previous)
                self.assertEqual(["image-id"], sorted(path.name for path in directory.iterdir()))

                if failure == "base":
                    self.assertEqual(42, result.returncode, msg=result.stderr)
                    self.assertEqual("local-base-inspection-only\n", result.stdout)

    def test_changed_missing_linked_mode_or_untracked_module_refuses_committed_capture(self):
        for change in ("bytes", "missing", "linked", "mode", "untracked", "ignored"):
            with self.subTest(change=change), ImageSource() as fixture:
                target = fixture.repository / "nmrnet_provider/process.py"

                if change == "bytes":
                    target.write_text("PRIVATE changed code")
                elif change == "missing":
                    target.unlink()
                elif change == "linked":
                    target.unlink()
                    target.symlink_to("../PRIVATE_CANARY")
                elif change == "mode":
                    target.chmod(0o755)
                else:
                    (fixture.repository / "nmrnet_provider/extra.py").write_text("PRIVATE extra code")

                    if change == "ignored":
                        (fixture.repository / ".gitignore").write_text("nmrnet_provider/extra.py\n")

                (result, _) = fixture.capture()

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Cannot capture controller image inputs", result.stderr)

    def test_changed_provider_entrypoint_refuses_committed_capture(self):
        """Provider runtime code must enter the image from committed source."""

        with ImageSource() as fixture:
            (fixture.repository / "nmrnet_provider/process.py").write_text("changed provider runtime code\n")
            (result, _) = fixture.capture()

            self.assertNotEqual(0, result.returncode)
            self.assertIn("Cannot capture controller image inputs", result.stderr)

    def test_pip_refuses_missing_or_changed_locked_wheels_before_installing_bindings(self):
        for mutation in ("missing", "changed"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source"

                (source / "requirements").mkdir(parents=True)
                wheels = Path(directory) / "wheels"

                wheels.mkdir()
                candidate = wheel(wheels, "example", "1")
                lock = source / "requirements/provider-core-install.lock"

                locked(lock, [("example", "1", [candidate])])

                if mutation == "missing":
                    candidate.unlink()
                else:
                    candidate.write_bytes(b"PRIVATE changed wheel")

                destination = Path(directory) / "installed"

                subprocess.run(
                    [
                        "/usr/local/bin/python3",
                        "-I",
                        "-B",
                        "-c",
                        "from pathlib import Path; from acquisition_tool.installer.tools.installer import create_environment; "
                        "import sys; create_environment(Path(sys.argv[1]))",
                        str(destination),
                    ],
                    check=True,
                )

                with (
                    patch("tools.provider_environment.subprocess.run", wraps=subprocess.run) as calls,
                    self.assertRaises(subprocess.CalledProcessError),
                ):
                    install_provider_into(destination / "bin/python", source, lock, wheels, destination)

                self.assertFalse(any(("wheel" in call.args[0]) for call in calls.call_args_list))
                self.assertFalse((destination / "dependency-inputs.json").exists())
