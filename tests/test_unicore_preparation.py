"""Check source capture, wheel identity and the preparation owner's grants."""

import hashlib
import io
import json
import os
import signal
from types import SimpleNamespace
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from host import prepare_unicore as preparation_owner
from tools import build_unicore, prepare_unicore


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()

        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.commit = "a" * 40
        self.archive = self.root / ("Uni-Core-" + self.commit + ".tar.gz")

        with tarfile.open(self.archive, "w:gz") as archive:
            member = tarfile.TarInfo("Uni-Core-" + self.commit + "/setup.py")
            member.size = 5

            archive.addfile(member, io.BytesIO(b"setup"))

        self.declaration = self.root / "source.json"

        self.declaration.write_text(
            json.dumps(
                {
                    "name": "unicore",
                    "version": "0.0.1",
                    "commit": self.commit,
                    "url": "https://codeload.github.com/dptech-corp/Uni-Core/tar.gz/" + self.commit,
                    "size": self.archive.stat().st_size,
                    "sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(),
                }
            )
        )

    def test_source_mutation_after_capture_cannot_change_extracted_bytes(self):
        original = build_unicore.gzip.GzipFile

        def mutate(*args, **kwargs):
            self.archive.write_bytes(b"changed after verified capture")

            return original(*args, **kwargs)

        with patch.object(build_unicore.gzip, "GzipFile", side_effect=mutate):
            with build_unicore.source_tree(self.root, self.declaration) as source:
                self.assertEqual(b"setup", (source / "setup.py").read_bytes())

    def test_changed_source_is_rejected_before_it_can_be_executed(self):
        destination = self.root / "retained"

        destination.mkdir()
        self.archive.write_bytes(b"changed")

        with self.assertRaisesRegex(ValueError, "differ"):
            prepare_unicore.capture_source(self.root, self.declaration, destination)

        self.assertFalse((destination / "receipt.json").exists())

    def test_wheel_filename_and_embedded_identity_must_match_declared_source(self):
        for filename, name, version in [
            ("other-0.0.1-py3-none-any.whl", "unicore", "0.0.1"),
            ("unicore-0.0.1-py3-none-any.whl", "other", "0.0.1"),
            ("unicore-0.0.1-py3-none-any.whl", "unicore", "0.0.2"),
        ]:
            with self.subTest(filename=filename, name=name, version=version):
                wheel = self.root / filename

                with zipfile.ZipFile(wheel, "w") as archive:
                    archive.writestr(
                        "unicore-0.0.1.dist-info/METADATA",
                        f"Name: {name}\nVersion: {version}\n",  # machine-string: wheel METADATA requires field values without Python expression labels.
                    )

                with self.assertRaises(ValueError):
                    prepare_unicore.validate_wheel(wheel, "0.0.1")

    def test_offline_worker_has_no_network_and_read_only_pool_and_acquired_state(self):
        argv = preparation_owner.worker(
            ["docker"],
            "sha256:" + "a" * 64,
            Path("/inputs"),
            Path("/state"),
            Path("/result"),
            Path("/pool"),
            "0:0",
            "build",
            True,
        )

        self.assertEqual("none", argv[argv.index("--network") + 1])
        self.assertIn("type=bind,src=/pool,dst=/pool,readonly", argv)
        self.assertIn("type=bind,src=/state,dst=/state,readonly", argv)
        self.assertIn("type=bind,src=/inputs,dst=/inputs,readonly", argv)
        self.assertIn("/tmp:rw,exec,nosuid,nodev,size=2g", argv)
        self.assertIn("--offline", argv)

    def test_acquisition_cannot_write_preparation_results(self):
        argv = preparation_owner.worker(
            ["docker"],
            "sha256:" + "a" * 64,
            Path("/inputs"),
            Path("/state"),
            Path("/result"),
            Path("/pool"),
            "0:0",
            "acquire",
            False,
        )

        self.assertIn("type=bind,src=/pool,dst=/pool", argv)
        self.assertFalse(any("dst=/result" in arg for arg in argv))

    def test_local_tool_must_match_its_pin_before_execution(self):
        tool = self.root / "tool.pyz"

        tool.write_bytes(b"changed tool")

        with self.assertRaisesRegex(ValueError, "pinned SHA-256"):
            preparation_owner.capture(tool, self.root / "captured.pyz", "a" * 64)

    def test_acquisition_prepares_exact_torch_then_locks_and_acquires_the_closure(self):
        actions = []

        with (
            patch.object(prepare_unicore, "prepare_source", side_effect=lambda *args: actions.append("source")),
            patch.object(prepare_unicore, "command", side_effect=lambda *args: actions.append(args)),
        ):
            prepare_unicore.acquire(Path("/pool"), Path("/state"))

        self.assertEqual("source", actions[0])

        self.assertEqual(
            ("acquire", "--project", "/inputs/unicore-build.toml", "--package", "torch", "--pool", Path("/pool")),
            actions[1],
        )

        self.assertEqual("lock", actions[2][0])
        self.assertEqual(("acquire", "--lock", Path("/state/build.lock.json"), "--pool", Path("/pool")), actions[3])

    def test_invalid_backend_output_or_mutated_input_cannot_publish_a_receipt(self):
        inputs = self.root / "inputs"

        inputs.mkdir()
        (inputs / "unicore-source.json").write_bytes(self.declaration.read_bytes())
        (inputs / "unicore-build.toml").write_text("original build intent")
        state = self.root / "state"

        state.mkdir()
        (state / "build.lock.json").write_text("locked inputs")

        for mutation in ("wrong-wheel", "changed-input"):
            with self.subTest(mutation=mutation):
                output = self.root / mutation

                def check(*args):
                    Path(args[-1]).write_text("verified requirements")

                def backend(argv, **kwargs):
                    if "--wheel-dir" in argv:
                        name = "other" if mutation == "wrong-wheel" else "unicore"
                        wheel = output / (name + "-0.0.1-py3-none-any.whl")

                        with zipfile.ZipFile(wheel, "w") as archive:
                            archive.writestr(name + "-0.0.1.dist-info/METADATA", "Name: " + name + "\nVersion: 0.0.1\n")

                        if mutation == "changed-input":
                            (output / "inputs/unicore-build.toml").write_text("mutated intent")

                with (
                    patch.object(prepare_unicore, "command", side_effect=check),
                    patch.object(prepare_unicore.subprocess, "run", side_effect=backend),
                    self.assertRaises(ValueError),
                ):
                    prepare_unicore.build(self.root, state, output, "sha256:" + "a" * 64, False, inputs)

                self.assertFalse((output / "receipt.pending.json").exists())
                self.assertFalse((output / "receipt.json").exists())


class PreparationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()

        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.container = "a" * 64

    def execute(self, cid_file, failure=None, retirement_failure=None, terminate=False):
        calls = []

        def invoke(argv):
            calls.append(argv)

            if "create" in argv:
                cid_file.write_text(self.container)
            elif "start" in argv:
                if terminate:
                    os.kill(os.getpid(), signal.SIGTERM)

                if failure is not None:
                    raise failure
            elif "rm" in argv and retirement_failure is not None:
                raise retirement_failure

        return invoke, calls

    def test_backend_failure_cleans_confirmed_retired_operation_scratch(self):
        failure = RuntimeError("backend failed")

        with self.assertRaisesRegex(RuntimeError, "backend failed"):
            with preparation_owner.preparation_stage(self.root) as stage:
                cid_file = stage / "build.cid"
                invoke, calls = self.execute(cid_file, failure=failure)

                preparation_owner.execute_worker(invoke, ["docker"], ["docker", "create"], cid_file, stage.name)

        self.assertEqual([], list(self.root.iterdir()))
        self.assertEqual(["docker", "rm", "--force", self.container], calls[-1])

    def test_uncertain_retirement_retains_recovery_inputs_and_both_causes(self):
        failure = RuntimeError("backend failed")
        cleanup_failure = OSError("retirement failed")

        with self.assertRaises(preparation_owner.WorkerRetirementError) as raised:
            with preparation_owner.preparation_stage(self.root) as stage:
                (stage / "inputs").mkdir()
                cid_file = stage / "build.cid"
                invoke, _ = self.execute(cid_file, failure=failure, retirement_failure=cleanup_failure)

                preparation_owner.execute_worker(invoke, ["docker"], ["docker", "create"], cid_file, stage.name)

        self.assertEqual((failure, cleanup_failure), raised.exception.exceptions)
        self.assertTrue((stage / "inputs").is_dir())
        self.assertEqual(self.container, cid_file.read_text())
        self.assertIn(str(stage), " ".join(raised.exception.__notes__))

    def test_sigterm_uses_the_same_exact_worker_retirement_and_stage_cleanup(self):
        previous = signal.getsignal(signal.SIGTERM)

        with self.assertRaises(SystemExit) as raised:
            with preparation_owner.handle_termination():
                with preparation_owner.preparation_stage(self.root) as stage:
                    cid_file = stage / "build.cid"
                    invoke, calls = self.execute(cid_file, terminate=True)

                    preparation_owner.execute_worker(invoke, ["docker"], ["docker", "create"], cid_file, stage.name)

        self.assertEqual(143, raised.exception.code)
        self.assertEqual(previous, signal.getsignal(signal.SIGTERM))
        self.assertEqual(["docker", "rm", "--force", self.container], calls[-1])
        self.assertEqual([], list(self.root.iterdir()))

    def test_creation_without_an_identity_preserves_uncertain_operation_inputs(self):
        def invoke(_argv):
            raise OSError("create reply lost")

        with self.assertRaises(preparation_owner.WorkerRetirementError) as raised:
            with preparation_owner.preparation_stage(self.root) as stage:
                preparation_owner.execute_worker(invoke, ["docker"], ["docker", "create"], stage / "build.cid", stage.name)

        self.assertEqual(2, len(raised.exception.exceptions))
        self.assertIn("create reply lost", str(raised.exception.exceptions[0]))
        self.assertTrue(stage.is_dir())

    def test_publication_keeps_one_input_set_and_refuses_repeat_replacement(self):
        output = self.root / "prepared"

        with preparation_owner.preparation_stage(self.root) as stage:
            artifact = stage / "artifact"

            (artifact / "inputs").mkdir(parents=True)
            (artifact / "inputs/pin.json").write_text("verified input")
            (artifact / "wheel.whl").write_text("verified wheel")
            preparation_owner.publish(artifact, output)

        self.assertEqual(["inputs", "wheel.whl"], sorted(path.name for path in output.iterdir()))
        self.assertEqual([output], list(self.root.iterdir()))

        with preparation_owner.preparation_stage(self.root) as stage:
            artifact = stage / "artifact"

            artifact.mkdir()

            with self.assertRaises(FileExistsError):
                preparation_owner.publish(artifact, output)

        self.assertEqual("verified wheel", (output / "wheel.whl").read_text())
        self.assertEqual([output], list(self.root.iterdir()))

    def test_partial_tool_download_failure_leaves_no_output_or_staging(self):
        repository = Path(__file__).resolve().parent.parent
        pin = self.root / "pin.json"

        pin.write_text(json.dumps({"name": "wheelhouse.pyz", "url": "https://example.test/wheelhouse.pyz", "sha256": "b" * 64}))
        args = SimpleNamespace(tool_pin=pin, tool=None, offline=False)
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = "https://example.test/wheelhouse.pyz"
        response.read.side_effect = [b"partial tool bytes", OSError("download interrupted")]

        with self.assertRaisesRegex(OSError, "download interrupted"):
            with preparation_owner.preparation_stage(self.root) as stage:
                with patch.object(preparation_owner, "urlopen", return_value=response):
                    preparation_owner.prepare(args, repository, self.root, stage)

        self.assertEqual([pin], list(self.root.iterdir()))


    def test_nested_output_parent_is_created_without_leaving_operation_scratch(self):
        parent = self.root / "nested" / "runs"

        with preparation_owner.preparation_stage(parent) as stage:
            self.assertTrue(stage.is_dir())

        self.assertTrue(parent.is_dir())
        self.assertEqual([], list(parent.iterdir()))
