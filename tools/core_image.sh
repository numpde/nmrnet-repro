#!/usr/bin/env bash
# Installed image operations, ported from provider_image.sh at
# 765958643bd3371bc908218d09caaa73fcb406a4.
# Role wrappers supply literal roles, selectors and operator guidance;
# container.sh retains the native client, input capture and cleanup owners.

capture_core_inputs() {
    local description=$1 commit=$3 changes
    local -n selected_inputs=$2
    shift 3
    source "$repository_root/tools/git_inputs.sh"
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] \
        || { git_input_failure "$description image inputs" 'HEAD is not a full commit ID.'; return 2; }
    changes=$(repository_git -C "$repository_root" status --porcelain --untracked-files=all -- "${selected_inputs[@]}" "$@")
    [[ -z "$changes" ]] \
        || { git_input_failure "$description image inputs" 'build inputs must match their committed bytes and modes.'; return 2; }
    mkdir -- "$image_input_directory/context"
    copy_git_blobs "$description image inputs" "$repository_root" "$commit" "$image_input_directory/context" \
        "$image_input_directory/inputs" "${selected_inputs[@]}"
    cmp -s -- "$image_input_directory/inputs.paths" <(printf '%s\n' "${selected_inputs[@]}" | LC_ALL=C sort) \
        || { git_input_failure "$description image inputs" 'the committed input closure is incomplete.'; return 2; }
}

