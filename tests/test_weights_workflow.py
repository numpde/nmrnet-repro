"""Archive execution records require the acquisition owner's settlement proof."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class WeightsWorkflowTests(unittest.TestCase):
    def test_download_records_follow_settlement_and_keep_resumable_bytes(self):
        cases = ((0, 'retired\n', 0, 'success'), (7, 'retired\n', 7, 'failure'),
                 (129, 'retired\n', 129, 'failure'), (0, 'invalid\n', 2, None), (0, '', 2, None), (7, '', 7, None))
        source = Path(__file__).resolve().parents[1]
        for status, receipt, expected_status, outcome in cases:
            with self.subTest(status=status, receipt=receipt), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                shutil.copytree(source / 'make/bootstrap', root / 'make/bootstrap')
                (root / 'tools').mkdir()
                (root / 'artifacts').mkdir()
                for name in ('container.sh', 'docker_client.sh', 'operator_guidance.sh',
                             'artifacts.py', 'container_guard.py', 'acquisition_interface.sh'):
                    shutil.copyfile(source / 'tools' / name, root / 'tools' / name)
                shutil.copyfile(source / 'artifacts/release.json', root / 'artifacts/release.json')
                (root / 'tools/git_metadata.sh').write_text(
                    'repository_git() { printf "%s\\n" ' + 'a' * 40 + '; }\n')
                # The fake acquisition owner models verified bytes and its own
                # retirement receipt. The real caller/native join remain under test.
                (root / 'tools/acquisition_run.sh').write_text('''set -eu
[[ $1 == --retired-receipt && $3 == --image && $5 == -- ]] || exit 97
printf 'retained partial' > "$FIXTURE_ROOT/data/archives/weight.zip.part"
if [[ $FIXTURE_STATUS == 0 ]]; then
    printf 'verified archive fixture' > "$FIXTURE_ROOT/data/archives/weight.zip"
fi
if [[ -n $FIXTURE_RECEIPT ]]; then printf '%s' "$FIXTURE_RECEIPT" > "$2"; fi
printf 'archive owner output\n'
exit "$FIXTURE_STATUS"
''')
                env = os.environ | {
                    'NMRNET_ARCHIVE_INPUT': 'weight.zip',
                    'NMRNET_NETWORK_INTERFACE_INPUT': 'lo',
                    'NMRNET_NETWORK_INTERFACE_INPUT_ORIGIN': 'command line',
                    'NMRNET_DOCKER_CONTEXT_INPUT': 'fixture',
                    'NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN': 'command line',
                    'NMRNET_DOCKER_ENDPOINT_INPUT': 'unix:///fixture.sock',
                    'FIXTURE_ROOT': str(root), 'FIXTURE_STATUS': str(status),
                    'FIXTURE_RECEIPT': receipt,
                }
                result = subprocess.run(['bash', str(root / 'tools/container.sh'), 'download'],
                                        env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(expected_status, result.returncode, result.stderr)
                runs = list((root / 'tmp').glob('*_weights-download*'))
                self.assertEqual(1, len(runs))
                run = runs[0]
                self.assertEqual(b'retained partial', (root / 'data/archives/weight.zip.part').read_bytes())
                self.assertEqual(b'archive owner output\n', (run / 'logs/artifacts.log').read_bytes())
                self.assertEqual(0o600, (run / 'logs/artifacts.log').stat().st_mode & 0o777)
                self.assertEqual((source / 'tools/artifacts.py').read_bytes(),
                                 (run / 'inputs/tools/artifacts.py').read_bytes())
                if outcome is None:
                    self.assertTrue(run.name.endswith('.in-progress'))
                    self.assertFalse((run / 'result.json').exists())
                else:
                    self.assertEqual(outcome, json.loads((run / 'result.json').read_text())['outcome'])
                if outcome == 'success':
                    self.assertIn(str(run / 'logs/artifacts.log'), result.stderr)
                self.assertFalse((root / '.work').exists())
