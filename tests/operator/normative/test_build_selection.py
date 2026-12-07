"""The common build front door selects Net's declared scientific roles."""

from pathlib import Path
import subprocess
import tomllib
import unittest


class BuildSelectionTests(unittest.TestCase):
    def test_unicore_backend_frontdoor_selects_the_independent_project(self):
        for action in ("tool", "prepare", "lock", "acquire", "check"):
            with self.subTest(action=action):
                preview = subprocess.run(
                    [
                        "make",
                        "--no-print-directory",
                        "--dry-run",
                        f"packages/unicore/backend/{action}",
                        "DOCKER_CONTEXT=science",
                        "WHEELHOUSE=/reviewed/wheel pool",
                        "NETWORK_INTERFACE=wlp1s0",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout

                self.assertIn('--project requirements/build.pyproject.toml', preview)
                self.assertIn('--lock requirements/build.wheelhouse.lock', preview)
                self.assertIn('["worker-cpu"]["x-package"]', preview)
                self.assertIn('environment["base"], environment["resolver"]', preview)
                self.assertIn(f"'{action}'", preview)
                self.assertNotIn('--profile', preview)

    def test_roles_each_select_one_complete_authored_environment(self):
        declaration = Path("compose/images.yaml").read_text()

        for (role, project) in (
            ("provider", "provider"),
            ("geometry", "preparation"),
            ("worker-cpu", "inference"),
            ("checker", "checker"),
        ):
            with self.subTest(role=role):
                self.assertIn("  " + role + ":", declaration)
                self.assertIn("../requirements/" + project + ".pyproject.toml", declaration)
                self.assertIn("../requirements/" + project + ".wheelhouse.lock", declaration)

                dependencies = tomllib.loads(Path("requirements/" + project + ".pyproject.toml").read_text())[
                    "project"
                ]["dependencies"]

                self.assertTrue(dependencies)

        self.assertIn("include $(REPOSITORY_ROOT)/hub/bootstrap/tools/hub.mk", Path("Makefile").read_text())
