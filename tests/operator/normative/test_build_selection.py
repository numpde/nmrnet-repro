"""The common build front door selects Net's declared scientific roles."""

from pathlib import Path
import tomllib
import unittest


class BuildSelectionTests(unittest.TestCase):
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

        self.assertIn(
            "include $(REPOSITORY_ROOT)/make/bootstrap/acquisition/tools/provider.mk",
            Path("Makefile").read_text()
        )
