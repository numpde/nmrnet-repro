"""NMRNet's actual role identities and probe grants precede deployment."""

import json
from pathlib import Path
import tempfile
import unittest
from make import deployment


class RuntimeOutputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inputs = self.root / "inputs"

        self.inputs.mkdir()

        self.rendered = {
            "services": {
                role: {
                    "image": role,
                    "command": [role],
                    "user": "1000:1000",
                    "entrypoint": ["python"],
                    "read_only": True,
                    "network_mode": "none",
                    "volumes": [],
                }
                for role in deployment.ROLES
            },
            "configs": {},
            "secrets": {},
            "volumes": {},
        }

        self.facts = [
            {"id": "sha256:" + letter * 64, "os": "linux", "architecture": "amd64", "user": "1000:1000", "labels": {}}
            for letter in "abcc"
        ]

        self.selected = self.root / "selected"

        self.selected.write_text(self.facts[0]["id"] + "\n")

    def admit(self):
        rendered = self.root / "rendered.json"

        rendered.write_text(json.dumps(self.rendered))
        facts = self.root / "facts.jsonl"

        facts.write_text("".join((json.dumps(image) + "\n") for image in self.facts))
        deployment.admit(rendered, self.selected, facts, self.inputs)

    def test_selected_provider_and_same_geometry_admit_all_four_probes(self):
        self.admit()

        self.assertEqual(
            [
                ("config-" + role)
                for role in deployment.ROLES
            ],
            (self.inputs / "config-probes.argv").read_bytes().decode().strip("\0").split("\0"),
        )

        for role in deployment.ROLES:
            arguments = (self.inputs / ("config-" + role + ".application")).read_bytes().decode().split("\0")

            self.assertIn("--check-config", arguments)

            self.assertEqual(
                self.facts[deployment.ROLES.index(role)]["id"],
                (self.inputs / ("config-" + role + ".image")).read_bytes().decode().strip("\0"),
            )

    def test_changed_provider_or_geometry_refuses_before_any_probe(self):
        for role in (0, 3):
            with self.subTest(role=role):
                original = self.facts[role]["id"]
                self.facts[role]["id"] = "sha256:" + "d" * 64

                with self.assertRaises(ValueError):
                    self.admit()

                self.assertEqual([], list(self.inputs.iterdir()))
                self.facts[role]["id"] = original

    def test_only_readonly_assets_survive_runtime_volume_projection(self):
        asset = {"type": "bind", "source": "/checkpoints", "target": "/checkpoints", "read_only": True}

        self.rendered["services"]["prediction"]["volumes"] = [
            asset,
            {"type": "volume", "source": "prediction", "target": "/native/prediction"},
        ]

        self.assertEqual([asset], deployment._probe_mounts(self.rendered, "prediction"))

        self.rendered["services"]["prediction"]["volumes"].append(
            {"type": "volume", "source": "unclassified", "target": "/unexpected"}
        )

        with self.assertRaisesRegex(ValueError, "unclassified writable volume"):
            deployment._probe_mounts(self.rendered, "prediction")
