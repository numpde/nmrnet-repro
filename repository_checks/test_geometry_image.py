"""Exercise committed geometry-image capture and stale-image rejection offline."""

from tools.container_guard import require_container

require_container()

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.unit.wheel_pool_fixtures import locked, wheel
from tests.fixtures.image_outputs import image_output, publish_image
from make.bootstrap.acquisition.tools.work import NoRetainedOutput

from repository_checks.fixtures.containers.fixture import LauncherFixture
from repository_checks.quality.sources import ROOT


class GeometryImageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = LauncherFixture(self.root)
        self.addCleanup(self.fixture.dispose)
        # Use real Git to prove captured blobs, rather than a second model of Git.
        (self.root / "bin/git").unlink()
        (self.root / "bin/git").symlink_to(shutil.which("git"))
        shutil.rmtree(self.root / ".git")
        self.git("init", "-q", "--initial-branch=main")
        self.inputs = tuple(
            subprocess.check_output(
                [
                    "bash",
                    "-eu",
                    "-c",
                    'repository_root=$1; source "$1/tools/geometry_image.sh"; printf "%s\\n" "${geometry_image_inputs[@]}"',
                    "bash",
                    str(ROOT),
                ],
                text=True,
            ).splitlines()
        )
        for name in (*self.inputs, "tools/geometry_image.sh"):
            destination = self.root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if (ROOT / name).is_dir():
                shutil.copytree(ROOT / name, destination, dirs_exist_ok=True)
            else:
                shutil.copyfile(ROOT / name, destination)
        shutil.copyfile(ROOT / "tools/worker_retirement.sh", self.root / "tools/worker_retirement.sh")
        self.wheelhouse = self.root / ".work/wheelhouse"
        self.fixture.environment["NMRNET_WHEELHOUSE_INPUT"] = str(self.wheelhouse)
        shutil.rmtree(self.wheelhouse)
        self.wheelhouse.mkdir()
        pin = (self.root / "requirements/wheelhouse-tool-assets.in").read_text().splitlines()[-1]
        tool_name = pin.split("#", 1)[0].rsplit("/", 1)[-1]
        shutil.copyfile(Path("/opt/checker-tools") / tool_name, self.wheelhouse / tool_name)
        self.selected = wheel(self.wheelhouse, "geometryfixture", "1.0")
        wheel(self.wheelhouse, "unrelated-project", "9.0")
        lock = self.root / "requirements/preparation.lock"
        locked(lock, [("geometryfixture", "1.0", [self.selected])])
        for name in ("provider-core-native-install.lock",):
            locked(self.root / "requirements" / name, [("geometryfixture", "1.0", [self.selected])])
        self.input_wheel = wheel(self.wheelhouse, "nmr-input", "0.2.5")
        locked(self.root / "requirements/nmr-input-install.lock", [("nmr-input", "0.2.5", [self.input_wheel])])
        self.fixture.environment["NMRNET_FAKE_VERIFY_WHEELHOUSE"] = "1"
        (self.root / "tests/integration/rdkit_runtime").mkdir(parents=True)
        self.git("add", "--", *self.inputs)
        self.commit()

    def git(self, *arguments):
        return subprocess.run(
            ["git", "-C", str(self.root), *arguments],
            capture_output=True,
            check=True,
            env=self.fixture.environment,
        ).stdout

    def commit(self):
        self.git(
            "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture", "--", *self.inputs
        )

    def test_build_captures_committed_bytes_and_publishes_only_admitted_image(self):
        self.assertFalse((self.root / ".work/preparation").exists())
        result = self.fixture.run("container.sh", "geometry/image/build")
        self.assertEqual(0, result.returncode, msg=result.stderr)
        run = image_output(self.root, "geometry", self.fixture.environment["NMRNET_DOCKER_ENDPOINT_INPUT"]).parent
        self.assertEqual(
            [{"id": "sha256:" + "b" * 64, "tag": "nmrnet-repro/geometry:local"}],
            json.loads((run / "images.json").read_text())["images"],
        )
        self.assertFalse((self.root / ".work/preparation").exists())
        evidence = self.fixture.build_evidence()
        for name in ("preparation.lock", "nmr-input-install.lock"):
            self.assertEqual(
                hashlib.sha256((self.root / "requirements" / name).read_bytes()).hexdigest(),
                evidence["manifest"]["requirements/" + name]["sha256"],
            )
        self.assertEqual({self.selected.name, self.input_wheel.name}, set(evidence["wheelhouse_manifest"]))
        self.assertEqual(
            hashlib.sha256(self.selected.read_bytes()).hexdigest(),
            evidence["wheelhouse_manifest"][self.selected.name]["sha256"],
        )
        self.assertTrue((run / "inputs/build/context").is_dir())
        for call in self.fixture.calls():
            self.assertEqual([], call["client_config"]["entries"])
            self.assertFalse(Path(call["client_config"]["path"]).parent.exists())

    def test_dirty_build_input_stops_before_engine_dispatch(self):
        with (self.root / "requirements/preparation.lock").open("ab") as stream:
            stream.write(b"# uncommitted change\n")
        result = self.fixture.run("container.sh", "geometry/image/build")
        self.assertEqual(2, result.returncode)
        self.assertEqual([], self.fixture.calls())
        self.assertFalse((self.root / ".work/preparation/image-id").exists())
        with self.assertRaises(NoRetainedOutput):
            image_output(self.root, "geometry", self.fixture.environment["NMRNET_DOCKER_ENDPOINT_INPUT"])

    def test_build_failure_preserves_previous_record_and_failure_evidence(self):
        record = publish_image(self.root, "geometry", "sha256:" + "c" * 64, self.fixture.environment["NMRNET_DOCKER_ENDPOINT_INPUT"])
        previous = record.read_bytes()
        result = self.fixture.run("container.sh", "geometry/image/build", additions={"NMRNET_FAKE_BUILD_STATUS": "37"})
        self.assertEqual(37, result.returncode)
        self.assertEqual(previous, record.read_bytes())
        self.assertEqual(record, image_output(self.root, "geometry", self.fixture.environment["NMRNET_DOCKER_ENDPOINT_INPUT"]))
        self.assertIn("RDKit image build", result.stderr)

    def test_changed_committed_inputs_reject_previous_image_before_worker_launch(self):
        self.assertEqual(0, self.fixture.run("container.sh", "geometry/image/build").returncode)
        build = next(call["arguments"] for call in self.fixture.calls() if call["arguments"][:1] == ["build"])
        self.assertEqual("-", build[-1])
        old_identity = next(value.removeprefix("GEOMETRY_INPUTS=") for value in build if value.startswith("GEOMETRY_INPUTS="))
        previous_calls = len(self.fixture.calls())
        with (self.root / "requirements/preparation.lock").open("ab") as stream:
            stream.write(b"# changed provenance with the same package versions\n")
        self.commit()
        result = self.fixture.run(
            "container.sh", "test/integration/rdkit-worker", additions={"NMRNET_FAKE_GEOMETRY_INPUTS": old_identity}
        )
        self.assertEqual(2, result.returncode, msg=result.stderr)
        self.assertIn("build-input label", result.stderr)
        self.assertFalse(any(call["arguments"][:1] == ["run"] for call in self.fixture.calls()[previous_calls:]))

    def test_wrong_built_image_label_does_not_publish_a_record(self):
        result = self.fixture.run(
            "container.sh", "geometry/image/build", additions={"NMRNET_FAKE_GEOMETRY_INPUTS": "sha256:" + "d" * 64}
        )
        self.assertEqual(2, result.returncode)
        self.assertIn("build-input label", result.stderr)
        self.assertFalse((self.root / ".work/preparation/image-id").exists())
