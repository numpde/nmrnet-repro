"""Qualify the locked native packages, without reading molecular input files."""

from provider_core.container_guard import require_container

require_container()

import importlib
import importlib.machinery
import importlib.metadata
import json
import re
import site
import sys
import sysconfig
import subprocess
import unittest
from pathlib import Path


class RDKitRuntimeNormativeTests(unittest.TestCase):
    def test_installed_distributions_match_the_complete_lock(self):
        document = json.loads(Path("/opt/rdkit/preparation.wheelhouse.lock").read_bytes())
        expected = sorted((package["name"], package["version"]) for package in document["resolution"]["packages"])

        installed = sorted(
            (re.sub(r"[-_.]+", "-", distribution.metadata["Name"]).lower(), distribution.version)
            for distribution in importlib.metadata.distributions()
        )

        self.assertEqual(expected, installed)

    def test_interpreter_is_isolated_from_base_packages_and_checkout(self):
        self.assertEqual(1, sys.flags.isolated)
        self.assertFalse(site.ENABLE_USER_SITE)

        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "from pathlib import Path; import sys; assert not any(Path(item).resolve().is_relative_to('/workspace') for item in sys.path)",
            ],
            check=True,
        )

    def test_all_three_packages_load_native_extensions_from_the_installed_environment(self):
        installed = Path(sysconfig.get_path("platlib")).resolve()

        for name in ("rdkit.rdBase", "numpy._core._multiarray_umath", "PIL._imaging"):
            with self.subTest(module=name):
                module = importlib.import_module(name)
                origin = Path(module.__file__).resolve(strict=True)

                self.assertTrue(origin.is_relative_to(installed), msg=f"{name} loaded outside the isolated environment")
                self.assertTrue(origin.name.endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES)))
