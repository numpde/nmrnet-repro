"""Baseline success requires its actual scientific producer receipt."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from tools.baseline_output import admit_completion


class BaselineCompletionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_actual_scientific_receipts_are_admitted_without_rewriting(self):
        for (action, relative, run_id) in (
            ("prepare", "prepared/provenance.json", None),
            ("run", "reference/complete.json", "reference"),
        ):
            with self.subTest(action=action):
                receipt = self.root / relative

                receipt.parent.mkdir(parents=True)

                receipt.write_bytes(b"{\n"
                    b"  \"scientific_receipt\": true\n"
                    b"}\n")

                before = (receipt.read_bytes(), receipt.stat().st_ino)

                self.assertEqual({"action": action, "receipt": relative}, admit_completion(self.root, action, run_id))
                self.assertEqual(before, (receipt.read_bytes(), receipt.stat().st_ino))

    def test_missing_receipt_and_unsafe_run_name_refuse(self):
        with self.assertRaises(FileNotFoundError):
            admit_completion(self.root, "prepare")

        for run_id in ("..", "../outside", "", "/absolute"):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                admit_completion(self.root, "run", run_id)

    def test_link_and_fifo_receipts_refuse_without_hanging(self):
        receipt = self.root / "prepared/provenance.json"

        receipt.parent.mkdir()
        target = self.root / "target"

        target.write_text("{}")

        for kind in ("link", "fifo"):
            with self.subTest(kind=kind):
                if kind == "link":
                    receipt.symlink_to(target)
                else:
                    os.mkfifo(receipt)

                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "tools.baseline_output",
                        "admit-completion",
                        "prepare",
                        str(self.root),
                    ],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )

                self.assertNotEqual(0, result.returncode)
                receipt.unlink()
