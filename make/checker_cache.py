"""Retain checker dependency outputs and snapshot their native-owned bytes."""

import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import sys

from make.bootstrap.acquisition.tools.work import (
    allocate_run, complete_run, latest_output, read_record, run_lock,
    run_snapshot, write_record,
)


def copy_dependencies(source, target):
    metadata = source.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid():
        raise ValueError(f'Cannot capture checker dependencies: {source=} is not an operator-owned directory')
    target.mkdir(mode=0o700)
    for path in source.iterdir():
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as incoming:
            metadata = os.fstat(incoming.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
                raise ValueError(f'Cannot capture checker dependencies: {path=} is not an operator-owned regular file')
            with (target / path.name).open('xb') as outgoing:
                os.fchmod(outgoing.fileno(), stat.S_IMODE(metadata.st_mode))
                shutil.copyfileobj(incoming, outgoing)


def resume_payload(root, engine, name):
    pending = ''
    with run_lock(root) as parent:
        entries, _protected = run_snapshot(parent)
        directory, previous, facts, _completed = entries[name]
        if (previous['operation'], previous['profile'], previous['engine'], previous['output']) != ('prepare', 'checker-dependencies', engine, 'dependencies.json'):
            raise ValueError('Cannot resume checker dependencies: select a retained checker preparation on this engine')
        if facts is None or facts['outcome'] != 'success':
            receipt = directory / 'inputs/acquisition-retired'
            descriptor = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode) or stream.read(9) != b'retired\n':
                    raise ValueError('Cannot resume checker dependencies: original acquisition retirement is unconfirmed')
        source = directory / 'outputs'
        if not (source / 'dependencies').exists():
            if facts is not None and facts['outcome'] == 'success':
                raise ValueError('Cannot reuse checker dependencies: successful output payload is missing')
            candidates = [path for path in source.iterdir() if re.fullmatch(r'\.dependencies\.pending-[A-Za-z0-9_]+', path.name)]
            if len(candidates) != 1:
                raise ValueError('Cannot resume checker dependencies: select a run with one retained pending dependency directory')
            pending = candidates[0].name
    return source, pending


def begin(root, engine, revision, wheelhouse, resume):
    if re.fullmatch(r'[0-9a-f]{40}', revision) is None:
        raise ValueError('Cannot begin checker preparation: revision must be the captured 40-digit Git commit ID')
    request = {'engine': engine, 'revision': revision, 'wheelhouse': wheelhouse,
               'profile': 'checker-dependencies', 'dependencies': []}
    source, pending = (None, '') if resume is None else resume_payload(root, engine, resume)
    run = allocate_run(root, 'prepare', request, 'dependencies.json')
    try:
        (run / 'outputs').mkdir(mode=0o700)
        if source is not None:
            with run_lock(root) as parent:
                entries, _protected = run_snapshot(parent)
                # A vanished selection is an error, never a fallback to another run.
                entries[source.parent.name]
                request['source_run'] = source.parent.name
                write_record(run / 'inputs/request.json', request | {'operation': 'prepare', 'output': 'dependencies.json'})
                leaf = pending or 'dependencies'
                target = run / 'outputs' / (pending or '.dependencies.pending-reuse')
                copy_dependencies(source / leaf, target)
                if not pending:
                    # This copy is unqualified for the new declaration. The native
                    # resume verifier must check every byte and issue a new receipt.
                    (target / '.complete').unlink()
                pending = target.name
    except Exception:
        complete_run(root, run, {'phase': 'dependency capture'}, 'failure')
        raise
    return run, pending


def snapshot(root, selected, run):
    with run_lock(root) as parent:
        entries, _protected = run_snapshot(parent)
        directory, request, facts, _completed = entries[selected.parent.name]
        consumer = read_record(run / 'inputs/request.json')
        if selected != directory / request['output'] or facts is None or facts['outcome'] != 'success':
            raise ValueError('Cannot capture checker dependencies: the selected successful output is no longer retained')
        if (request['operation'], request['profile'], request['engine']) != ('prepare', 'checker-dependencies', consumer['engine']):
            raise ValueError('Cannot capture checker dependencies: the selected output belongs to another preparation or engine')
        consumer['source_run'] = directory.name
        write_record(run / 'inputs/request.json', consumer)
        target = run / 'inputs/dependencies'
        copy_dependencies(directory / 'outputs/dependencies', target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    commands = parser.add_subparsers(dest='action', required=True)
    selection = commands.add_parser('select')
    selection.add_argument('--engine', required=True)
    creation = commands.add_parser('begin')
    for name in ('engine', 'revision', 'wheelhouse'):
        creation.add_argument('--' + name, required=True)
    creation.add_argument('--resume')
    resumption = commands.add_parser('resume')
    resumption.add_argument('--engine', required=True)
    resumption.add_argument('--name', required=True)
    capture = commands.add_parser('snapshot')
    capture.add_argument('--selected', type=Path, required=True)
    capture.add_argument('--run', type=Path, required=True)
    for name in ('publish', 'checked'):
        completion = commands.add_parser(name)
        completion.add_argument('--run', type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if args.action == 'select':
        path, _facts = latest_output(root, 'prepare', args.engine, 'checker-dependencies')
        print(path)
    elif args.action == 'begin':
        run, pending = begin(root, args.engine, args.revision, args.wheelhouse, args.resume)
        print(run)
        print(pending)
    elif args.action == 'resume':
        _source, pending = resume_payload(root, args.engine, args.name)
        print(pending or '.dependencies.pending-reuse')
    elif args.action == 'snapshot':
        print(snapshot(root, args.selected, args.run))
    elif args.action == 'publish':
        read_record(args.run / 'outputs/dependencies/.complete')
        complete_run(root, args.run, {}, 'success')
    else:
        complete_run(root, args.run, {}, 'success')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, LookupError) as error:
        print(f'Cannot prepare checker cache: {error}', file=sys.stderr)
        raise SystemExit(2) from None
