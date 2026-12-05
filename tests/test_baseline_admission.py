"""A baseline producer receipt cannot admit another named scientific comparison."""

from pathlib import Path
import tempfile
import unittest
from tools.baseline_output import admit_completion


class BaselineAdmissionTests(unittest.TestCase):
    def test_another_run_receipt_does_not_admit_the_requested_run(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        other = root / "other/complete.json"

        other.parent.mkdir()
        other.write_text("{}")

        with self.assertRaises(FileNotFoundError):
            admit_completion(root, "run", "requested")

        self.assertEqual({"action": "run", "receipt": "other/complete.json"}, admit_completion(root, "run", "other"))
