"""Installed controller proof; no scientific inputs, credentials or live service.

Adapts rdkit_runtime/test_runtime.py and provider-core's contract/test_installation.py
at 9c0d9b0. Source/lock packaging, native signing and isolated import origins are
different claims from semantic interpretation, prediction or deployment.
"""

from provider_core.container_guard import require_container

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
    def test_complete_distribution_inventory_and_native_signing(self):
        # The build owner validates full lock syntax/hashes. Here package/version
        # rows independently qualify the complete installed distribution set.
        lock = json.loads(Path("/opt/provider/provider.wheelhouse.lock").read_bytes())

        expected_distributions = [(package["name"], package["version"]) for package in lock["resolution"]["packages"]]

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
        installed = Path(sysconfig.get_path("purelib")).resolve()

        for name in (
            "provider_core",
            "nmrnet_provider.process",
            "nmrnet_provider.config",
            "nmrnet_provider.runtime",
            "nmrnet_inference.predict",
            "tools.artifacts",
            "acquisition_tool.installer.tools.container_guard",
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
        ):
            with self.subTest(absent=name):
                self.assertIsNone(importlib.util.find_spec(name))

        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "from pathlib import Path; import sys; assert not any(Path(item).is_relative_to('/workspace') for item in sys.path)",
            ],
            check=True,
        )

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
