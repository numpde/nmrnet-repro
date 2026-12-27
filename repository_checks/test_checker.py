"""The running checker must provide the Debian tools selected for this base."""

from provider_core.container_guard import require_container

require_container()

import json
import subprocess
import unittest

from repository_checks.quality.sources import ROOT


class CheckerTests(unittest.TestCase):
    """Exercise the installed package database in the offline checker."""

    def test_installed_debian_packages_match_the_lock(self) -> None:
        """Include transitive packages and reject unpacked but unconfigured tools."""
        archives = json.loads((ROOT / "requirements/checker.os-packages.lock").read_bytes())["archives"]

        installed_packages = subprocess.check_output(
            ["/usr/bin/dpkg-query", "--show", "--showformat=${Package} ${Version} ${db:Status-Status}\\n", "--", *archives],
            text=True,
        )

        self.assertCountEqual(
            [
                f"{package_name} {archive['version']} installed"
                for (package_name, archive) in archives.items()
            ],
            installed_packages.splitlines(),
        )
