"""Capture baseline inputs and publish workflow records beside scientific receipts."""

import argparse
import os
from pathlib import Path
import shutil
import stat
import sys

from make.bootstrap.acquisition.tools.work import (
    allocate_run, complete_run, latest_output, read_record, run_lock,
    run_snapshot, write_record,
)


def copy_regular(source, target):
    """Copy captured bytes without following links or opening special files."""
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as incoming:
        metadata = os.fstat(incoming.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f'Cannot capture baseline input: {source=} is not a regular file')
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as outgoing:
            os.fchmod(outgoing.fileno(), stat.S_IMODE(metadata.st_mode))
            shutil.copyfileobj(incoming, outgoing)


def require_directory(path):
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError(f'Cannot capture baseline input: {path=} is not a directory without a symlink')


def copy_input(root, name, destination):
    relative = Path(name)
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError(f'Cannot capture baseline input outside the checkout: {name=}')
    parent = root
    for part in relative.parts[:-1]:
        parent /= part
        require_directory(parent)
    source = root / relative
    if source.is_dir() and not source.is_symlink():
        for child in source.iterdir():
            copy_input(root, str(relative / child.name), destination)
    else:
        copy_regular(source, destination / relative)


def snapshot_preparation(root, selected, run):
    """Hold the cleanup lock until the selected preparation is independently copied."""
    with run_lock(root) as parent:
        entries, _protected = run_snapshot(parent)
        directory, request, facts, _completed = entries[selected.parent.name]
        consumer = read_record(run / 'inputs/request.json')
        if (selected != directory / request['output'] or facts is None
                or facts['outcome'] != 'success'
                or (request['operation'], request['profile'], request['engine'])
                != ('baseline-prepare', 'worker-cpu', consumer['engine'])):
            raise ValueError('Cannot capture baseline preparation: the selected successful output is no longer available in this scope')
        source = directory / 'outputs/prepared'
        require_directory(directory / 'outputs')
        require_directory(source)
        target = run / 'inputs/prepared'
        copy_regular(source / 'provenance.json', target / 'provenance.json')
        for element in ('H', 'C'):
            require_directory(source / element)
            for name in ('valid.lmdb', 'valid_dbid.pkl', 'dict.txt'):
                copy_regular(source / element / name, target / element / name)
        write_record(run / 'inputs/request.json', consumer | {'source_run': directory.name})


def begin(args):
    selected = None
    if args.action != 'prepare':
        selected, _facts = latest_output(args.root, 'baseline-prepare', args.engine, 'worker-cpu')
    request = {'engine': args.engine, 'profile': 'worker-cpu',
               'revision': args.revision, 'image': args.image, 'dependencies': [],
               'action': args.action, 'run_id': args.run_id,
               'captured_inputs': args.input,
               'label_atol': args.label_atol, 'atol': args.atol, 'rtol': args.rtol}
    run = allocate_run(args.root, 'baseline-' + args.action, request, 'baseline.json')
    try:
        (run / 'outputs').mkdir()
        for name in args.input:
            copy_input(args.root, name, run / 'inputs/checkout')
        if selected is not None:
            snapshot_preparation(args.root, selected, run)
    except (OSError, ValueError, LookupError):
        # No scientific worker has been invoked. Failed host capture is settled,
        # so retain its partial inputs without blocking unrelated image retirement.
        complete_run(args.root, run, {'phase': 'input-capture'}, 'failure')
        raise
    return run


def publish(root, run):
    with run_lock(root) as parent:
        entries, _protected = run_snapshot(parent)
        directory, request, _facts, _completed = entries[run.name]
        if directory != run or not run.name.endswith('.in-progress'):
            raise ValueError('Cannot publish baseline: select this checkout\'s unfinished run')
    action = request['action']
    facts = {'action': action, 'image': request['image']}
    if action in ('prepare', 'run'):
        if action == 'run' and Path(request['run_id']).name != request['run_id']:
            raise ValueError('Cannot publish baseline: RUN_ID must name one output directory')
        receipt = (Path('outputs/prepared/provenance.json') if action == 'prepare'
                   else Path('outputs') / request['run_id'] / 'complete.json')
        require_directory(run / 'outputs')
        require_directory((run / receipt).parent)
        # Scientific validation belongs to the executed producer. This only
        # requires its actual completion receipt before publishing workflow success.
        descriptor = os.open(run / receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Cannot publish baseline success without its scientific completion receipt')
        facts['receipt'] = str(receipt)
    complete_run(root, run, facts, 'success')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    creation = commands.add_parser('begin')
    creation.add_argument('--action', choices=('prepare', 'run', 'parity', 'model-parity', 'state-parity'), required=True)
    for name in ('engine', 'revision', 'image'):
        creation.add_argument('--' + name, required=True)
    for name in ('run-id', 'label-atol', 'atol', 'rtol'):
        creation.add_argument('--' + name)
    creation.add_argument('--input', action='append', default=[])
    completion = commands.add_parser('publish')
    completion.add_argument('--run', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'begin':
        print(begin(args))
    else:
        publish(args.root, args.run)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, LookupError) as error:
        print(f'Cannot retain baseline workflow: {error}', file=sys.stderr)
        raise SystemExit(2) from None
