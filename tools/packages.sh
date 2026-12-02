#!/usr/bin/env bash
# Lock resolution has network and staging writes; explicit application is offline.
# SECS supplies the pinned resolver-image and staged hash-lock pattern:
# https://github.com/numpde/secs-repro/blob/34f5915c1534278bbf61b4c6592afa44cf94ab08/make/packages.mk
# https://github.com/numpde/secs-repro/tree/34f5915c1534278bbf61b4c6592afa44cf94ab08/containers/packages
# Separate offline application and advisory receipts are local requirements.
set -euo pipefail

readonly python_image='docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff'
readonly uv_image='ghcr.io/astral-sh/uv@sha256:440fd6477af86a2f1b38080c539f1672cd22acb1b1a47e321dba5158ab08864d'
readonly repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly caller_uid="$(id -u)"
readonly caller_gid="$(id -g)"
readonly image_admission_timeout=30
print_command=false
if [[ $# -gt 0 && "$1" == --print ]]; then print_command=true; shift; fi
if [[ $# -lt 1 || $# -gt 2 || ! "$1" =~ ^(stage|apply)$ ]]; then
    printf '%s\n' 'Usage: bash tools/packages.sh [--print] {stage|apply} [inference|preparation].' >&2
    exit 2
fi
# Existing inference targets pass one action. Preparation targets explicitly
# select their separate closure; ambient variables cannot select either profile.
if [[ $# == 2 ]]; then package_profile=$2; else package_profile=inference; fi
readonly package_profile
case "$package_profile" in
    inference) dependency_inputs=(inference.in build.in unicore-source.json); apply_target=packages/lock/apply ;;
    preparation) dependency_inputs=(preparation.in); apply_target=packages/preparation/lock/apply ;;
    *) printf '%s\n' 'Cannot select package profile: choose inference or preparation.' >&2; exit 2 ;;
esac
if [[ $1 == stage ]]; then dependency_inputs+=("$package_profile.lock"); fi
run() {
    if "$print_command"; then printf '%q ' "$@"; printf '\n'; else "$@"; fi
}
if [[ "$1" == stage ]]; then
    source "$repository_root/tools/acquisition_interface.sh"
    select_acquisition_interface
fi
source "$repository_root/make/bootstrap/acquisition/tools/inference_native.sh"
# Presentation only: returned control text has no cleanup authority.
inference_diagnostic=
inference_cancellation_status=0
caller_cancellation=0
inference_retirement_confirmed=true
next_actions=
finish_controller_handoff() {
    local status=$?
    trap - EXIT
    if [[ $caller_cancellation != 0 ]]; then exit "$caller_cancellation"; fi
    if [[ $inference_cancellation_status != 0 ]]; then exit "$inference_cancellation_status"; fi
    # This parent owns no client config here; outer completion conveys no inner fact.
    # Report only returned control text: no removal, helper, retry or fallback.
    # This direct write can block or fail; failed delivery must not replace the
    # controller's original status through errexit.
    if printf '%s' "$inference_diagnostic" >&2; then :; fi
    exit "$status"
}
if [[ "$1" == stage ]] && ! "$print_command"; then
    trap finish_controller_handoff EXIT
    trap 'caller_cancellation=129; exit 129' HUP
    trap 'caller_cancellation=130; exit 130' INT
    trap 'caller_cancellation=143; exit 143' TERM
    source "$repository_root/tools/image_lifecycle.sh"
    image_lifecycle_lock shared
    # The child owns preload receipts/config and must finish its own cleanup.
    # This parent allocates no package stage or Docker config before admission.
    controller_native 'package image preflight' untimed stdio \
        bash "$repository_root/tools/docker.sh" require-images "$python_image" "$uv_image"
    trap - EXIT HUP INT TERM
fi
if [[ "$caller_uid" == 0 || "$caller_gid" == 0 ]]; then
    printf '%s\n' 'Package lanes require a nonzero host UID and GID.' >&2
    exit 2
fi
if [[ "$repository_root" == *','* || "$repository_root" == *$'\n'* || "$repository_root" == *$'\r'* ]]; then
    printf '%s\n' 'Repository path cannot contain commas or line breaks in Docker bind mounts.' >&2
    exit 2
fi
for directory in "$repository_root/tmp" "$repository_root/requirements"; do
    if [[ -L "$directory" || ( -e "$directory" && ! -d "$directory" ) ]]; then
        printf 'Package path must be a directory without a symlink: %s\n' "$directory" >&2
        exit 2
    fi
done
for name in "${dependency_inputs[@]}"; do
    if [[ ! -f "$repository_root/requirements/$name" || -L "$repository_root/requirements/$name" ]]; then
        printf 'Package input must be a regular file without a symlink: %s\n' "$name" >&2
        exit 2
    fi
done

if [[ "$1" == apply ]]; then
    # The reviewed stage is a public Make command-line choice, carried as a
    # literal run name rather than accepting an ambient STAGE environment value.
    if [[ ! -v NMRNET_STAGE_INPUT ]] || [[ ! "$NMRNET_STAGE_INPUT" =~ ^[0-9]{8}-[0-9]{6}-[0-9]{6}_lock$ ]]; then
        printf 'Select the reviewed dated lock run with make %s STAGE=DATED_RUN.\n' "$apply_target" >&2
        exit 2
    fi
    stage_run="$repository_root/tmp/$NMRNET_STAGE_INPUT"
    stage_directory="$stage_run/inputs/stage"
    if [[ ! -d "$stage_directory" || -L "$stage_directory" ]]; then
        printf 'Cannot apply package stage; missing directory or symlink: %s\n' "$stage_directory" >&2
        exit 2
    fi
else
    stage_run="$repository_root/tmp/20000101-000000-000000_lock.in-progress"
    stage_directory="$stage_run/inputs/stage"
fi

source "$repository_root/tools/docker_client.sh"
docker_client_directory=
apply_run=
# Only this launcher's build/apply clients use this config. Stage acquisition
# and completed image preflight remain owned by docker.sh.
cleanup() {
    local status=$? cleanup_status=0 cancelled=0
    local native_cancellation=$inference_cancellation_status
    trap - EXIT
    # Quiet removal precedes diagnostics, as in inference_image.sh cleanup.
    # Cancellation during removal must finish it without starting a new report.
    trap 'cancelled=129' HUP
    trap 'cancelled=130' INT
    trap 'cancelled=143' TERM
    if "$inference_retirement_confirmed"; then
        if docker_client_cleanup 2>/dev/null; then :; else
            cleanup_status=$?
            if [[ $status == 0 ]]; then status=$cleanup_status; fi
        fi
    fi
    trap 'caller_cancellation=129; exit 129' HUP
    trap 'caller_cancellation=130; exit 130' INT
    trap 'caller_cancellation=143; exit 143' TERM
    if [[ $cancelled != 0 ]]; then exit "$cancelled"; fi
    if [[ $caller_cancellation != 0 ]]; then exit "$caller_cancellation"; fi
    if [[ $native_cancellation != 0 ]]; then exit "$native_cancellation"; fi
    if ! "$inference_retirement_confirmed"; then
        # An unconfirmed owner forbids another helper; direct reporting retains
        # that owner's separate possible blocked-stderr limitation.
        printf '%s' "$inference_diagnostic" >&2
        if [[ -n "$docker_client_directory" ]]; then
            printf 'Cannot confirm package native client retirement; private Docker client state retained at %q.\n' "$docker_client_directory" >&2
        fi
        if [[ -n "$apply_run" ]]; then
            printf 'Cannot confirm package native client retirement; package apply run retained at %q.\n' "$apply_run" >&2
        fi
    elif [[ -n "$inference_diagnostic" || -n "$docker_client_directory" ]]; then
        # A held native report avoids a full-pipe builtin write blocking
        # cancellation. Its new retirement fact authorizes no later cleanup.
        if inference_native 'package client cleanup reporting' untimed stdio bash -eu -c '
            printf "%s" "$1" >&2
            if [[ -n "$2" ]]; then
                printf "Cannot confirm package Docker client configuration removal; attempted path %q (status %s).\n" "$2" "$3" >&2
            fi
        ' bash "$inference_diagnostic" "$docker_client_directory" "$cleanup_status"; then :; else
            local report_status=$?
            if [[ $inference_cancellation_status != 0 ]]; then
                status=$inference_cancellation_status
            elif [[ $status == 0 ]]; then status=$report_status; fi
        fi
    fi
    if [[ $status == 0 && $print_command == false && -n $next_actions ]]; then
        if report_next_actions "$next_actions"; then :; else status=$?; fi
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'caller_cancellation=129; exit 129' HUP
trap 'caller_cancellation=130; exit 130' INT
trap 'caller_cancellation=143; exit 143' TERM
if "$print_command"; then docker_client_prepare print || { printf '%s' "$docker_client_diagnostic" >&2; exit 2; }
elif docker_client_prepare run; then :
else
    preparation_status=$?
    inference_diagnostic+=$docker_client_diagnostic
    exit "$preparation_status"
fi

if ! "$print_command"; then
    source "$repository_root/tools/git_metadata.sh"
    parent_revision=$(repository_git -C "$repository_root" rev-parse --verify 'HEAD^{commit}')
fi
if [[ "$1" == stage ]]; then
    if ! "$print_command"; then
        stage_run=$(python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" begin --operation lock \
            --profile "$package_profile" --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --revision "$parent_revision" --output stage.json)
        stage_directory="$stage_run/inputs/stage"
        (umask 077; mkdir -- "$stage_directory")
    fi
    input_capture="$stage_directory/.inputs"
else
    apply_run="$repository_root/tmp/20000101-000000-000000_lock-apply.in-progress"
    if ! "$print_command"; then
        # A failed client cannot establish engine settlement or pair rollback.
        # Its consumed inputs stay unfinished under the common retention owner.
        apply_run=$(python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" begin --operation lock-apply \
            --profile "$package_profile" --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --revision "$parent_revision" --output apply.json)
        printf '%s\n' "$NMRNET_STAGE_INPUT" > "$apply_run/inputs/selected-stage"
    fi
    input_capture="$apply_run/inputs/apply"
    if ! "$print_command"; then (umask 077; mkdir -- "$input_capture"); fi
fi
if ! "$print_command"; then
    # One held owner captures utility/validation stderr and joins all capture
    # children before cleanup. Failures retain capped evidence with a controlled
    # summary; raw capture text is no longer written to public stderr here.
    inference_native 'package input capture' untimed discard bash -eu -c '
        repository_root=$1
        source "$repository_root/tools/package_inputs.sh"
        if [[ "$2" == stage ]]; then
            # This snapshot stays with the review stage on every outcome.
            (umask 077; mkdir -- "$3")
        fi
        package_capture_inputs "$2" "$3" "$4" "$5"
        if [[ "$2" == apply ]]; then
            package_capture_stage "$3" "$4" "$NMRNET_STAGE_INPUT" "$NMRNET_DOCKER_ENDPOINT_INPUT"
        fi
    ' bash "$repository_root" "$1" "$input_capture" "$package_profile" "${parent_revision-}"
fi

if [[ "$1" == stage ]]; then
    # Bind the shared fixed BuildKit policy to its default builder, as in the
    # reviewed inference_image.sh build; ambient builders grant no authority.
    build=("${engine[@]}" build --builder default --quiet --network none --pull=false
        --build-arg "PYTHON_BASE=$python_image" --build-arg "UV_IMAGE=$uv_image"
        --file "$input_capture/context/containers/packages/Dockerfile.lock" "$input_capture/context")
    if "$print_command"; then
        run "${build[@]}"
        lock_image='sha256:LOCK_IMAGE_ID'
    else
        # Publish only one byte-exact immutable ID. Malformed quiet-build output
        # was never a supported resolver identity; helper facts stay in parent.
        inference_native 'package resolver image build' untimed image-id "${build[@]}"
        lock_image=$inference_result
        # The build's output is a candidate; independently observe its immutable
        # local identity before publishing, as in inference_image.sh admission.
        inference_native 'package built image admission' "$image_admission_timeout" image-id \
            "${engine[@]}" image inspect --format '{{.Id}}' "$lock_image"
        if [[ "$inference_result" != "$lock_image" ]]; then
            printf -v inference_diagnostic '%s\n' 'Cannot record package resolver image: observed local image identity differs from the built image ID.'
            exit 2
        fi
        printf '%s\n' "$lock_image" > "$stage_directory/image-id"
    fi
fi
if [[ "$1" == stage ]]; then
    command=(bash "$repository_root/tools/acquisition_run.sh")
    if "$print_command"; then command+=(--print); fi
    command+=(--image "$lock_image" --)
else
    container_owner=MAPPED_UID:MAPPED_GID
    if ! "$print_command"; then
        mapping_receipt="$apply_run/inputs/mapped-owner"
        if controller_native 'package apply owner mapping' untimed stdio \
            bash "$repository_root/tools/docker.sh" --pool-owner "$caller_uid:$caller_gid" map-owner "$python_image" \
            > "$mapping_receipt"; then mapping_status=0; else mapping_status=$?; fi
        if [[ $inference_cancellation_status != 0 ]]; then exit "$inference_cancellation_status"; fi
        if ! "$inference_retirement_confirmed" || [[ $mapping_status != 0 ]]; then
            [[ $mapping_status != 0 ]] || mapping_status=1
            exit "$mapping_status"
        fi
        IFS=: read -r mapped_uid mapped_gid < "$mapping_receipt"
        [[ $mapped_uid =~ ^[0-9]+$ && $mapped_gid =~ ^[0-9]+$ ]] \
            && cmp -s "$mapping_receipt" <(printf '%s:%s\n' "$mapped_uid" "$mapped_gid") \
            || { printf '%s\n' 'Cannot apply package lock: mapped owner output is invalid.' >&2; exit 2; }
        container_owner="$mapped_uid:$mapped_gid"
    fi
    command=("${engine[@]}" run --rm --network none)
fi
# Reap orphaned tool children inside the worker, as in the contained test lanes.
command+=(--init --pull never --read-only --env NMRNET_IN_CONTAINER=1)
if [[ "$1" != stage ]]; then command+=(--user "$container_owner"); fi
command+=(--cap-drop ALL --security-opt no-new-privileges:true
    --cpus 2 --memory 2g --memory-swap 2g --pids-limit 64
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=1g
    --env UV_CACHE_DIR=/tmp/uv --env UV_NO_PROGRESS=1
    --env UV_PYTHON_DOWNLOADS=never)
for name in "${dependency_inputs[@]}"; do
    command+=(--mount "type=bind,src=$input_capture/requirements/$name,dst=/input/$name,readonly")
done
if [[ "$1" == stage ]]; then
    # The retained capture is below the writable review tree. Hide that alias
    # behind one read-only child mount so /output cannot mutate admitted inputs.
    command+=(--mount "type=bind,src=$stage_directory,dst=/output"
        --mount "type=bind,src=$input_capture,dst=/output/.inputs,readonly")
else
    # Offline application mounts the reviewed tool and shared guard as modules.
    command+=(--mount "type=bind,src=$input_capture/stage,dst=/stage,readonly"
        --mount "type=bind,src=$repository_root/requirements,dst=/output"
        --workdir /workspace
        --mount "type=bind,src=$input_capture/context/tools/package_lock.py,dst=/workspace/tools/package_lock.py,readonly"
        --mount "type=bind,src=$input_capture/context/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly")
fi
if [[ "$1" == stage ]]; then
    command+=(-- stage "$package_profile")
else
    command+=("$python_image" python3 -B -m tools.package_lock apply "$package_profile")
fi
if [[ "$1" == stage ]]; then
    if "$print_command"; then
        "${command[@]}"
    else
        # The admitted build is retired, and its config is unused by docker.sh.
        # Finish this one removal before handoff, even if a signal arrives.
        trap 'caller_cancellation=129' HUP
        trap 'caller_cancellation=130' INT
        trap 'caller_cancellation=143' TERM
        if docker_client_cleanup 2>/dev/null; then handoff_cleanup_status=0; else
            handoff_cleanup_status=$?
            printf -v inference_diagnostic '%sCannot confirm package Docker client configuration removal; attempted path %q (status %s).\n' \
                "$inference_diagnostic" "$docker_client_directory" "$handoff_cleanup_status"
        fi
        # A failed removal is an attempted path, never authority for an EXIT
        # retry. Its text is presentation only; a signal keeps status priority.
        docker_client_directory=
        trap 'caller_cancellation=129; exit 129' HUP
        trap 'caller_cancellation=130; exit 130' INT
        trap 'caller_cancellation=143; exit 143' TERM
        if [[ $caller_cancellation != 0 ]]; then exit "$caller_cancellation"; fi
        if [[ $handoff_cleanup_status != 0 ]]; then exit "$handoff_cleanup_status"; fi
        trap finish_controller_handoff EXIT
        controller_native 'package stage controller' untimed stdio "${command[@]}"
        trap cleanup EXIT
    fi
elif "$print_command"; then
    run "${command[@]}"
else
    inference_native 'package lock apply' untimed stdio "${command[@]}"
fi
if [[ "$1" == stage ]] && ! "$print_command"; then
    # Only a successful controller return establishes a completed lock payload.
    # Cancellation and uncertain engine effects keep the run unfinished.
    inference_native 'package stage publication' untimed discard bash -eu -c '
        repository_root=$1
        source "$repository_root/tools/package_inputs.sh"
        package_publish_stage "$2" "$3"
    ' bash "$repository_root" "$stage_run" "$package_profile"
    stage_run=${stage_run%.in-progress}
    stage_directory="$stage_run/inputs/stage"
    # The separate controller has returned. Hold this fixed stdout publisher
    # so an unread full pipe cannot defer cancellation before config cleanup.
    source "$repository_root/tools/operator_guidance.sh"
    if [[ $package_profile == inference ]]; then report_name=advisories.json; else report_name=$package_profile-advisories.json; fi
    next_actions=$(printf 'Review %s/%s.lock and %s/%s for dependency changes and advisory findings.\n' \
        "$stage_directory" "$package_profile" "$stage_directory" "$report_name"; \
        next_make_command 'After that review, apply this stage:' "$apply_target" "STAGE=${stage_run##*/}")
elif [[ "$1" == apply && $print_command == false ]]; then
    # The consumed source and reviewed payload belong to retention, including
    # failures and uncertain clients. Only the completed apply permits success.
    if ! "$inference_retirement_confirmed"; then exit 1; fi
    inference_native 'package apply publication' untimed discard bash -eu -c '
        repository_root=$1
        source "$repository_root/tools/package_inputs.sh"
        package_publish_apply "$2" "$3"
    ' bash "$repository_root" "$apply_run" "$NMRNET_STAGE_INPUT"
    apply_run=${apply_run%.in-progress}
    source "$repository_root/tools/operator_guidance.sh"
    if [[ $package_profile == inference ]]; then wheelhouse_target=packages/wheelhouse; else wheelhouse_target=packages/$package_profile/wheelhouse; fi
    next_actions=$(next_make_command 'Next, acquire wheels for the reviewed lock:' "$wheelhouse_target")
fi
