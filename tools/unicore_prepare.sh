#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 1 || ! $1 =~ ^(online|offline)$ ]]; then
    printf '%s\n' 'Usage: bash tools/unicore_prepare.sh {online|offline}' >&2
    exit 2
fi
source tools/wheelhouse_path.sh
select_wheelhouse
: "${NMRNET_UNICORE_OUTPUT_INPUT:?Set UNICORE_OUTPUT to a new retained output directory.}"
: "${NMRNET_WHEELHOUSE_PIN_INPUT:?Set WHEELHOUSE_PIN to an independent Wheelhouse release pin JSON.}"
: "${NMRNET_DOCKER_ENDPOINT_INPUT:?Select DOCKER_CONTEXT on the Make command line.}"
arguments=(--pool "$wheelhouse_directory" --output "$NMRNET_UNICORE_OUTPUT_INPUT"
    --endpoint "$NMRNET_DOCKER_ENDPOINT_INPUT" --tool-pin "$NMRNET_WHEELHOUSE_PIN_INPUT")
if [[ -v NMRNET_WHEELHOUSE_TOOL_INPUT && -n $NMRNET_WHEELHOUSE_TOOL_INPUT ]]; then
    arguments+=(--tool "$NMRNET_WHEELHOUSE_TOOL_INPUT")
fi
if [[ $1 == offline ]]; then arguments+=(--offline); fi
python3 -I -S -B host/prepare_unicore.py "${arguments[@]}"
