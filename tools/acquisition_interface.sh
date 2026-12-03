#!/usr/bin/env bash
# Bind NMRNet's explicit route input to the released operator's shared chooser.

acquisition_interface_available() {
    [[ $1 =~ ^[A-Za-z0-9_.:-]{1,15}$ && $1 != . && $1 != .. && -d /sys/class/net/$1 ]]
}

select_acquisition_interface() {
    local selected
    selected=$(
        local root path name
        local -a choices=(system)
        root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P) || exit "$?"
        source "$root/make/bootstrap/acquisition/tools/operator.sh" "$root" || exit "$?"
        # Only the existing Make input or a previously resolved child input may
        # choose a route. Ambient shared-operator inputs have no authority here.
        REPRO_EXPLICIT_INPUTS=
        REPRO_NETWORK_INTERFACE=
        if [[ -n ${NMRNET_NETWORK_INTERFACE_INPUT-} || ${NMRNET_NETWORK_INTERFACE_INPUT_ORIGIN-} == 'command line' ]]; then
            REPRO_EXPLICIT_INPUTS=NETWORK_INTERFACE
            REPRO_NETWORK_INTERFACE=${NMRNET_NETWORK_INTERFACE_INPUT-}
        fi
        for path in /sys/class/net/*; do
            name=${path##*/}
            if acquisition_interface_available "$name"; then choices+=("$name"); fi
        done
        choose NETWORK_INTERFACE "${choices[*]}"
    ) || return "$?"
    if [[ $selected != system ]] && ! acquisition_interface_available "$selected"; then
        printf 'Cannot acquire artifacts or packages: NETWORK_INTERFACE=%q is no longer available.\n' "$selected" >&2
        return 2
    fi
    interface=$selected
    export NMRNET_NETWORK_INTERFACE_INPUT=$interface
}
