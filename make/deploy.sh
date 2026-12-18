#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/deployment.sh"

deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose-argv "$1" "$2" "$3"
}

deployment_admit() {
    local rendered=$2 run=$3 probe
    local -a probes
    deployment_plan python3 -B -m make.deployment admit "$rendered" \
        "$run/inputs/image-facts.json" \
        "$run/inputs"

    mapfile -d '' -t probes < "$run/inputs/config-probes.argv"
    for probe in "${probes[@]}"; do
        deployment_probe "$probe"
    done
}

deployment_run "$root" "$@"
