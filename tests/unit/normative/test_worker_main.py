"""Runner composition preserves fixed role policy and scientific startup facts."""

from provider_core.container_guard import require_container

require_container()

import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from nmrnet_provider import worker_main

COMMON = [
    "--socket",
    "/runtime/runner.sock",
    "--scratch",
    "/tmp/operations",
    "--startup-seconds",
    "1",
    "--terminate-seconds",
    "1",
    "--kill-seconds",
    "1",
    "--cleanup-seconds",
    "1",
]

SOURCE_COMMON = [*COMMON, "--operation-seconds", "10"]


class RuntimeLoggingTests(unittest.TestCase):
    def test_owned_verbosity_dependency_warning_and_stream_identity(self):
        script = """
import logging, os, subprocess, sys
from nmrnet_provider.runtime_logging import configure_logging
original = sys.stdout
configure_logging(os.environ.get("NMRNET_LOG_LEVEL"))
assert sys.stdout is original
assert len(logging.getLogger().handlers) == 1
logging.getLogger('nmrnet_provider.worker_main').info('owned-info')
logging.getLogger('nmrnet_inference.prediction_contribution').debug('owned-debug')
logging.getLogger('provider_core.runner').info('runner-info')
logging.getLogger('dependency').setLevel(logging.DEBUG)
logging.getLogger('dependency').info('dependency-info')
logging.getLogger('dependency').debug('dependency-debug')
logging.getLogger('dependency').warning('dependency-warning')
child = subprocess.run(
    [sys.executable, "-B", "-c",
     "import logging,os; "
     "from nmrnet_provider.runtime_logging import configure_logging; "
     "configure_logging(os.environ.get('NMRNET_LOG_LEVEL')); "
     "logging.getLogger('nmrnet_provider.native_child').info('inherited-info'); "
     "logging.getLogger('nmrnet_provider.native_child').debug('inherited-debug')"],
    capture_output=True, text=True, check=True,
)
sys.stderr.write(child.stderr)
"""

        for level in (None, "INFO", "DEBUG", "WARNING"):
            with self.subTest(level=level):
                environment = dict(os.environ)

                if level is None:
                    environment = {key: value for (key, value) in environment.items() if key != "NMRNET_LOG_LEVEL"}
                else:
                    environment["NMRNET_LOG_LEVEL"] = level

                result = subprocess.run(
                    [sys.executable, "-B", "-c", script],
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )

                self.assertEqual(0, result.returncode, msg=result.stderr)
                self.assertEqual("", result.stdout)
                self.assertEqual(result.stderr.count("owned-info"), int(level != "WARNING"))
                self.assertEqual(result.stderr.count("owned-debug"), int(level == "DEBUG"))
                self.assertEqual(result.stderr.count("runner-info"), int(level != "WARNING"))
                self.assertEqual(int(level != "WARNING"), result.stderr.count("inherited-info"))
                self.assertEqual(int(level == "DEBUG"), result.stderr.count("inherited-debug"))
                self.assertNotIn("dependency-info", result.stderr)
                self.assertNotIn("dependency-debug", result.stderr)
                self.assertEqual(1, result.stderr.count("dependency-warning"))

    def test_invalid_verbosity_refuses_before_installing_a_handler(self):
        script = """
import logging, sys
from nmrnet_provider.runtime_logging import configure_logging
try:
    configure_logging(sys.argv[1])
except ValueError:
    assert not logging.getLogger().handlers
else:
    raise AssertionError('Invalid verbosity admitted')
"""

        for level in ("", "TRACE"):
            with self.subTest(level=level):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", script, level],
                    capture_output=True,
                    timeout=5,
                    check=False
                )

                self.assertEqual(0, result.returncode, msg=result.stderr)
                self.assertEqual((result.stdout, result.stderr), (b"", b""))


class RunnerCompositionTests(unittest.TestCase):
    def test_reader_supplies_one_fixed_isolated_child_command(self):
        with patch.object(worker_main, "supervise") as supervise:
            worker_main.main(["reader", *SOURCE_COMMON])

        (arguments,) = supervise.call_args.args
        split = arguments.index("--")

        self.assertEqual(
            arguments[split + 1 :],
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "provider_core.process_worker",
            ],
        )

        self.assertEqual("10.0", arguments[arguments.index("--operation-seconds") + 1])
        self.assertEqual("reader", arguments[arguments.index("--role") + 1])

    def test_generator_uses_the_same_sdk_worker_with_a_bounded_source_lifetime(self):
        with patch.object(worker_main, "supervise") as supervise:
            worker_main.main(["smiles", *SOURCE_COMMON])

        (arguments,) = supervise.call_args.args

        self.assertEqual(
            arguments[arguments.index("--") + 1 :],
            [sys.executable, "-I", "-B", "-m", "provider_core.process_worker"]
        )

        self.assertEqual("10.0", arguments[arguments.index("--operation-seconds") + 1])
        self.assertNotIn("--owner-session-lifetime", arguments)

    def test_prediction_uses_the_sdk_process_worker_child(self):
        with patch.object(worker_main, "supervise") as supervise:
            worker_main.main(["prediction", *COMMON])

        (arguments,) = supervise.call_args.args
        split = arguments.index("--")

        self.assertEqual(
            arguments[split + 1 :],
            [sys.executable, "-I", "-B", "-m", "provider_core.process_worker"],
        )

        self.assertEqual("prediction", arguments[arguments.index("--role") + 1])
        self.assertIn("--owner-session-lifetime", arguments[:split])
        self.assertNotIn("--operation-seconds", arguments[:split])