build_core_image() {
    local kind=$1 description=$2 status image_id inputs_digest revision build_timeout=900
    shift 2
    if "$print_command"; then
        image_input_directory="$repository_root/tmp/20000101-000000-000000_build.in-progress/inputs/build"
        inputs_digest=CAPTURED_INPUTS_SHA256
    else
        source "$repository_root/tools/git_metadata.sh"
        revision=$(repository_git -C "$repository_root" rev-parse --verify 'HEAD^{commit}')
        image_run=$(python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" begin --operation build --profile "$kind" \
            --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --revision "$revision" --output images.json --wheelhouse "$wheelhouse_directory")
        image_input_directory="$image_run/inputs/build"
        if container_native "$description image input capture" untimed discard bash -eu -c '
            repository_root=$1 image_input_directory=$2 wheelhouse_directory=$3 image_kind=$4 revision=$5
            mkdir -m 700 -- "$image_input_directory"
            source "$repository_root/tools/${image_kind}_image.sh"
            "capture_${image_kind}_inputs" "$revision"
        ' bash "$repository_root" "$image_input_directory" "$wheelhouse_directory" "$kind" "$revision"; then :; else
            status=$?; pending_diagnostic+=$inference_diagnostic
            # Capture has only host effects; a joined owner leaves no engine work unresolved.
            if "$inference_retirement_confirmed"; then
                if python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" \
                    fail "$image_run" --exit-status "$status"; then
                    image_run=${image_run%.in-progress}.failed
                    image_input_directory="$image_run/inputs/build"
                else
                    printf -v pending_diagnostic '%sCannot record the failed capture; inspect retained run %s.\n' "$pending_diagnostic" "$image_run"
                fi
            fi
            exit "$status"
        fi
        inputs_digest=$(sha256sum -- "$image_input_directory/inputs")
        inputs_digest="sha256:${inputs_digest%% *}"
        # FROM resolution is outside RUN's network grant. Source admission runs
        # first; a missing base belongs to explicit bootstrap, never a pull here.
        if container_native "$description base image admission" 30 image-id "${engine[@]}" image inspect --format '{{.Id}}' "$image"; then :; else
            status=$?; pending_diagnostic+=$inference_diagnostic
            pending_diagnostic+='Pinned Python base image is unavailable locally; run make packages/base-images/python/download explicitly before building. '
            exit "$status"
        fi
    fi
    local -a build=("${engine[@]}" build --builder default --progress plain --network none --pull=false
        --iidfile "$image_input_directory/built-image-id" --tag "nmrnet-repro/$kind:local" --build-arg "${kind^^}_INPUTS=$inputs_digest"
        --file "containers/$kind/Dockerfile" -)
    if "$print_command"; then printf '%q ' "${build[@]}"; printf '\n'; return; fi
    source "$image_input_directory/context/tools/streamed_build.sh"
    local -a stream_inventories=("$image_input_directory/inputs" . "$inputs_digest")
    prepare_streamed_inputs "$description" container_native stream_inventories "$@"
    build=("${engine[@]}" build --builder default --progress plain --network none --pull=false
        --iidfile "$image_input_directory/built-image-id" --tag "nmrnet-repro/$kind:local" --build-arg "${kind^^}_INPUTS=$inputs_digest"
        --build-arg "${kind^^}_WHEELS=$stream_selection" --file "containers/$kind/Dockerfile" -)
    (umask 077; : > "$image_run/logs/build.log")
    if build_streamed_context "$description image build" "$build_timeout" stdio container_native "${build[@]}" > "$image_run/logs/build.log" 2>&1; then :; else
        status=$?
        printf -v pending_diagnostic '%s%s%s image build command returned status %s; output retained at %s/logs/build.log\n' \
            "$pending_diagnostic" "$inference_diagnostic" "$description" "$status" "$image_run"
        exit "$status"
    fi
    if [[ -f "$image_input_directory/built-image-id" && ! -L "$image_input_directory/built-image-id" ]] \
        && [[ $(stat -c '%s' -- "$image_input_directory/built-image-id") =~ ^7[12]$ ]] \
        && IFS= read -r -N 71 image_id < "$image_input_directory/built-image-id" \
        && [[ $image_id =~ ^sha256:[0-9a-f]{64}$ ]] \
        && { cmp -s -- "$image_input_directory/built-image-id" <(printf '%s' "$image_id") \
            || cmp -s -- "$image_input_directory/built-image-id" <(printf '%s\n' "$image_id"); }; then :; else
        printf -v pending_diagnostic 'Cannot record %s image: the successful build must leave one complete immutable ID in its private regular ID file.\n' "$description"
        exit 2
    fi
    if container_native "$description built-image admission" 30 image-id "${engine[@]}" image inspect --format '{{.Id}}' "$image_id"; then :; else
        status=$?; pending_diagnostic+=$inference_diagnostic; exit "$status"
    fi
    if [[ "$inference_result" != "$image_id" ]]; then
        printf -v pending_diagnostic 'Cannot record %s image: the inspected identity differs from the build result.\n' "$description"
        exit 2
    fi
    require_core_inputs "$kind" "$description" "$image_id" "$inputs_digest"
    if container_native "$description wheel-input admission" 30 image-id "${engine[@]}" image inspect \
        --format "{{index .Config.Labels \"io.nmrnet-repro.$kind-wheels\"}}" "$image_id"; then :; else
        status=$?; pending_diagnostic+=$inference_diagnostic; exit "$status"
    fi
    if [[ $inference_result != "$stream_selection" ]]; then
        printf -v pending_diagnostic 'Cannot record %s image: its wheel-selection label differs from the streamed manifest.\n' "$description"
        exit 2
    fi
    python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" publish "$image_run" \
        --image-id-file "$image_input_directory/built-image-id" --tag "nmrnet-repro/$kind:local"
    image_input_directory=
    if container_native "$description build reporting" untimed stdio bash -eu -c \
        'printf "Built %s image %s\n" "$1" "$2"' bash "$description" "$image_id"; then :; else
        status=$?; pending_diagnostic+=$inference_diagnostic; exit "$status"
    fi
}

require_core_image() {
    local kind=$1 description=$2 status inputs_digest changes image_id
    local -n selected_inputs=$3
    image_id=$(python3 -B "$repository_root/make/images.py" selected --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --profile "$kind")
    core_image_id=$image_id
    if "$print_command"; then return; fi
    if container_native "$description recorded-image admission" 30 image-id "${engine[@]}" image inspect --format '{{.Id}}' "$image_id"; then :; else
        status=$?; pending_diagnostic+=$inference_diagnostic; exit "$status"
    fi
    if [[ "$inference_result" != "$image_id" ]]; then
        printf -v pending_diagnostic 'Cannot run %s: the inspected identity differs from image-id.\n' "$description"
        exit 2
    fi
    source "$repository_root/tools/git_metadata.sh"
    changes=$(repository_git -C "$repository_root" status --porcelain --untracked-files=all -- "${selected_inputs[@]}")
    if [[ -n "$changes" ]]; then
        printf -v pending_diagnostic 'Cannot check %s image: commit its build inputs, then run make %s/image/build.\n' "$description" "$kind"
        exit 2
    fi
    inputs_digest=$(repository_git -C "$repository_root" ls-tree -r -z HEAD -- "${selected_inputs[@]}" | sha256sum)
    inputs_digest="sha256:${inputs_digest%% *}"
    require_core_inputs "$kind" "$description" "$image_id" "$inputs_digest"
}

require_core_inputs() {
    local kind=$1 description=$2 image_id=$3 expected_inputs=$4 status
    if container_native "$description image-input admission" 30 image-id "${engine[@]}" image inspect \
        --format "{{index .Config.Labels \"io.nmrnet-repro.$kind-inputs\"}}" "$image_id"; then :; else
        status=$?; pending_diagnostic+=$inference_diagnostic; exit "$status"
    fi
    if [[ "$inference_result" != "$expected_inputs" ]]; then
        printf -v pending_diagnostic 'Cannot admit %s image: its build-input label is %s; committed inputs require %s. Run make %s/image/build.\n' \
            "$description" "$inference_result" "$expected_inputs" "$kind"
        exit 2
    fi
}
