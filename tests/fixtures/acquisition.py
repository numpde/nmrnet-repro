"""Model the acquisition adapter's result for host-caller tests without an engine."""


def write_worker_adapter(checkout):
    """Keep SDK internals out of tests for Net's input and output ownership."""
    (checkout / "tools/acquisition_run.sh").write_text(r'''#!/bin/bash
set -eu
receipt=
while [[ $1 != --image ]]; do
    case $1 in
        --offline) shift ;;
        --container-user) shift 2 ;;
        --retired-receipt) receipt=$2; shift 2 ;;
        *) exit 97 ;;
    esac
done
image=$2
shift 3
grants=()
while [[ $1 != -- ]]; do grants+=("$1"); shift; done
shift
client="$NMRNET_TEST_CHECKOUT/fixture-worker-client"
mkdir -m 700 -- "$client" "$client/config"
if docker --config "$client/config" --host "$NMRNET_DOCKER_ENDPOINT_INPUT" run "${grants[@]}" "$image" "$@"; then
    status=0
else
    status=$?
fi
if [[ ${FAKE_SCOPE_RETIRED:-yes} == yes && -v FAKE_RUN_STATUS ]]; then
    /bin/rm -rf -- "$client"
    printf '%s\n' "${FAKE_RETIREMENT_TEXT:-retired}" > "$receipt"
fi
exit "$status"
''')
