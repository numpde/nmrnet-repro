"""Invalid runner profiles fail before child creation or scientific dispatch."""

from tools.container_guard import require_container

require_container()

import unittest
from unittest.mock import patch

from tests.unit.normative.test_worker_main import COMMON

from nmrnet_provider import worker_main


class RunnerProfileRefusalTests(unittest.TestCase):
    def test_invalid_budget_and_wrong_role_settings_refuse_before_supervision(self):
        for arguments in (
            ["reader", *COMMON, "--io-seconds", "2", "--operation-seconds", "nan"],
            ["reader", *COMMON, "--io-seconds", "2", "--io-seconds", "0"],
            ["reader", *COMMON, "--io-seconds", "2", "--seed", "1"],
            ["smiles", *COMMON, "--io-seconds", "2"],
            ["reader", *COMMON],
            ["prediction", *COMMON, "--io-seconds", "2"],
        ):
            with self.subTest(arguments=arguments), patch.object(worker_main, "supervise") as supervise:
                with self.assertRaises((SystemExit, ValueError)):
                    worker_main.main(arguments)
                supervise.assert_not_called()
