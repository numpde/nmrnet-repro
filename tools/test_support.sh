#!/usr/bin/env bash
# Acquire the installed SDK release's source fakes for real consumer witnesses.
set -euo pipefail
[[ $# == 4 ]] || { printf '%s\n' 'Usage: test_support.sh ROOT ENDPOINT POOL ROUTE' >&2; exit 2; }
root=$1 endpoint=$2 route=$4
pool=$(realpath -e -- "$3")
tools=${HUB_RELEASE_ROOT:?Run through make}/tools
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$tools/container_operation.sh"
operation_begin "$root" test-support-acquire provider-core result.json
run=$operation_record_run
operation_call --controller 'capture SDK witness declaration' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash python3 -I -S -B "$HUB_RELEASE_ROOT/hub/image_build.py" source "$root" "$run"
operation_call 'select installed protocol-test image' 30 stdio python3 -I -S -B \
    "$HUB_RELEASE_ROOT/hub/image_build.py" selected-image "$root" checker "$endpoint" > "$run/inputs/image.id"
read -r image < "$run/inputs/image.id"
operation_call --controller --acquisition-receipt "$run/logs/acquisition.retired" \
    'acquire exact SDK protocol witnesses' untimed stdio bash "$tools/acquire.sh" "$endpoint" "$image" "$route" \
    --retired-receipt "$run/logs/acquisition.retired" --read-only --cap-drop ALL --security-opt no-new-privileges \
    --cpus 2 --memory 512m --pids-limit 64 --tmpfs /tmp:rw,nosuid,nodev,size=64m \
    --env NMR_PROVIDER_TOOLS_IN_CONTAINER=1 --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/workspace:/bootstrap \
    --mount "type=bind,src=$run/inputs/repository,dst=/workspace,readonly" \
    --mount "type=bind,src=$run/inputs/hub/acquisition_tool,dst=/bootstrap/acquisition_tool,readonly" \
    --mount "type=bind,src=$pool,dst=/wheelhouse" --entrypoint python -- \
    -B -m tools.provider_consumer_tests acquire-support --release /workspace/requirements/provider-core-release.json --pool /wheelhouse \
    > "$run/logs/acquisition.log" 2>&1
