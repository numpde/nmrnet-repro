"""Keep scientific source, CPU dependencies and domain recipes on common owners."""

from provider_core.container_guard import require_container

require_container()
from pathlib import Path
import tomllib
import unittest


class ScientificWiringTests(unittest.TestCase):
    def test_inference_uses_the_authored_upstream_gitlink_and_cpu_torch(self):
        self.assertIn("url = https://github.com/numpde/fork-of-NMRNetplusplus", Path(".gitmodules").read_text())
        declaration = Path("compose/images.yaml").read_text()

        self.assertIn("upstream: ./NMRNetplusplus", declaration)
        dockerfile = Path("containers/inference/Dockerfile").read_text()

        self.assertIn("COPY --from=upstream", dockerfile)
        project = tomllib.loads(Path("requirements/inference.pyproject.toml").read_text())

        self.assertIn("torch==2.13.0+cpu", project["project"]["dependencies"])
        self.assertIn("download.pytorch.org", str(project["tool"]["wheelhouse"]["sources"]["torch"]))

    def test_provider_preparation_contains_only_real_model_and_source_work(self):
        recipe = Path("tools/provider_prepare.sh").read_text()

        self.assertIn("unicore_prepare.sh", recipe)
        self.assertIn("weight.zip", recipe)
        self.assertIn("checkpoints.zip", recipe)
        self.assertNotIn("image_build.sh", recipe)
        self.assertNotIn("packages.sh", recipe)

    def test_archive_choice_and_scientific_tolerances_are_literal_make_inputs(self):
        makefile = Path("Makefile").read_text()

        for name in ("ARCHIVE", "RUN_ID", "LABEL_ATOL", "ATOL", "RTOL", "RESUME_STAGE"):
            self.assertIn("$(value " + name + ")", makefile)

        self.assertIn('"$$NMRNET_ARCHIVE_INPUT"', makefile)
