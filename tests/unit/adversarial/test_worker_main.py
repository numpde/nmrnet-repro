"""Invalid runner profiles fail before child creation or scientific dispatch."""

from provider_core.container_guard import require_container

require_container()

import unittest
from unittest.mock import patch

from tests.unit.normative.test_worker_main import COMMON, SOURCE_COMMON

from nmrnet_provider import worker_main


class RunnerProfileRefusalTests(unittest.TestCase):
    def test_invalid_budget_and_wrong_role_settings_refuse_before_supervision(self):
        for arguments in (
            ["reader", *COMMON, "--operation-seconds", "nan"],
            ["reader", *COMMON, "--operation-seconds", "0"],
            ["reader", *SOURCE_COMMON, "--seed", "1"],
            ["smiles", *COMMON],
            ["reader", *COMMON],
            ["prediction", *COMMON, "--io-seconds", "2"],
            ["prediction", *SOURCE_COMMON],
        ):
            with self.subTest(arguments=arguments), patch.object(worker_main, "supervise") as supervise:
                with self.assertRaises((SystemExit, ValueError)):
                    worker_main.main(arguments)

                supervise.assert_not_called()
