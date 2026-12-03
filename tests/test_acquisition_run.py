"""Exercise the NMRNet single-worker adapter at the shared-owner boundary."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path.cwd()


class AcquisitionRunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

        native = self.root / "make/bootstrap/acquisition/tools/inference_native.sh"

        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_bytes(Path("make/bootstrap/acquisition/tools/inference_native.sh").read_bytes())
        tools = self.root / "tools"

        tools.mkdir()
        (self.root / "host").mkdir()

        for name in ("acquisition_run.sh", "acquisition_interface.sh", "operator_guidance.sh"):
            shutil.copyfile(ROOT / "tools" / name, tools / name)

        (tools / "docker_client.sh").write_text(
            "docker_client_prepare() { NMRNET_DOCKER_CONTEXT_INPUT=fixture; NMRNET_DOCKER_ENDPOINT_INPUT=unix:///fixture.sock; }\n"
        )

        owner = self.root / "make/bootstrap/acquisition/acquisition_tool"

        owner.mkdir(parents=True)
        shutil.copyfile(ROOT / "make/bootstrap/acquisition/tools/operator.sh", native.parent / "operator.sh")
        (owner / "source_update.py").write_text("# The SDK tests own verifier mechanics.\n")

        (owner / "owner.sh").write_text("""
acquisition_scope() {
    local receipt= status
    while [[ $1 != -- ]]; do
        if [[ $1 == --retired-receipt ]]; then receipt=$2; fi
        shift 2
    done
    shift
    if "$@"; then status=0; else status=$?; fi
    if [[ -n $receipt ]]; then printf 'retired\\n' > "$receipt"; fi
    return "$status"
}
acquisition_set_route() { printf 'route:%s\\n' "$1" >> "$EVENTS"; }
acquisition_worker() {
    while [[ ${1-} == --container-user || ${1-} == --timeout ]]; do
        if [[ $1 == --container-user ]]; then printf 'user:%s\\n' "$2" >> "$EVENTS";
        else printf 'timeout:%s\\n' "$2" >> "$EVENTS"; fi
        shift 2
    done
    local mode=$1 output=$2 worker_image=$3 grant_name=$4 app_name=$5
    local -n worker_grants=$grant_name worker_app=$app_name
    printf 'mode:%s\\nimage:%s\\ngrants:%s\\napp:%s\\n' "$mode" "$worker_image" "${worker_grants[*]}" "${worker_app[*]}" >> "$EVENTS"
    printf 'worker data\\n'
    printf -v "$output" '%s' "${WORKER_STATUS:-0}"
}
""")

        self.events = self.root / "events"
        self.env = {name: value for (name, value) in os.environ.items() if name != "NMRNET_SUPPRESS_NEXT_ACTIONS"}

        self.env.update({"NMRNET_NETWORK_INTERFACE_INPUT": "lo", "EVENTS": str(self.events)})

    def run_worker(self, *options, **extra):
        return subprocess.run(
            [
                "bash",
                str(self.root / "tools/acquisition_run.sh"),
                *options,
                "--success-note",
                "next",
                "--image",
                "fixture-image",
                "--",
                "--read-only",
                "--",
                "tool",
                "--network",
                "argument",
            ],
            env=self.env | extra,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_offline_worker_preserves_arguments_and_receipt_without_route_selection(self):
        receipt = self.root / "retired"

        self.env.pop("NMRNET_NETWORK_INTERFACE_INPUT")
        result = self.run_worker("--offline", "--retired-receipt", str(receipt), WORKER_STATUS="17")

        self.assertEqual(17, result.returncode, msg=result.stderr)
        self.assertEqual("worker data\n", result.stdout)
        self.assertEqual("retired\n", receipt.read_text())
        events = self.events.read_text()

        self.assertIn("mode:offline\n"
            "image:fixture-image",
            events)

        self.assertIn("grants:--read-only\n"
            "app:tool --network argument",
            events)

        self.assertNotIn("route:", events)
        self.assertNotIn("next", result.stderr)

    def test_explicit_execution_identity_reaches_shared_owner_without_becoming_a_raw_grant(self):
        receipt = self.root / "retired"
        result = self.run_worker("--offline", "--container-user", "1000:1001", "--retired-receipt", str(receipt))

        self.assertEqual(0, result.returncode, msg=result.stderr)
        events = self.events.read_text()

        self.assertIn("user:1000:1001\n"
            "mode:offline",
            events)

        self.assertIn("grants:--read-only\n", events)
        self.assertNotIn("--user", events)
        self.assertEqual("retired\n", receipt.read_text())

    def test_worker_timeout_and_identity_reach_the_shared_owner_together(self):
        receipt = self.root / "retired"
        result = self.run_worker("--offline", "--timeout", "120", "--container-user", "65532:65532", "--retired-receipt", str(receipt))
        self.assertEqual(0, result.returncode, result.stderr)
        events = self.events.read_text()
        self.assertIn("timeout:120\nuser:65532:65532\nmode:offline", events)
        self.assertNotIn("--timeout", events)
        self.assertEqual("retired\n", receipt.read_text())

    def test_offline_worker_requires_retirement_receipt_before_dispatch(self):
        result = self.run_worker("--offline")

        self.assertEqual(2, result.returncode)
        self.assertIn("require an explicit retirement receipt", result.stderr)
        self.assertFalse(self.events.exists())

    def test_separates_application_arguments_and_reports_after_success(self):
        result = self.run_worker()

        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertEqual("worker data\n", result.stdout)
        self.assertIn("next", result.stderr)
        self.assertIn("app:tool --network argument", self.events.read_text())

    def test_worker_failure_preserves_status_without_guidance(self):
        result = self.run_worker(WORKER_STATUS="17")

        self.assertEqual(17, result.returncode)
        self.assertNotIn("next", result.stderr)

    def test_suppressed_guidance_stays_suppressed(self):
        result = self.run_worker(NMRNET_SUPPRESS_NEXT_ACTIONS="1")

        self.assertEqual(0, result.returncode, msg=result.stderr)
        self.assertNotIn("next", result.stderr)

    def test_only_one_suppresses_guidance(self):
        self.assertNotIn("NMRNET_SUPPRESS_NEXT_ACTIONS", self.env)
        self.assertIn("next", self.run_worker().stderr)

        for value in ("", "0", "other"):
            with self.subTest(value=value):
                result = self.run_worker(NMRNET_SUPPRESS_NEXT_ACTIONS=value)

                self.assertEqual(0, result.returncode, msg=result.stderr)
                self.assertIn("next", result.stderr)


if __name__ == "__main__":
    unittest.main()
