#!/usr/bin/env bash
# Zenodo archive/member and durable-placement policy; common operations supply
# worker ownership, retained source/partials and exact no-replacement publication.
set -euo pipefail
umask 077
[[ $# == 5 ]] || { printf '%s\n' 'Usage: artifacts.sh ROOT ENDPOINT ACTION ROUTE ARCHIVE' >&2; exit 2; }
root=$1 endpoint=$2 action=$3 route=$4 archive=$5
tools=${HUB_RELEASE_ROOT:?Run through make}/tools
case $action in download|check|inspect|extract) ;; *) exit 2 ;; esac
[[ $archive =~ ^[A-Za-z0-9_.-]+\.zip$ ]] || { printf '%s\n' 'Supply the exact declared ARCHIVE filename.' >&2; exit 2; }
if [[ $action == extract && ( -e $root/data/prepared/${archive%.zip} || -L $root/data/prepared/${archive%.zip} ) ]]; then
    printf '%s\n' 'Selected extraction already exists; preserve its provenance and bytes.' >&2; exit 2
fi
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$tools/container_operation.sh"
operation_begin "$root" "archive-$action" "$archive" artifacts.json
run=$operation_record_run
operation_call --controller 'capture scientific archive declarations' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash python3 -I -S -B "$HUB_RELEASE_ROOT/hub/image_build.py" source "$root" "$run"
checkout=$run/inputs/repository
operation_call 'render archive interpreter declaration' 30 stdio "${engine[@]}" compose --project-directory "$checkout" \
    --env-file /dev/null -f "$checkout/compose/images.yaml" config --no-path-resolution --format json > "$run/inputs/profiles.json"
operation_call 'read archive interpreter' 30 stdio python3 -I -S -B -c \
    'import json,sys; print(json.load(open(sys.argv[1]))["x-build-targets"]["worker-cpu"]["x-package"]["base"])' \
    "$run/inputs/profiles.json" > "$run/inputs/base.txt"
read -r base < "$run/inputs/base.txt"
operation_call 'select acquired archive interpreter' 30 stdio python3 -I -S -B "$HUB_RELEASE_ROOT/hub/image_build.py" \
    acquired-image "$root" "$endpoint" "$base" > "$run/inputs/image.id"
read -r image < "$run/inputs/image.id"
operation_host_identity "$run/inputs/hub" "$image" /usr/local/bin/python "$(id -u)" "$(id -g)"
mkdir "$run/outputs" "$run/outputs/download"
if [[ $action == download && -n ${NMRNET_RESUME_STAGE_INPUT:-} ]]; then
    operation_call 'retain explicit retired archive partial' 30 stdio python3 -I -S -B "$HUB_RELEASE_ROOT/hub/image_build.py" snapshot-run \
        "$root" "$run" "$NMRNET_RESUME_STAGE_INPUT" archive-download "$archive" "$endpoint" logs/acquisition.retired \
        outputs/download partial --all-files
    rmdir "$run/outputs/download"
    operation_call 'place retained archive partial' 30 stdio mv -- "$run/inputs/partial" "$run/outputs/download"
fi
grants=(--read-only --cap-drop ALL --security-opt no-new-privileges --cpus 2 --memory 512m --pids-limit 64
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m --env PYTHONDONTWRITEBYTECODE=1
    --env NMR_PROVIDER_TOOLS_IN_CONTAINER=1 --env PYTHONPATH=/workspace:/bootstrap --workdir /workspace
    --mount "type=bind,src=$checkout,dst=/workspace,readonly"
    --mount "type=bind,src=$run/inputs/hub/acquisition_tool,dst=/bootstrap/acquisition_tool,readonly"
    --mount "type=bind,src=$run/outputs,dst=/output" --entrypoint python)
application=(-B -m tools.artifacts "$action" --declaration /workspace/artifacts/release.json --name "$archive")
if [[ $action == download ]]; then
    mkdir -p "$root/data/archives"
    grants+=(--mount "type=bind,src=$root/data/archives,dst=/archives,readonly")
    application+=(--directory /output/download --durable-directory /archives)
    operation_call --controller --acquisition-receipt "$run/logs/acquisition.retired" \
        'acquire declared scientific archive' untimed stdio bash "$tools/acquire.sh" "$endpoint" "$image" "$route" \
        --retired-receipt "$run/logs/acquisition.retired" "${grants[@]}" -- "${application[@]}" > "$run/logs/acquisition.log" 2>&1
    if [[ -f $run/outputs/download/$archive ]]; then
        # Separate worker binds cannot hard-link. Publish verified bytes on the
        # host after the acquisition owner has confirmed worker retirement.
        operation_call --effect 'install verified scientific archive' untimed stdio python3 -I -S -B -c \
            'import os,sys
os.link(sys.argv[1], sys.argv[2], follow_symlinks=False)
descriptor = os.open(os.path.dirname(sys.argv[2]), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    os.fsync(descriptor)
finally:
    os.close(descriptor)' "$run/outputs/download/$archive" "$root/data/archives/$archive"
        operation_effect_pending=false
    fi
else
    grants+=(--mount "type=bind,src=$root/data/archives,dst=/archives,readonly")
    application+=(--directory /archives)
    if [[ $action == extract ]]; then
        application+=(--selection "/workspace/artifacts/${archive%.zip}.selection.json" --output /output/prepared)
    fi
    operation_run untimed --pull never --network none --user "$operation_host_uid:$operation_host_gid" "${grants[@]}" "$image" "${application[@]}"
    if [[ $action == extract ]]; then
        mkdir -p "$root/data/prepared"
        operation_call --effect 'install verified scientific member tree' untimed stdio \
            python3 -I -S -B "$(dirname -- "$tools")/acquisition_tool/context.py" publish-directory \
            "$run/outputs/prepared" "$root/data/prepared/${archive%.zip}" > "$run/logs/publication.json"
        operation_effect_pending=false
    fi
fi
