#!/usr/bin/env bash
# Debian closure semantics stay in the checker; shared operations own capture,
# exact output selection, acquisition, worker lifetime and terminal publication.
set -euo pipefail
umask 077
[[ $# == 5 ]] || { printf '%s\n' 'Usage: checker.sh ROOT ENDPOINT {download|check} ROUTE RESUME_STAGE' >&2; exit 2; }
root=$1 endpoint=$2 action=$3 route=$4 resume=$5
tools=${HUB_RELEASE_ROOT:?Run through make}/tools
case $action in download|check) ;; *) exit 2 ;; esac
[[ $action == download || -z $resume ]] || { printf '%s\n' 'RESUME_STAGE belongs only to checker acquisition.' >&2; exit 2; }
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$tools/container_operation.sh"
record_operation=prepare
if [[ $action == check ]]; then record_operation=check; fi
operation_begin "$root" "$record_operation" checker-dependencies dependencies.json
run=$operation_record_run
operation_call --controller 'capture checker declaration and recipe' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash \
    python3 -I -S -B "$HUB_RELEASE_ROOT/hub/image_build.py" source "$root" "$run"
checkout=$run/inputs/repository
operation_call 'read declared checker interpreter' 30 stdio python3 -I -S -B -c \
    'import json,sys; print(json.load(open(sys.argv[1]))["base"])' \
    "$checkout/requirements/checker-dependencies.json" > "$run/inputs/base.txt"
read -r base < "$run/inputs/base.txt"
operation_call 'select acquired checker interpreter' 30 stdio python3 -I -S -B \
    "$HUB_RELEASE_ROOT/hub/image_build.py" acquired-image "$root" "$endpoint" "$base" > "$run/inputs/base.id"
read -r image < "$run/inputs/base.id"
operation_host_identity "$run/inputs/hub" "$image" /usr/local/bin/python "$(id -u)" "$(id -g)"
mkdir "$run/outputs"
if [[ -n $resume ]]; then
    operation_call 'copy explicit retired checker preparation' 30 stdio python3 -I -S -B \
        "$HUB_RELEASE_ROOT/hub/image_build.py" snapshot-run "$root" "$run" "$resume" prepare checker-dependencies "$endpoint" \
        logs/acquisition.retired outputs/dependencies dependencies --all-files
elif [[ $action == check ]]; then
    operation_call 'copy selected checker dependencies' 30 stdio python3 -I -S -B \
        "$HUB_RELEASE_ROOT/hub/image_build.py" snapshot "$root" "$run" prepare checker-dependencies "$endpoint" \
        outputs/dependencies dependencies --all-files
fi
grants=(--read-only --cap-drop ALL --security-opt no-new-privileges --cpus 2 --memory 512m --pids-limit 64
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m --env PYTHONDONTWRITEBYTECODE=1
    --env NMR_PROVIDER_TOOLS_IN_CONTAINER=1 --env PYTHONPATH=/workspace:/bootstrap --workdir /workspace
    --mount "type=bind,src=$checkout,dst=/workspace,readonly"
    --mount "type=bind,src=$run/inputs/hub/acquisition_tool,dst=/bootstrap/acquisition_tool,readonly" --entrypoint python)
if [[ $action == download ]]; then
    if [[ -d $run/inputs/dependencies ]]; then
        # Copied bytes are independently owned by this run; the original is
        # provenance, not a permanent cleanup dependency.
        operation_call 'place retained checker partials' 30 stdio mv -- "$run/inputs/dependencies" "$run/outputs/dependencies"
    fi
    grants+=(--mount "type=bind,src=$run/outputs,dst=/output")
    operation_call --controller --acquisition-receipt "$run/logs/acquisition.retired" \
        'acquire declared checker dependencies' untimed stdio bash "$tools/acquire.sh" "$endpoint" "$image" "$route" \
        --retired-receipt "$run/logs/acquisition.retired" "${grants[@]}" -- \
        -B -m tools.checker download --declaration /workspace/requirements/checker-dependencies.json \
        --directory /output/dependencies --base "$base" > "$run/logs/acquisition.log" 2>&1
else
    operation_run untimed --pull never --network none --user "$operation_host_uid:$operation_host_gid" "${grants[@]}" \
        --mount "type=bind,src=$run/inputs/dependencies,dst=/dependencies,readonly" "$image" \
        -B -m tools.checker check --declaration /workspace/requirements/checker-dependencies.json --directory /dependencies --base "$base"
fi
