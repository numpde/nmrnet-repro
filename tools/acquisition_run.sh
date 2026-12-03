#!/usr/bin/env bash
# Translate one NMRNet acquisition worker into the shared session contract.
set -euo pipefail
readonly repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly bootstrap_image='docker.io/library/python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c'
print_command=false
note=
receipt=
mode=online
worker_options=()
while [[ $# -gt 0 ]]; do
    case $1 in
        --offline) mode=offline; shift ;;
        --timeout)
            if (( $# < 2 )); then
                printf '%s\n' 'Worker timeout requires a seconds value.' >&2
                exit 2
            fi
            worker_options+=(--timeout "$2"); shift 2 ;;
        --container-user)
            if (( $# < 2 )); then
                printf '%s\n' 'Worker execution identity requires a UID:GID value.' >&2
                exit 2
            fi
            worker_options+=(--container-user "$2"); shift 2 ;;
        --print) print_command=true; shift ;;
        --success-note)
            if (( $# < 2 )); then
                printf '%s\n' 'Acquisition --success-note requires a value.' >&2
                exit 2
            fi
            note=$2; shift 2 ;;
        --retired-receipt)
            if (( $# < 2 )); then
                printf '%s\n' 'Acquisition --retired-receipt requires a value.' >&2
                exit 2
            fi
            receipt=$2; shift 2 ;;
        --image)
            if (( $# < 2 )); then
                printf '%s\n' 'Acquisition requires an explicit worker image.' >&2
                exit 2
            fi
            image=$2; shift 2; break ;;
        *) printf '%s\n' 'Acquisition requires an explicit worker image.' >&2; exit 2 ;;
    esac
done
(( $# > 0 )) || exit 2
[[ -n $image && $1 == -- ]] || exit 2
shift
grants=()
while [[ $# -gt 0 && $1 != -- ]]; do grants+=("$1"); shift; done
(( $# > 0 )) || exit 2
[[ $1 == -- ]] || exit 2
shift
app=("$@")
[[ ${#app[@]} -gt 0 ]] || exit 2
if [[ $mode == online ]]; then
    source "$repository_root/tools/acquisition_interface.sh"
    select_acquisition_interface
elif [[ -z $receipt ]]; then
    printf '%s\n' 'Offline workers require an explicit retirement receipt.' >&2
    exit 2
fi
source "$repository_root/tools/docker_client.sh"
docker_client_prepare print || { printf '%s' "$docker_client_diagnostic" >&2; exit 2; }
if "$print_command"; then
    if [[ $mode == online ]]; then
        printf 'Docker context: %s (%s), acquisition route: %s\n' "$NMRNET_DOCKER_CONTEXT_INPUT" "$NMRNET_DOCKER_ENDPOINT_INPUT" "$interface"
        printf 'Online worker: '
    else
        printf 'Docker context: %s (%s), worker mode: offline\n' "$NMRNET_DOCKER_CONTEXT_INPUT" "$NMRNET_DOCKER_ENDPOINT_INPUT"
        printf 'Offline worker: '
    fi
    printf '%q ' "$image" "${grants[@]}" -- "${app[@]}"; printf '\n'
    exit
fi
python3 -I -S -B "$repository_root/make/bootstrap/acquisition/acquisition_tool/source_update.py" verify --source-dir "$repository_root/make/bootstrap/acquisition"
source "$repository_root/make/bootstrap/acquisition/acquisition_tool/owner.sh"
run_worker() {
    local worker_status
    if [[ $mode == online ]]; then acquisition_set_route "$interface" || return $?; fi
    acquisition_worker "${worker_options[@]}" "$mode" worker_status "$image" grants app || return $?
    return "$worker_status"
}
scope=(--endpoint "$NMRNET_DOCKER_ENDPOINT_INPUT" --bootstrap-image "$bootstrap_image")
if [[ -n $receipt ]]; then scope+=(--retired-receipt "$receipt"); fi
if acquisition_scope "${scope[@]}" -- run_worker; then :; else exit "$?"; fi
if [[ -n $note ]]; then
    source "$repository_root/make/bootstrap/acquisition/tools/inference_native.sh"
    source "$repository_root/tools/operator_guidance.sh"
    inference_retirement_confirmed=true inference_cancellation_status=0 inference_diagnostic=
    report_next_actions "$note"
fi
