"""Scientific source identities stay authored while complete resolution is shared."""

from provider_core.container_guard import require_container

require_container()
import json
from pathlib import Path
import tomllib
import unittest
from tools.build_unicore import source_identity


class DependencyOwnershipTests(unittest.TestCase):
    def test_unicore_source_has_one_closed_exact_version_revision_and_archive_identity(self):
        path = Path("requirements/unicore-source.json")
        document = json.loads(path.read_bytes())

        self.assertEqual({"name", "version", "commit", "url", "size", "sha256"}, set(document))
        self.assertEqual(document, source_identity(path))

    def test_cpu_torch_and_scientific_roots_remain_explicit_project_intent(self):
        project = tomllib.loads(Path("requirements/inference.pyproject.toml").read_text())

        self.assertIn("torch==2.13.0+cpu", project["project"]["dependencies"])
        self.assertEqual("https://pypi.org/simple", project["tool"]["wheelhouse"]["index"])
        source = project["tool"]["wheelhouse"]["sources"]["torch"]

        self.assertIn("download.pytorch.org", source["wheel"])
        self.assertRegex(source["sha256"], "^[0-9a-f]{64}$")
