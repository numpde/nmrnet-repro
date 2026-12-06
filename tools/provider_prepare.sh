#!/usr/bin/env bash
# Only scientific preparation remains here. Package resolution, acquisition and
# image construction use the common declared-target commands directly.
set -euo pipefail
[[ $# == 4 ]] || { printf '%s\n' 'Usage: provider_prepare.sh ROOT ENDPOINT POOL ROUTE' >&2; exit 2; }
root=$1 endpoint=$2 pool=$3 route=$4
source "${HUB_RELEASE_ROOT:?Run through make}/tools/inference_native.sh"
prepare_models() {
    local archive=$1 directory=$root/data/prepared/${1%.zip}
    if [[ -e $directory || -L $directory ]]; then
        [[ -d $directory && ! -L $directory && -f $directory/provenance.json && ! -L $directory/provenance.json && -s $directory/provenance.json ]] || {
            printf 'Cannot reuse %s: require an unlinked scientific extraction and provenance receipt.\n' "$directory" >&2; return 2;
        }
        printf 'Keep %s; actual prediction admission verifies its selected scientific bytes.\n' "$directory" >&2
        return
    fi
    controller_native 'acquire scientific archive' untimed stdio \
        bash "$root/tools/artifacts.sh" "$root" "$endpoint" download "$route" "$archive"
    controller_native 'prepare selected scientific members' untimed stdio \
        bash "$root/tools/artifacts.sh" "$root" "$endpoint" extract none "$archive"
}
prepare_provider() {
    controller_native 'prepare pinned scientific source wheel' untimed stdio \
        bash "$root/tools/unicore_prepare.sh" "$root" "$endpoint" "$pool" "$route"
    prepare_models weight.zip
    prepare_models checkpoints.zip
    printf '%s\n' 'Review the emitted Uni-Core project pin, then use common packages/lock, packages/acquire and build for each declared target.'
}
prepare_provider
