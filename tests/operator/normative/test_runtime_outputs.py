"""Selected image admission precedes live deployment inspection."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from make import runtime
from make.bootstrap.acquisition.tools.work import allocate_run, publish_images


class RuntimeOutputTests(unittest.TestCase):
    def setUp(self):
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))

        (self.checkout / "make").mkdir()
        shutil.copytree(runtime.ROOT / "make/bootstrap", self.checkout / "make/bootstrap")
        shutil.copyfile(runtime.ROOT / "make/images.py", self.checkout / "make/images.py")
        shutil.copyfile(runtime.ROOT / "make/deployment.py", self.checkout / "make/deployment.py")
        shutil.copyfile(runtime.ROOT / "make/deploy.sh", self.checkout / "make/deploy.sh")
        (self.checkout / "deployments/local").mkdir(parents=True)
        (self.checkout / "tmp").mkdir()
        self.endpoint = "unix:///fixture.sock"

        self.rendered = {
            "services": {
                role: {"image": f"nmrnet-repro/{role}:local", "command": [role]}
                for role in ("provider", "prediction", "reader", "smiles")
            },
            "configs": {
                "provider": {"file": "/fixture/provider.toml"},
                "models": {"file": "/fixture/models.json"},
            },
            "secrets": {"credential": {"file": "/fixture/credential-secret.json"}},
            "volumes": {},
        }

        for role in ("provider", "prediction", "reader", "smiles"):
            self.rendered["services"][role].update(
                user="1000:1000",
                read_only=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                network_mode="none",
                ipc="private",
                cgroup="private",
                entrypoint=["/usr/local/bin/python", "-I", "-B", "-m", "fixture"],
                volumes=[],
                configs=[],
                secrets=[],
            )

        self.rendered["services"]["provider"]["command"] = ["--config", "/provider.toml"]

        self.rendered["services"]["provider"]["volumes"] = [
            {
                "type": "bind",
                "source": "/fixture/credential.json",
                "target": "/credential.json",
                "read_only": True,
                "bind": {"create_host_path": False},
            },
            {"type": "volume", "source": "provider-lifetime", "target": "/attempts"},
            {"type": "volume", "source": "interpreter-socket", "target": "/interpreter"},
            {"type": "volume", "source": "api-proxy", "target": "/proxy"},
            {
                "type": "volume",
                "source": "api-outbox",
                "target": "/outbox",
                "read_only": True,
                "volume": {"nocopy": True},
            },
        ]

        self.rendered["services"]["provider"]["configs"] = [{"source": "provider", "target": "/provider.toml"}]

        self.rendered["services"]["provider"]["secrets"] = [
            {"source": "credential", "target": "/secret/credential.json"}
        ]

        self.rendered["services"]["prediction"]["volumes"] = [
            {
                "type": "bind",
                "source": "/fixture/checkpoints",
                "target": "/checkpoints",
                "read_only": True,
                "bind": {"create_host_path": False},
            },
            {"type": "volume", "source": "prediction", "target": "/native/prediction"},
        ]

        self.rendered["services"]["prediction"]["configs"] = [{"source": "models", "target": "/models.json"}]

        self.rendered["services"]["reader"]["volumes"] = [
            {"type": "volume", "source": "reader", "target": "/native/reader"},
        ]

        self.rendered["services"]["smiles"]["volumes"] = [
            {"type": "volume", "source": "smiles", "target": "/native/smiles"},
        ]

        (self.checkout / "rendered.json").write_text(json.dumps(self.rendered))
        tools = self.checkout / "make/bootstrap/acquisition/tools"

        (tools / "deployment.sh").write_text(r'''set -euo pipefail
deployment_plan() { "$@"; }
deployment_images() {
    cp "$TEST_IMAGE_FACTS" "$1"
    touch "$TEST_ROOT/image-inspected"
}
deployment_probe() { touch "$TEST_ROOT/probe-$1"; }
deployment_run() {
    local root=$1 operation=$2 endpoint=$3 deployment=$4
    printf '%s\0' "$@" > "$root/owner-args"
    if [[ ${TEST_FRONTDOOR_ONLY-} == 1 ]]; then return 0; fi
    mkdir -p "$root/tmp/run/inputs" "$root/tmp/run/logs"
    deployment_compose_argv "$root" "$deployment" "$root/tmp/run/inputs/compose.argv"
    deployment_admit "$root" "$root/rendered.json" "$root/tmp/run" "$endpoint" fixture-revision
    touch "$root/next-phase-reached"
}
''')

        (tools / "operator.sh").write_text(r'''choose() { printf 'local\n'; }
select_docker() { docker_host='unix:///fixture.sock'; docker_context=fixture; }
''')

        shutil.copyfile(runtime.ROOT / "Makefile", self.checkout / "Makefile")

        facts = [
            {"id": "sha256:" + letter * 64, "user": "1000:1000", "os": "linux", "architecture": "amd64", "labels": {}}
            for letter in "bcde"
        ]

        self.facts = facts

        facts_path = self.checkout / "image-facts.jsonl"

        facts_path.write_text("".join((json.dumps(item) + "\n") for item in facts))
        self.facts_path = facts_path
        self.command = ["bash", str(self.checkout / "make/deploy.sh"), "up", self.endpoint, "local"]
        self.environment = dict(os.environ, TEST_ROOT=str(self.checkout), TEST_IMAGE_FACTS=str(facts_path))

    def execute(self):
        return subprocess.run(
            self.command,
            cwd=self.checkout,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def publish_provider(self, identity):
        run = allocate_run(
            self.checkout,
            "build",
            {"profile": "provider", "engine": self.endpoint, "dependencies": []},
            "images.json",
        )

        receipt = run / "inputs/image-id"

        receipt.write_text(identity + "\n")
        publish_images(self.checkout, run, receipt, ["nmrnet-repro/provider:local"])

    def test_missing_provider_output_refuses_before_image_or_live_inspection(self):
        result = self.execute()

        self.assertNotEqual(0, result.returncode, result.stderr)
        self.assertFalse((self.checkout / "image-inspected").exists())
        self.assertFalse((self.checkout / "next-phase-reached").exists())

    def test_retagged_provider_image_refuses_before_config_probe_or_live_inspection(self):
        selected = "sha256:" + "a" * 64

        self.publish_provider(selected)

        result = self.execute()

        self.assertNotEqual(0, result.returncode, result.stderr)
        self.assertTrue((self.checkout / "image-inspected").exists())
        self.assertFalse((self.checkout / "probe-config-provider").exists())
        self.assertFalse((self.checkout / "next-phase-reached").exists())

    def test_reader_and_smiles_must_share_the_declared_geometry_image(self):
        selected = "sha256:" + "a" * 64

        self.publish_provider(selected)
        self.facts[0]["id"] = selected

        self.facts_path.write_text("".join((json.dumps(item) + "\n") for item in self.facts))

        result = self.execute()

        self.assertNotEqual(0, result.returncode, result.stderr)
        self.assertTrue((self.checkout / "image-inspected").exists())
        self.assertFalse((self.checkout / "probe-config-provider").exists())
        self.assertFalse((self.checkout / "next-phase-reached").exists())

    def test_success_emits_and_runs_the_four_retained_config_probes(self):
        self.publish_provider("sha256:" + "b" * 64)
        self.facts[3]["id"] = self.facts[2]["id"]

        self.facts_path.write_text("".join((json.dumps(item) + "\n") for item in self.facts))

        result = self.execute()

        self.assertEqual(0, result.returncode, result.stderr)
        names = ("config-provider", "config-prediction", "config-reader", "config-smiles")
        selected = (self.checkout / "tmp/run/inputs/config-probes.argv").read_bytes()

        self.assertEqual(b"".join((name.encode() + b"\0") for name in names), selected)

        for name in names:
            prefix = self.checkout / "tmp/run/inputs" / name

            self.assertTrue(prefix.with_suffix(".image").is_file())
            self.assertTrue((self.checkout / f"probe-{name}").is_file())

        self.assertTrue((self.checkout / "next-phase-reached").exists())
        provider_grants = (self.checkout / "tmp/run/inputs/config-provider.grants").read_bytes().split(b"\0")
        prediction_grants = (self.checkout / "tmp/run/inputs/config-prediction.grants").read_bytes().split(b"\0")

        self.assertIn(b"type=bind,src=/fixture/credential.json,dst=/credential.json,readonly", provider_grants)
        self.assertIn(b"type=bind,src=/fixture/provider.toml,dst=/provider.toml,readonly", provider_grants)

        self.assertIn(
            b"type=bind,src=/fixture/credential-secret.json,dst=/secret/credential.json,readonly",
            provider_grants
        )

        self.assertIn(b"type=bind,src=/fixture/checkpoints,dst=/checkpoints,readonly", prediction_grants)

        for name in ("provider", "prediction", "reader", "smiles"):
            volumes = (self.checkout / "tmp/run/inputs" / f"config-{name}.volumes").read_bytes()

            self.assertEqual(b"", volumes)

    def test_make_up_and_down_forward_selected_endpoint_and_deployment(self):
        for operation in ("up", "down"):
            with self.subTest(operation=operation):
                result = subprocess.run(
                    ["make", "-f", str(self.checkout / "Makefile"), operation],
                    cwd=self.checkout,
                    env=self.environment | {"TEST_FRONTDOOR_ONLY": "1"},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

                self.assertEqual(0, result.returncode, result.stderr)
                forwarded = (self.checkout / "owner-args").read_bytes().split(b"\0")[:-1]

                self.assertEqual(
                    [str(self.checkout).encode(), operation.encode(), self.endpoint.encode(), b"local"],
                    forwarded,
                )


if __name__ == "__main__":
    unittest.main()
