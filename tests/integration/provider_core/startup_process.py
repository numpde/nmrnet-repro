"""Run the actual foreground CLI with only a deterministic native model loader."""

import sys
from pathlib import Path
from unittest.mock import patch

from tests.integration.nmrnet.prediction_process_worker import open_fixture_prediction

from nmrnet_provider import process
from nmrnet_provider.runtime_logging import configure_logging

if __name__ == "__main__":
    root = Path(sys.argv[1])
    runners = []

    def fixture_prediction(_config, *, declaration_sha256, reporting):
        if len(declaration_sha256) != 64:
            raise AssertionError("Foreground skipped declaration admission")

        (call, runner) = open_fixture_prediction(root)

        runners.append(runner)

        return call

    try:
        reporting = configure_logging(None)

        with patch.object(process, "open_prediction", side_effect=fixture_prediction):
            status = process.main(sys.argv[2:], reporting=reporting)
    finally:
        for runner in runners:
            runner.close()

    raise SystemExit(status)
