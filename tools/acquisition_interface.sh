#!/usr/bin/env bash
# Map NMRNet's captured Make input to the released operator's route chooser.

select_acquisition_interface() {
    local selected
    selected=$(
        local root
        root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P) || exit "$?"
        source "$root/make/bootstrap/acquisition/tools/operator.sh" "$root" || exit "$?"
        choose_network_interface "${NMRNET_NETWORK_INTERFACE_INPUT-}" "${NMRNET_NETWORK_INTERFACE_INPUT_ORIGIN-}"
    ) || return "$?"
    interface=$selected
    export NMRNET_NETWORK_INTERFACE_INPUT=$interface
}
