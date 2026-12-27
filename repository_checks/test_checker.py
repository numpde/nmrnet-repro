"""The running checker must provide the Debian tools selected for this base."""

from provider_core.container_guard import require_container

require_container()

import json
import subprocess
import unittest

from repository_checks.quality.sources import ROOT


class CheckerTests(unittest.TestCase):
    def test_installed_debian_packages_match_the_lock(self):
        archives = json.loads((ROOT / "requirements/checker.os-packages.lock").read_bytes())["archives"]
        installed = subprocess.check_output(
            ["dpkg-query", "--show", "--showformat=${Package} ${Version} ${db:Status-Status}\\n", *archives],
            text=True,
        )

        self.assertCountEqual(
            [f"{name} {package['version']} installed" for name, package in archives.items()],
            installed.splitlines(),
        )
