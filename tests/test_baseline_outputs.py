"""Baseline consumers keep independent bytes from one selected preparation."""

from argparse import Namespace
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest

from make import baseline_outputs
from make.bootstrap.acquisition.tools.work import allocate_run, complete_run, latest_output, read_record


class BaselineOutputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.engine = 'unix:///test-engine.sock'

    def preparation(self, content):
        request = {'engine': self.engine, 'profile': 'worker-cpu', 'dependencies': []}
        run = allocate_run(self.root, 'baseline-prepare', request, 'baseline.json')
        payload = run / 'outputs/prepared'
        payload.mkdir(parents=True)
        (payload / 'provenance.json').write_text('{}')
        for element in ('H', 'C'):
            (payload / element).mkdir()
            for name in ('valid.lmdb', 'valid_dbid.pkl', 'dict.txt'):
                (payload / element / name).write_bytes(content)
        complete_run(self.root, run, {'receipt': 'outputs/prepared/provenance.json'}, 'success')
        selected, _facts = latest_output(self.root, 'baseline-prepare', self.engine, 'worker-cpu')
        return selected

    def consumer(self):
        return allocate_run(self.root, 'baseline-run',
                            {'engine': self.engine, 'dependencies': []}, 'baseline.json')

    def test_selected_preparation_is_copied_even_after_newer_output_exists(self):
        selected = self.preparation(b'original')
        self.preparation(b'newer')
        run = self.consumer()
        baseline_outputs.snapshot_preparation(self.root, selected, run)
        captured = run / 'inputs/prepared/H/valid.lmdb'
        original = selected.parent / 'outputs/prepared/H/valid.lmdb'
        self.assertEqual(b'original', captured.read_bytes())
        self.assertNotEqual(original.stat().st_ino, captured.stat().st_ino)
        original.write_bytes(b'changed')
        self.assertEqual(b'original', captured.read_bytes())
        request = read_record(run / 'inputs/request.json')
        self.assertEqual([], request['dependencies'])
        self.assertEqual(selected.parent.name, request['source_run'])

    def test_missing_selection_does_not_fall_back(self):
        selected = self.preparation(b'original')
        selected.parent.rename(self.root / 'removed')
        self.preparation(b'newer')
        run = self.consumer()
        with self.assertRaises(KeyError):
            baseline_outputs.snapshot_preparation(self.root, selected, run)
        self.assertFalse((run / 'inputs/prepared').exists())

    def test_linked_element_cannot_escape_snapshot(self):
        selected = self.preparation(b'original')
        element = selected.parent / 'outputs/prepared/H'
        moved = self.root / 'outside'
        element.rename(moved)
        element.symlink_to(moved, target_is_directory=True)
        run = self.consumer()
        with self.assertRaisesRegex(ValueError, 'without a symlink'):
            baseline_outputs.snapshot_preparation(self.root, selected, run)
        self.assertFalse((run / 'inputs/prepared/H').exists())

    def test_success_requires_domain_receipt_and_does_not_rewrite_it(self):
        args = Namespace(root=self.root, action='prepare', engine=self.engine,
                         revision='a' * 40, image='sha256:' + 'b' * 64,
                         run_id=None, label_atol=None, atol=None, rtol=None, input=[])
        run = baseline_outputs.begin(args)
        with self.assertRaises(FileNotFoundError):
            baseline_outputs.publish(self.root, run)
        self.assertTrue(run.exists())
        receipt = run / 'outputs/prepared/provenance.json'
        receipt.parent.mkdir()
        receipt.write_text('{"science": true}\n')
        baseline_outputs.publish(self.root, run)
        selected, facts = latest_output(self.root, 'baseline-prepare', self.engine, 'worker-cpu')
        self.assertEqual('success', facts['outcome'])
        self.assertEqual('{"science": true}\n', (selected.parent / facts['receipt']).read_text())

    def test_host_capture_failure_is_settled_without_dispatch(self):
        args = Namespace(root=self.root, action='prepare', engine=self.engine,
                         revision='a' * 40, image='sha256:' + 'b' * 64,
                         run_id=None, label_atol=None, atol=None, rtol=None, input=['missing'])
        with self.assertRaises(FileNotFoundError):
            baseline_outputs.begin(args)
        self.assertEqual([], list((self.root / 'tmp').glob('*.in-progress')))
        failed, = (self.root / 'tmp').glob('*.failed')
        self.assertEqual('failure', read_record(failed / 'baseline.json')['outcome'])

    def test_receipt_link_and_fifo_refuse_without_publishing(self):
        args = Namespace(root=self.root, action='prepare', engine=self.engine,
                         revision='a' * 40, image='sha256:' + 'b' * 64,
                         run_id=None, label_atol=None, atol=None, rtol=None, input=[])
        for kind in ('link', 'fifo'):
            with self.subTest(kind=kind):
                run = baseline_outputs.begin(args)
                receipt = run / 'outputs/prepared/provenance.json'
                receipt.parent.mkdir()
                if kind == 'link':
                    receipt.symlink_to(run / 'inputs/request.json')
                else:
                    os.mkfifo(receipt)
                result = subprocess.run(
                    [sys.executable, '-B', '-m', 'make.baseline_outputs',
                     '--root', str(self.root), 'publish', '--run', str(run)],
                    capture_output=True, text=True, timeout=3, check=False)
                self.assertEqual(2, result.returncode, result.stderr)
                self.assertIn('Cannot retain baseline workflow:', result.stderr)
                self.assertTrue(run.exists())

    def test_repeated_label_allocates_distinct_runs_and_captures_declared_bytes(self):
        self.preparation(b'prepared')
        source = self.root / 'tools'
        source.mkdir()
        (source / 'used.py').write_bytes(b'first')
        (source / 'used.py').chmod(0o640)
        (self.root / 'undeclared').write_bytes(b'not granted')
        args = Namespace(root=self.root, action='run', engine=self.engine,
                         revision='a' * 40, image='sha256:' + 'b' * 64,
                         run_id='same-label', label_atol='0', atol='0', rtol='0', input=['tools'])
        first = baseline_outputs.begin(args)
        (source / 'used.py').write_bytes(b'second')
        second = baseline_outputs.begin(args)
        self.assertNotEqual(first, second)
        for run, content in ((first, b'first'), (second, b'second')):
            captured = run / 'inputs/checkout/tools/used.py'
            self.assertEqual(content, captured.read_bytes())
            self.assertEqual(0o640, captured.stat().st_mode & 0o777)
            self.assertFalse((run / 'inputs/checkout/undeclared').exists())
            self.assertEqual('same-label', read_record(run / 'inputs/request.json')['run_id'])
            self.assertEqual(['tools'], read_record(run / 'inputs/request.json')['captured_inputs'])

    def test_publication_refuses_foreign_run_before_reading_it(self):
        foreign = self.root / 'outside' / '20261202-120000-000000_baseline-run.in-progress'
        with self.assertRaises(KeyError):
            baseline_outputs.publish(self.root, foreign)

    def test_publication_refuses_output_traversal(self):
        self.preparation(b'prepared')
        args = Namespace(root=self.root, action='run', engine=self.engine,
                         revision='a' * 40, image='sha256:' + 'b' * 64,
                         run_id='../elsewhere', label_atol='0', atol='0', rtol='0', input=[])
        run = baseline_outputs.begin(args)
        with self.assertRaisesRegex(ValueError, 'one output directory'):
            baseline_outputs.publish(self.root, run)
