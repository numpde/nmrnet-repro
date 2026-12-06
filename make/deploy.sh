#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/deployment.sh"

deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose-argv "$1" "$2" "$3"
}

deployment_admit() {
    local root=$1 rendered=$2 run=$3 endpoint=$4
    local -a references probes

    # The existing image owner selects one successful build for this exact
    # engine/profile before any live container inventory is observed.
    deployment_plan python3 -I -S -B "${HUB_RELEASE_ROOT:?Run through make}/hub/image_build.py" \
        selected-image "$root" provider "$endpoint" > "$run/inputs/provider-selected.id"
    deployment_plan python3 -B -m make.deployment image-refs "$rendered" \
        "$run/inputs/image-refs.argv"
    mapfile -d '' -t references < "$run/inputs/image-refs.argv"
    deployment_images "$run/inputs/image-facts.jsonl" "${references[@]}"
    deployment_plan python3 -B -m make.deployment admit "$rendered" \
        "$run/inputs/provider-selected.id" "$run/inputs/image-facts.jsonl" \
        "$run/inputs"

    mapfile -d '' -t probes < "$run/inputs/config-probes.argv"
    for probe in "${probes[@]}"; do
        deployment_probe "$probe"
    done
}

deployment_run "$root" "$@"
