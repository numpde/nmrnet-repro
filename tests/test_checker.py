"""Declared Debian system inputs remain exact before checker installation."""

from provider_core.container_guard import require_container

require_container()
import copy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from tools import checker, checker_acquisition


class CheckerDependencyFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "dependencies.json"
        self.directory = self.root / "dependencies"

        self.directory.mkdir()
        self.shared = self.root / "shared"

        self.shared.mkdir()

        self.document = {
            "schema": "nmrnet.checker-dependencies.v1",
            "platform": "linux/amd64",
            "base": "docker.io/library/python:3.14.10-slim-bookworm@sha256:" + "a" * 64,
            "packages": [],
        }

        for (name, version, filename) in (
            ("git", "1:2.39.5-0+deb12u3", "git_2.39.5-0+deb12u3_amd64.deb"),
            ("make", "4.3-4.1", "make_4.3-4.1_amd64.deb"),
        ):
            body = (name + " fixture bytes").encode()

            # silent-defaults: allow-contract -- Synthetic Ruff wheel declarations use the Python package host and Git/Make package declarations use the Debian host for exact checker admission; proof=tests/test_checker.py::CheckerDeclarationTests.test_valid_exact_inputs_and_receipt_are_accepted
            host = (
                "https://files.pythonhosted.org/packages/fixture/"
                if name == "ruff"
                else "https://deb.debian.org/debian/pool/main/fixture/"
            )

            self.document["packages"].append(
                {
                    "name": name,
                    "version": version,
                    "file": filename,
                    "url": host + filename,
                    "size": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                }
            )

            ((self.shared if name == "ruff" else self.directory) / filename).write_bytes(body)

        self.write()
        self.complete()

    def write(self):
        self.path.write_text(json.dumps(self.document))

    def complete(self):
        (self.directory / ".complete").write_text(
            json.dumps(checker.private_inventory(*checker.admitted_declaration(self.path), self.directory))
        )


