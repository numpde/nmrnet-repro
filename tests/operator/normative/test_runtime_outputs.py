"""A missing or retagged provider output must refuse before stopping services."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from make import runtime
from make.bootstrap.acquisition.tools.work import allocate_run, publish_images


class RuntimeOutputTests(unittest.TestCase):
    def setUp(self):
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.checkout / "make").mkdir()
        shutil.copytree(runtime.ROOT / "make/bootstrap", self.checkout / "make/bootstrap")
        for name in ("images.py",):
            shutil.copyfile(runtime.ROOT / "make" / name, self.checkout / "make" / name)
        self.enterContext(patch.object(runtime, "ROOT", self.checkout))
        self.host = "unix:///fixture.sock"
        self.runtime = runtime.Runtime(self.host, "")
        self.plan = {"services": {role: {"image": role} for role in ("provider", "prediction", "reader", "smiles")}}
        self.enterContext(patch.object(self.runtime, "config", return_value=self.plan))
        self.enterContext(patch.object(self.runtime, "compose", return_value=["compose"]))
        self.containers = self.enterContext(patch.object(self.runtime, "containers", return_value=[]))
        self.calls = []
        self.enterContext(patch.object(self.runtime, "run", side_effect=self.run_port))

    def run_port(self, command, **options):
        self.calls.append(command)
        if command[0] == sys.executable:
            return subprocess.run(command, check=True, **options)
        if command[:4] == ["docker", "--host", self.host, "image"]:
            facts = [{"Id": "sha256:" + "b" * 64} for _role in self.plan["services"]]
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(facts))
        raise AssertionError(f"Unexpected lifecycle command: {command!r}")

    def test_missing_output_refuses_before_even_observing_live_containers(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.runtime._up()
        self.containers.assert_not_called()
        self.assertEqual(1, len(self.calls))

    def test_resolved_image_mismatch_refuses_before_configuration_or_stop(self):
        run = allocate_run(self.checkout, "build", {"profile": "provider", "engine": self.host, "dependencies": []}, "images.json")
        receipt = run / "inputs/image-id"
        receipt.write_text("sha256:" + "a" * 64 + "\n")
        publish_images(self.checkout, run, receipt, ["nmrnet-repro/provider:local"])
        with self.assertRaisesRegex(ValueError, "differs from the latest successful build"):
            self.runtime._up()
        self.assertEqual(2, len(self.calls))
        self.assertEqual(["docker", "--host", self.host, "image", "inspect"], self.calls[1][:5])
