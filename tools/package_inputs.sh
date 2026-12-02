#!/usr/bin/env bash
# Capture committed execution, editable dependency intent and reviewed payloads.
# The common run owner retains these inputs beyond native client retirement.
source "$repository_root/tools/git_inputs.sh"

package_capture_inputs() {
    local action=$1 destination=$2 profile=$3 parent_head name live_mode captured_mode
    local -a dependency_inputs
    case "$profile" in
        inference) dependency_inputs=(inference.in build.in unicore-source.json) ;;
        preparation) dependency_inputs=(preparation.in) ;;
        *) git_input_failure 'package dependency intent' 'unknown package profile.'; return 2 ;;
    esac
    if [[ $action == stage ]]; then dependency_inputs+=("$profile.lock"); fi
    local -a execution=(tools/container_guard.py tools/package_lock.py)
    if [[ $action == stage ]]; then
        execution=(containers/packages/Dockerfile.lock containers/packages/Dockerfile.lock.dockerignore "${execution[@]}")
    fi
    parent_head=$4
    [[ "$parent_head" =~ ^[0-9a-f]{40}$ ]] \
        || { git_input_failure 'package execution inputs' 'parent HEAD is not a full commit ID.'; return 2; }
    mkdir -- "$destination/context" "$destination/requirements"
    copy_git_blobs 'package execution inputs' "$repository_root" "$parent_head" \
        "$destination/context" "$destination/execution" "${execution[@]}"
    cmp -s -- "$destination/execution.paths" <(printf '%s\n' "${execution[@]}") \
        || { git_input_failure 'package execution inputs' 'committed inventory differs from the selected execution inputs.'; return 2; }

    # Admission is per invocation, not a transaction with editors across intent
    # files. Recheck physical paths while copying; earlier CLI checks cannot
    # authorize a later replacement. The worker hashes these copied bytes.
    for name in "${dependency_inputs[@]}"; do
        [[ -d "$repository_root/requirements" && ! -L "$repository_root/requirements" ]] \
            || { git_input_failure 'package dependency intent' 'requirements is missing or linked.'; return 2; }
        [[ -f "$repository_root/requirements/$name" && ! -L "$repository_root/requirements/$name" ]] \
            || { git_input_failure 'package dependency intent' "input $name is missing, linked or special."; return 2; }
        cp --preserve=mode --no-dereference -- "$repository_root/requirements/$name" "$destination/requirements/$name"
        [[ -d "$repository_root/requirements" && ! -L "$repository_root/requirements" \
           && -f "$destination/requirements/$name" && ! -L "$destination/requirements/$name" \
           && -f "$repository_root/requirements/$name" && ! -L "$repository_root/requirements/$name" ]] \
            || { git_input_failure 'package dependency intent' "input $name changed to a linked or special path while copying."; return 2; }
        live_mode=$(stat -c '%a' -- "$repository_root/requirements/$name")
        captured_mode=$(stat -c '%a' -- "$destination/requirements/$name")
        if ! cmp -s -- "$repository_root/requirements/$name" "$destination/requirements/$name" \
            || [[ "$live_mode" != "$captured_mode" ]]; then
            git_input_failure 'package dependency intent' "input $name bytes or mode changed while copying."
            return 2
        fi
    done
}

package_capture_stage() {
    python3 -B - "$repository_root" "$@" <<'PY' || return 2
import os
from pathlib import Path
import shutil
import stat
import sys

root, destination = map(Path, sys.argv[1:3])
profile, name, engine = sys.argv[3:]
sys.path.insert(0, str(root / 'make/bootstrap/acquisition/tools'))
import work

with work.run_lock(root) as parent:
    entries, _protected = work.run_snapshot(parent)
    if name not in entries:
        raise ValueError(f'Cannot apply package stage {name=}: no retained run has that name')
    directory, request, facts, _completed = entries[name]
    if (request['operation'], request['profile'], request['engine']) != ('lock', profile, engine) or facts is None or facts['outcome'] != 'success':
        raise ValueError(f'Cannot apply package stage {name=}: select a successful lock run for {profile=} on {engine=}')
    payload = directory / 'inputs/stage'
    metadata = payload.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
        raise ValueError(f'Cannot apply package stage {name=}: its payload must be an operator-owned directory')
    work.read_image_id(payload / 'image-id')
    target = destination / 'stage'
    target.mkdir(mode=0o700)
    report = 'advisories.json' if profile == 'inference' else 'preparation-advisories.json'
    for leaf in ('image-id', profile + '.lock', report):
        descriptor = os.open(payload / leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as source, (target / leaf).open('xb') as output:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
                raise ValueError(f'Cannot apply package stage {name=}: {leaf=} must be an operator-owned regular file')
            shutil.copyfileobj(source, output)
PY
}

package_publish_stage() {
    python3 -B - "$repository_root" "$@" <<'PY'
import os
from pathlib import Path
import stat
import sys

root, directory = map(Path, sys.argv[1:3])
profile = sys.argv[3]
sys.path.insert(0, str(root / 'make/bootstrap/acquisition/tools'))
import work

payload = directory / 'inputs/stage'
work.read_image_id(payload / 'image-id')
report = 'advisories.json' if profile == 'inference' else 'preparation-advisories.json'
for leaf in (profile + '.lock', report):
    metadata = (payload / leaf).lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
        raise ValueError(f'Cannot publish package stage: {leaf=} must be an operator-owned regular producer output')
work.complete_run(root, directory, {'stage': 'inputs/stage'}, 'success')
PY
}

package_publish_apply() {
    python3 -B - "$repository_root" "$@" <<'PY'
from pathlib import Path
import sys

root, directory = map(Path, sys.argv[1:3])
sys.path.insert(0, str(root / 'make/bootstrap/acquisition/tools'))
import work

work.complete_run(root, directory, {'stage': sys.argv[3]}, 'success')
PY
}