class CheckerDeclarationTests(CheckerDependencyFixture):
    def test_unknown_missing_and_wrong_container_fields_are_rejected(self):
        for field in self.document:
            for change in ("missing", "extra", "type"):
                with self.subTest(field=field, change=change):
                    document = copy.deepcopy(self.document)

                    if change == "missing":
                        del document[field]
                    elif change == "extra":
                        document["unreviewed"] = True
                    else:
                        document[field] = None

                    self.path.write_text(json.dumps(document))

                    with self.assertRaises(ValueError):
                        checker.declaration(self.path)

    def test_package_fields_and_types_never_raise_accidental_type_errors(self):
        for field in self.document["packages"][0]:
            for change in ("missing", "extra", "type"):
                with self.subTest(field=field, change=change):
                    document = copy.deepcopy(self.document)
                    package = document["packages"][0]

                    if change == "missing":
                        del package[field]
                    elif change == "extra":
                        package["resolver_options"] = []
                    else:
                        package[field] = None

                    self.path.write_text(json.dumps(document))

                    with self.assertRaises(ValueError):
                        checker.declaration(self.path)

    def test_duplicate_json_fields_and_packages_are_rejected(self):
        self.path.write_text('{"schema":1,"schema":2}')

        with self.assertRaisesRegex(ValueError, "duplicate JSON"):
            checker.declaration(self.path)

        self.document["packages"].append(copy.deepcopy(self.document["packages"][0]))
        self.write()

        with self.assertRaisesRegex(ValueError, "duplicate package"):
            checker.declaration(self.path)

    def test_wrong_hosts_paths_architectures_and_versions_are_rejected(self):
        for (field, value) in (
            ("url", "https://example.invalid/git.deb"),
            ("url", "http://deb.debian.org/git.deb"),
            ("file", "../../escape.deb"),
            ("file", "git_2.39.5-0+deb12u3_arm64.deb"),
            ("version", "1:2.39.4"),
            ("size", True),
            ("sha256", "a" * 63),
        ):
            with self.subTest(field=field, value=value):
                document = copy.deepcopy(self.document)
                document["packages"][0][field] = value

                self.path.write_text(json.dumps(document))

                with self.assertRaises(ValueError):
                    checker.declaration(self.path)

    def test_stale_completion_does_not_admit_changed_missing_or_extra_bytes(self):
        filename = self.document["packages"][0]["file"]
        path = self.directory / filename
        original = path.read_bytes()

        path.write_bytes(b"changed")

        with self.assertRaises(ValueError) as caught:
            checker.check(self.path, self.directory, self.document["base"])

        self.assertIn("bytes differ from its declaration", str(caught.exception))
        self.assertIn(repr(filename), str(caught.exception))
        path.unlink()

        with self.assertRaisesRegex(ValueError, "files differ"):
            checker.check(self.path, self.directory, self.document["base"])

        path.write_bytes(original)
        (self.directory / "extra.deb").write_bytes(b"extra")

        with self.assertRaisesRegex(ValueError, "files differ"):
            checker.check(self.path, self.directory, self.document["base"])

    def test_symlinked_artifact_cannot_reuse_a_valid_receipt(self):
        path = self.directory / self.document["packages"][0]["file"]
        original = self.root / "original"

        path.rename(original)
        path.symlink_to(original)

        with self.assertRaises(OSError):
            checker.check(self.path, self.directory, self.document["base"])

    def test_changed_declaration_invalidates_an_existing_receipt(self):
        self.document["base"] = self.document["base"].replace("a" * 64, "b" * 64)

        self.write()

        with self.assertRaisesRegex(ValueError, "completion receipt"):
            checker.check(self.path, self.directory, self.document["base"])

    def test_offline_install_refuses_changed_artifacts_before_any_installation(self):
        (self.directory / self.document["packages"][0]["file"]).write_bytes(b"changed")

        with patch.object(checker.subprocess, "run") as command, self.assertRaises(ValueError):
            checker.install(self.path, self.directory, self.document["base"])

        command.assert_not_called()

    def test_offline_install_uses_only_declared_artifacts_and_checks_versions(self):
        calls = []

        def command(arguments, **kwargs):
            calls.append(arguments)

            if arguments[0] == "dpkg-query":
                package = next(package for package in self.document["packages"] if package["name"] == arguments[-1])

                return SimpleNamespace(stdout=package["version"])

            if arguments[0] == "ruff":
                return SimpleNamespace(stdout="ruff 0.15.15\n")

            if arguments[:4] == ["python3", "-m", "pip", "install"]:
                self.assertTrue(
                    {"--no-index", "--no-deps", "--require-hashes", "--only-binary=:all:"} <= set(arguments)
                )

                lock = Path(arguments[arguments.index("--requirement") + 1]).read_text()

                self.assertIn("ruff==0.15.15 --hash=sha256:", lock)

            return SimpleNamespace(stdout="")

        with patch.object(checker.subprocess, "run", side_effect=command):
            checker.install(self.path, self.directory, self.document["base"])

        expected = [
            str(self.directory / package["file"])
            for package in self.document["packages"]
            if package["name"] != "ruff"
        ]

        self.assertEqual(calls[0], ["dpkg", "--install", *expected])

    def test_acquisition_passes_only_declared_system_artifacts_to_the_shared_owner(self):
        output = self.root / "acquired"

        def transfer(directory, *, url, name, size, digest, algorithm):
            self.assertEqual("sha256", algorithm)
            source = self.directory / name

            self.assertEqual(size, source.stat().st_size)
            self.assertEqual(digest, hashlib.sha256(source.read_bytes()).hexdigest())
            (directory / name).write_bytes(source.read_bytes())

        with patch.object(checker_acquisition, "fetch_sized_artifact", side_effect=transfer) as fetch:
            checker_acquisition.download(self.path, output, self.document["base"])

        self.assertEqual(len(self.document["packages"]), fetch.call_count)
        checker.check(self.path, output, self.document["base"])
