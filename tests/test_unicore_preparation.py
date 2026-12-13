"""Scientific source capture and the reviewed Uni-Core wheel identity."""

import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile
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

    def test_wheel_filename_and_embedded_identity_must_match_declared_source(self):
        for (filename, name, version) in [
            ("other-0.0.1-py3-none-any.whl", "unicore", "0.0.1"),
            ("unicore-0.0.1-py3-none-any.whl", "other", "0.0.1"),
            ("unicore-0.0.1-py3-none-any.whl", "unicore", "0.0.2"),
        ]:
            with self.subTest(filename=filename, name=name, version=version):
                wheel = self.root / filename

                with zipfile.ZipFile(wheel, "w") as archive:
                    archive.writestr(
                        "unicore-0.0.1.dist-info/METADATA",
                        f"Name: {name}\n"
                        f"Version: {version}\n",  # machine-string: wheel METADATA requires field values without Python expression labels.
                    )

                with self.assertRaises(ValueError):
                    prepare_unicore.validate_wheel(wheel, "0.0.1")

    def test_backend_emits_an_exact_reviewable_pin_without_resolving_or_installing(self):
        project = self.root / "inference.pyproject.toml"

        project.write_text(
            '[project]\n'
            'name="inference"\n'
            'version="0"\n'
            'dependencies=[]\n'
            '[tool.wheelhouse]\n'
            'index="https://pypi.org/simple"\n'
        )

        output = self.root / "output"
        commands = []

        def backend(command, **options):
            commands.append(command)
            self.assertEqual("315532800", options["env"]["SOURCE_DATE_EPOCH"])
            self.assertEqual("0", options["env"]["PYTHONHASHSEED"])
            wheel = output / "unicore-0.0.1-py3-none-any.whl"

            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("unicore-0.0.1.dist-info/METADATA",
                    "Name: unicore\n"
                    "Version: 0.0.1\n")

        with patch.object(prepare_unicore.subprocess, "run", side_effect=backend):
            prepare_unicore.build(self.root, self.declaration, project, output, "sha256:" + "a" * 64)

        self.assertEqual(1, len(commands))
        self.assertEqual(["wheel"], [word for word in commands[0] if word == "wheel"])

        for flag in ("--no-index", "--no-deps", "--no-build-isolation", "--no-cache-dir"):
            self.assertIn(flag, commands[0])

        wheel = output / "unicore-0.0.1-py3-none-any.whl"
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        receipt = json.loads((output / "receipt.json").read_bytes())

        self.assertEqual({"filename": wheel.name, "sha256": digest}, receipt["wheel"])
        patch_text = (output / "inference-project.patch").read_text()

        self.assertIn("unicore==0.0.1", patch_text)
        self.assertIn("../data/artifacts/unicore/" + digest + "/" + wheel.name, patch_text)
        self.assertIn(digest, patch_text)
        self.assertNotIn("unicore", project.read_text())

    def test_reuse_requires_the_fresh_artifact_bytes_and_a_regular_wheel(self):
        fresh = self.root / "fresh"
        durable = self.root / "durable"

        fresh.mkdir()
        durable.mkdir()
        wheel = durable / "unicore-0.0.1-py3-none-any.whl"

        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("unicore-0.0.1.dist-info/METADATA",
                "Name: unicore\n"
                "Version: 0.0.1\n")

        original = wheel.read_bytes()

        (fresh / "receipt.json").write_text(
            json.dumps(
                {
                    "source": {"version": "0.0.1"},
                    "wheel": {"filename": wheel.name, "sha256": hashlib.sha256(original).hexdigest()},
                }
            )
        )

        prepare_unicore.verify_reuse(fresh, durable)

        with zipfile.ZipFile(wheel, "a") as archive:
            archive.writestr("unexpected.py", "changed artifact")

        with self.assertRaises(ValueError) as refusal:
            prepare_unicore.verify_reuse(fresh, durable)

        self.assertIn("wheel_digest=", str(refusal.exception))
        self.assertIn("expected_digest=", str(refusal.exception))
        wheel.unlink()
        original_wheel = fresh / wheel.name

        original_wheel.write_bytes(original)
        wheel.symlink_to(original_wheel)

        with self.assertRaises((OSError, ValueError)):
            prepare_unicore.verify_reuse(fresh, durable)
