#!/usr/bin/env bash
# Prepare target-selected wheels and committed source for the shared streamer.

prepare_streamed_inputs() {
    local description=$1 item role lock lock_hash tool_line tool_url tool_name tool_hash observed status
    local -n _stream_inventories=$2
    shift 2
    local -a manifests=()
    tool_line=$(grep '^https://github.com/numpde/nmr-provider-tools/releases/download/' "$image_input_directory/context/requirements/wheelhouse-tool-assets.in")
    tool_url=${tool_line%%#sha256=*}
    tool_hash=${tool_line##*#sha256=}
    tool_name=${tool_url##*/}
    if [[ ! $tool_name =~ ^wheelhouse-tool-[0-9]+\.[0-9]+\.[0-9]+\.pyz$ || ! $tool_hash =~ ^[0-9a-f]{64}$ ]]; then
        printf -v inference_diagnostic 'Cannot build %s: the shared wheelhouse tool pin is invalid.\n' "$description"
        pending_diagnostic+=$inference_diagnostic; exit 2
    fi
    stream_tool="$wheelhouse_directory/$tool_name"
    if ! observed=$(sha256sum -- "$stream_tool" 2>/dev/null) || [[ ${observed%% *} != "$tool_hash" ]]; then
        printf -v inference_diagnostic 'Cannot build %s: acquire the pinned shared tool with make packages/shared-tool/wheelhouse.\n' "$description"
        pending_diagnostic+=$inference_diagnostic; exit 2
    fi
    stream_sources="$image_input_directory/sources.json"
    stream_manifest="$image_input_directory/manifest.json"
    python3 -I -B "$image_input_directory/context/host/git_stream_sources.py" "$image_input_directory/context" \
        "${_stream_inventories[@]}" > "$stream_sources"
    for item in "$@"; do
        role=${item%%:*}; lock=${item#*:}
        lock_hash=$(sha256sum -- "$image_input_directory/context/requirements/$lock")
        lock_hash=${lock_hash%% *}
        if controller_native "$description $role wheel selection" untimed stdio \
            bash "$repository_root/tools/acquisition_run.sh" --offline --timeout 120 \
            --container-user 65532:65532 --retired-receipt "$image_input_directory/$role.retired" \
            --image "$image" -- --read-only \
            --cap-drop ALL --security-opt no-new-privileges:true \
            --tmpfs /tmp:rw,nosuid,nodev,noexec,size=256m --workdir /workspace --env NMRNET_IN_CONTAINER=1 \
            --mount "type=bind,src=$image_input_directory/context/tools/wheelhouse.py,dst=/workspace/tools/wheelhouse.py,readonly" \
            --mount "type=bind,src=$image_input_directory/context/tools/artifacts.py,dst=/workspace/tools/artifacts.py,readonly" \
            --mount "type=bind,src=$image_input_directory/context/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly" \
            --mount "type=bind,src=$image_input_directory/context/requirements/$lock,dst=/input/requirements.lock,readonly" \
            --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly" -- \
            python3 -B -m tools.wheelhouse report --lock /input/requirements.lock --lock-sha256 "$lock_hash" --pool /wheelhouse \
            > "$image_input_directory/$role.report.json"; then status=0; else status=$?; fi
        pending_diagnostic+=$inference_diagnostic
        if ! "$inference_retirement_confirmed" || [[ ! -f $image_input_directory/$role.retired \
            || -L $image_input_directory/$role.retired ]] \
            || ! cmp -s -- "$image_input_directory/$role.retired" <(printf 'retired\n'); then
            printf -v pending_diagnostic '%sCannot confirm %s wheel selection retirement; retained %s.\n' \
                "$pending_diagnostic" "$role" "$image_input_directory"
            if [[ $status == 0 ]]; then status=2; fi
        elif [[ $status != 0 && $inference_cancellation_status == 0 ]]; then
            # No build has started; the retired report worker leaves only retained host inputs.
            if python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" \
                fail "$image_run" --exit-status "$status"; then
                image_run=${image_run%.in-progress}.failed
                image_input_directory="$image_run/inputs/build"
            else
                printf -v pending_diagnostic '%sCannot record the failed wheel selection; inspect retained run %s.\n' \
                    "$pending_diagnostic" "$image_run"
            fi
        fi
        if [[ $status != 0 ]]; then exit "$status"; fi
        python3 -I -S -B "$stream_tool" report --report "$image_input_directory/$role.report.json" \
            --pool /wheelhouse --directory "wheelhouse/$role" > "$image_input_directory/$role.manifest.json"
        manifests+=("$image_input_directory/$role.manifest.json")
    done
    python3 -I -c 'import json,sys; print(json.dumps(sum((json.load(open(p)) for p in sys.argv[1:]), [])))' \
        "${manifests[@]}" > "$stream_manifest"
    stream_selection=$(python3 -I -S -B "$stream_tool" identity --manifest "$stream_manifest")
    stream_selection="sha256:$stream_selection"
}

build_streamed_context() {
    local description=$1 budget=$2 disposition=$3 native=$4
    shift 4
    "$native" "$description" "$budget" "$disposition" bash -o pipefail -c '
        tool=$1 pool=$2 sources=$3 manifest=$4; shift 4
        python3 -I -S -B "$tool" stream --pool "$pool" --source-allowlist "$sources" --manifest "$manifest" | "$@"
    ' bash "$stream_tool" "$wheelhouse_directory" "$stream_sources" "$stream_manifest" "$@"
}
