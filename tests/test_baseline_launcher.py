"""Scientific baseline recipes retain the intact records and explicit tolerances."""

from pathlib import Path
import unittest


class BaselineScientificRecipeTests(unittest.TestCase):
    def test_preparation_keeps_the_exact_seven_member_reference_snapshot(self):
        recipe = Path("tools/baseline.sh").read_text()

        for member in (
            "provenance.json",
            "H/valid.lmdb",
            "H/valid_dbid.pkl",
            "H/dict.txt",
            "C/valid.lmdb",
            "C/valid_dbid.pkl",
            "C/dict.txt",
        ):
            self.assertIn(member, recipe)

        self.assertIn("--count 2 --max-atoms 128 --max-tokens 130", recipe)
        self.assertIn('dst=/prepared/data,readonly', recipe)
        self.assertIn('dst=/prepared/weight,readonly', recipe)

    def test_comparison_keeps_each_literal_scientific_tolerance_and_current_gitlink(self):
        recipe = Path("tools/baseline.sh").read_text()

        for name in ("RUN_ID", "LABEL_ATOL", "ATOL", "RTOL"):
            self.assertIn("NMRNET_" + name + "_INPUT", recipe)

        self.assertIn('test-image.source.json', recipe)
        self.assertIn('built-upstream.txt', recipe)
        self.assertIn('admit-completion run /outputs', recipe)
        self.assertIn('inference.wheelhouse.lock', recipe)
