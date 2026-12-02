"""Installed controller proof; no scientific inputs, credentials or live service.

Adapts rdkit_runtime/test_runtime.py and provider-core's contract/test_installation.py
at 9c0d9b0. Source/lock packaging, native signing and isolated import origins are
different claims from semantic interpretation, prediction or deployment.
"""

from tools.container_guard import require_container

require_container()

import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import site
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


class ProviderRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.release = json.loads(Path("/input/provider-core-release.json").read_bytes())
        self.core_wheel = next(name for name in self.release["files"] if name.endswith("-py3-none-any.whl"))

    def test_complete_distribution_inventory_and_native_signing(self):
        # The build owner validates full lock syntax/hashes. Here package/version
        # rows independently qualify the complete installed distribution set.
        expected_distributions = sorted(
            (package_version[1], package_version[2])
            for lock_name in ("provider-core-install.lock", "nmr-input-install.lock")
            for lock_line in (Path("/opt/provider") / lock_name).read_text().splitlines()
            if (package_version := re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s;]+) \\", lock_line))
        )

        self.assertIn(
            ("provider-core", self.core_wheel.removeprefix("provider_core-").removesuffix("-py3-none-any.whl")),
            expected_distributions,
        )

        installer = json.loads(Path("/opt/provider-tools/installer/release.json").read_bytes())
        wheel = Path("/opt/provider-tools/installer/wheels") / installer["name"]

        self.assertEqual(wheel.stat().st_size, installer["size"])
        self.assertEqual(hashlib.sha256(wheel.read_bytes()).hexdigest(), installer["sha256"])
        expected_distributions.append(("pip", installer["name"].split("-")[1]))

        self.assertTrue(
            Path(importlib.import_module("pip").__file__)
            .resolve()
            .is_relative_to(Path(sysconfig.get_path("purelib")).resolve())
        )

        installed_distributions = sorted(
            (re.sub(r"[-_.]+", "-", distribution.metadata["Name"]).lower(), distribution.version)
            for distribution in importlib.metadata.distributions()
        )

        self.assertEqual(sorted(expected_distributions), installed_distributions)
        key = Ed25519PrivateKey.generate()

        key.public_key().verify(key.sign(b"installed provider controller"), b"installed provider controller")

    def test_isolated_interpreter_loads_only_image_owned_modules(self):
        self.assertEqual(1, sys.flags.isolated)
        self.assertFalse(site.ENABLE_USER_SITE)
        self.assertNotEqual(sys.base_prefix, sys.prefix)
        installed = Path(sysconfig.get_path("purelib")).resolve()

        for name in (
            "provider_core",
            "nmr_input",
            "nmrnet_provider.process",
            "nmrnet_provider.config",
            "nmrnet_provider.runtime",
            "nmrnet_inference.predict",
            "tools.artifacts",
            "tools.container_guard",
            "provider_core.provider_proxy",
            "provider_core.bound_http_proxy",
        ):
            with self.subTest(module=name):
                origin = Path(importlib.import_module(name).__file__).resolve(strict=True)

                self.assertTrue(origin.is_relative_to(installed), msg=str(origin))

        for name in (
            "torch",
            "rdkit",
            "numpy",
            "lmdb",
            "setuptools",
            "tests",
            "packages",
            "repository_checks",
            "nmrnet_provider.worker_main",
            "nmrnet_provider.startup_capture",
            "nmrnet_provider.launch_capture",
        ):
            with self.subTest(absent=name):
                self.assertIsNone(importlib.util.find_spec(name))

        self.assertFalse(any(Path(item).is_relative_to("/workspace") for item in sys.path))

    def test_foreground_help_ignores_current_directory_and_pythonpath(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            (root / "nmrnet_provider").mkdir()
            (root / "nmrnet_provider/__init__.py").write_text("raise RuntimeError('PRIVATE ambient import')")

            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-m",
                    "nmrnet_provider.process",
                    "--help",
                ],
                cwd=root,
                env={**os.environ, "PYTHONPATH": str(root)},
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )

            self.assertEqual(0, result.returncode, msg=result.stderr)
            self.assertIn("--config", result.stdout)
            self.assertNotIn("PRIVATE", result.stdout + result.stderr)
            self.assertEqual("", result.stderr)

    def test_consumed_dependency_inventory_is_retained_in_the_image(self):
        evidence = json.loads(Path("/opt/provider/dependency-inputs.json").read_bytes())

        self.assertEqual({"runtime", "input"}, set(evidence))
        input_lock = Path("/opt/provider/nmr-input-install.lock").read_bytes()

        self.assertEqual(hashlib.sha256(input_lock).hexdigest(), evidence["input"]["lock_sha256"])
        version = importlib.metadata.version("nmr-input")

        self.assertIn(f"nmr-input=={version}", input_lock.decode())
        (input_digest,) = re.findall(r"--hash=sha256:([0-9a-f]{64})", input_lock.decode())

        self.assertEqual({f"nmr_input-{version}-py3-none-any.whl": input_digest}, evidence["input"]["files"])

        self.assertEqual(
            evidence["runtime"]["files"],
            {
                **self.release["dependency_inputs"]["runtime"]["files"],
                self.core_wheel: self.release["files"][self.core_wheel],
            },
        )

        self.assertEqual(
            evidence["runtime"]["lock_sha256"],
            self.release["files"][self.core_wheel.removesuffix("-py3-none-any.whl") + "-install.lock"],
        )

        self.assertEqual(
            evidence["runtime"]["lock_sha256"],
            hashlib.sha256(Path("/opt/provider/provider-core-install.lock").read_bytes()).hexdigest(),
        )
