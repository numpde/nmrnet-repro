#!/usr/bin/env bash
# The pinned scientific source/backend recipe consumes the shared complete build
# environment and emits a reviewed exact wheel pin; it never resolves packages.
set -euo pipefail
umask 077
[[ $# == 4 ]] || { printf '%s\n' 'Usage: unicore_prepare.sh ROOT ENDPOINT POOL ROUTE' >&2; exit 2; }
root=$1 endpoint=$2 pool=$3 route=$4
tools=${HUB_RELEASE_ROOT:?Run through make}/tools
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$tools/container_operation.sh"
source "$tools/image_build.sh"
operation_begin --exclusive "$root" unicore-prepare unicore result.json
run=$operation_record_run
operation_call --controller 'capture scientific source recipe' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash python3 -I -S -B "$HUB_RELEASE_ROOT/hub/image_build.py" source "$root" "$run"
checkout=$run/inputs/repository
operation_call 'render backend interpreter declaration' 30 stdio "${engine[@]}" compose --project-directory "$checkout" \
    --env-file /dev/null -f "$checkout/compose/images.yaml" config --no-path-resolution --format json > "$run/inputs/profiles.json"
operation_call 'read backend interpreter' 30 stdio python3 -I -S -B -c \
    'import json,sys; print(json.load(open(sys.argv[1]))["x-build-targets"]["worker-cpu"]["x-package"]["base"])' \
    "$run/inputs/profiles.json" > "$run/inputs/backend-base.txt"
read -r base < "$run/inputs/backend-base.txt"
package_capture check "$root" "$pool" --project requirements/build.pyproject.toml \
    --lock requirements/build.wheelhouse.lock --base "$base"
pool=$package_pool
image_environment unicore-backend
read -r image < "$run/inputs/image.id"
mkdir "$run/outputs"
grants=(--read-only --cap-drop ALL --security-opt no-new-privileges --cpus 2 --memory 3g --pids-limit 128
    --tmpfs /tmp:rw,nosuid,nodev,exec,size=2g --env PYTHONDONTWRITEBYTECODE=1
    --env NMR_PROVIDER_TOOLS_IN_CONTAINER=1 --env PYTHONPATH=/workspace:/bootstrap --workdir /workspace
    --mount "type=bind,src=$checkout,dst=/workspace,readonly"
    --mount "type=bind,src=$run/inputs/hub/acquisition_tool,dst=/bootstrap/acquisition_tool,readonly" --entrypoint python)
if [[ $route != none ]]; then
    operation_call --controller --acquisition-receipt "$run/logs/acquisition.retired" \
        'acquire pinned Uni-Core source' untimed stdio bash "$tools/acquire.sh" "$endpoint" "$image" "$route" \
        --retired-receipt "$run/logs/acquisition.retired" "${grants[@]}" --mount "type=bind,src=$pool,dst=/pool" -- \
        -B -m tools.prepare_unicore acquire-source --pool /pool --declaration /workspace/requirements/unicore-source.json \
        > "$run/logs/acquisition.log" 2>&1
fi
operation_run untimed --pull never --network none --user "$package_user" "${grants[@]}" \
    --mount "type=bind,src=$pool,dst=/pool,readonly" --mount "type=bind,src=$run/outputs,dst=/output" "$image" \
    -B -m tools.prepare_unicore build --pool /pool --declaration /workspace/requirements/unicore-source.json \
    --project /workspace/requirements/inference.pyproject.toml --output /output/wheel --image "$image"
operation_call 'read admitted wheel identity' 30 stdio python3 -I -S -B -c \
    'import json,sys; print(json.load(open(sys.argv[1]))["wheel"]["sha256"])' "$run/outputs/wheel/receipt.json" > "$run/inputs/wheel.sha256"
read -r wheel_digest < "$run/inputs/wheel.sha256"
mkdir -p "$root/data/artifacts/unicore"
if [[ -e $root/data/artifacts/unicore/$wheel_digest || -L $root/data/artifacts/unicore/$wheel_digest ]]; then
    operation_run untimed --pull never --network none --user "$package_user" "${grants[@]}" \
        --mount "type=bind,src=$run/outputs/wheel,dst=/fresh,readonly" \
        --mount "type=bind,src=$root/data/artifacts/unicore/$wheel_digest,dst=/durable,readonly" "$image" \
        -B -c 'import hashlib,json; from pathlib import Path; from acquisition_tool.context import open_regular_file; from tools.prepare_unicore import validate_wheel
receipt=json.loads(Path("/fresh/receipt.json").read_text())
wheel=Path("/durable")/receipt["wheel"]["filename"]
validate_wheel(wheel,receipt["source"]["version"])
with open_regular_file(wheel) as stream:
    if hashlib.file_digest(stream,"sha256").hexdigest()!=receipt["wheel"]["sha256"]:
        raise ValueError("Cannot reuse durable Uni-Core wheel: existing bytes differ from the prepared artifact")'
    pin_patch="${run%.in-progress}/outputs/wheel/inference-project.patch"
else
    operation_call --effect 'install admitted scientific wheel' untimed stdio python3 -I -S -B \
        "$(dirname -- "$tools")/acquisition_tool/context.py" publish-directory "$run/outputs/wheel" "$root/data/artifacts/unicore/$wheel_digest" \
        > "$run/logs/publication.json"
    operation_effect_pending=false
    pin_patch="$root/data/artifacts/unicore/$wheel_digest/inference-project.patch"
fi
operation_success="Review $pin_patch before inference packages/lock."
