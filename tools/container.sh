#!/usr/bin/env bash
# Host orchestration only; repository Python runs in explicit contained lanes.
set -euo pipefail

readonly image='docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff'
readonly repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly caller_uid="$(id -u)"
readonly caller_gid="$(id -g)"

print_command=false
if [[ $# -gt 0 && "$1" == --print ]]; then
    print_command=true
    shift
fi
if [[ $# -ne 1 ]]; then
    printf '%s\n' 'Usage: bash tools/container.sh [--print] LANE; see make help for contained test, provider, repository and artifact lanes.' >&2
    exit 2
fi
readonly lane=$1

# Select only cases already admitted by this lane, before any engine work.
native_image_tests=(repository_checks.test_geometry_image repository_checks.test_inference_inputs
    repository_checks.test_build_inputs_port repository_checks.test_git_metadata repository_checks.test_inference_client_config
    repository_checks.test_engine_metadata_fixture repository_checks.test_source_closure.ImageSelectorDetectionTests
    repository_checks.quality.test_source_inventory)
if [[ ${NMRNET_TEST_PATTERN_INPUT_ORIGIN-undefined} == 'command line' ]]; then
    if [[ $lane != test/repository/native-images || ! ${NMRNET_TEST_PATTERN_INPUT-} =~ ^test_[A-Za-z0-9_]+\.py$ ]]; then
        printf '%s\n' 'Cannot select tests: TEST_PATTERN must name one test_<name>.py file in test/repository/native-images.' >&2
        exit 2
    fi
    selected_tests=()
    for test_entry in "${native_image_tests[@]}"; do
        if [[ .$test_entry. == *".${NMRNET_TEST_PATTERN_INPUT%.py}."* ]]; then
            selected_tests+=("$test_entry")
        fi
    done
    if [[ ${#selected_tests[@]} == 0 ]]; then
        printf 'Cannot select tests: TEST_PATTERN=%s has no cases in test/repository/native-images.\n' "$NMRNET_TEST_PATTERN_INPUT" >&2
        exit 2
    fi
    native_image_tests=("${selected_tests[@]}")
fi

source "$repository_root/tools/docker_client.sh"
source "$repository_root/make/bootstrap/acquisition/tools/inference_native.sh"
next_actions=

prepare_directory() {
    local directory="$1" preparation_status
    if [[ -L "$directory" || ( -e "$directory" && ! -d "$directory" ) ]]; then
        printf -v pending_diagnostic '%sCannot use artifact directory; expected a directory without a symlink: %s\n' "$pending_diagnostic" "$directory"
        exit 2
    fi
    if ! "$print_command"; then
        if mkdir -p -- "$directory" 2>/dev/null; then :; else
            preparation_status=$?
            printf -v pending_diagnostic '%sCannot prepare artifact directory at %q (status %s).\n' "$pending_diagnostic" "$directory" "$preparation_status"
            exit "$preparation_status"
        fi
    fi
}

require_source_directory() {
    if [[ ! -d "$repository_root/$1" || -L "$repository_root/$1" ]]; then
        printf -v pending_diagnostic '%sCannot run contained checks: %s must be a directory without a symlink.\n' "$pending_diagnostic" "$1"
        exit 2
    fi
}

image_input_directory=
image_run=
check_input_directory=
probe_directory=
artifact_run=
docker_client_directory=
pending_diagnostic=
inference_diagnostic=
inference_retirement_confirmed=true
inference_cancellation_status=0
caller_cancellation=0
network=none

begin_lane_run() {
    local operation=$1 profile=${2:-$lane} revision status
    if [[ $lane == test/repository/native-images && ${NMRNET_TEST_PATTERN_INPUT_ORIGIN-undefined} == 'command line' ]]; then
        profile+="/$NMRNET_TEST_PATTERN_INPUT"
    fi
    if "$print_command"; then
        artifact_run="$repository_root/tmp/20000101-000000-000000_$operation.in-progress"
        return
    fi
    source "$repository_root/tools/git_metadata.sh"
    revision=$(repository_git -C "$repository_root" rev-parse --verify 'HEAD^{commit}')
    if artifact_run=$(python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" begin \
        --operation "$operation" --profile "$profile" --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --revision "$revision" --output result.json); then :; else
        status=$?
        artifact_run=
        exit "$status"
    fi
}

map_worker_owner() {
    local receipt=$1 description=$2 mapping_status
    if "$print_command"; then
        worker_uid=MAPPED_UID worker_gid=MAPPED_GID
    else
        (umask 077; : > "$receipt")
        if controller_native "$description" untimed stdio \
            bash "$repository_root/tools/docker.sh" --pool-owner "$caller_uid:$caller_gid" map-owner "$image" \
            > "$receipt"; then mapping_status=0; else mapping_status=$?; fi
        pending_diagnostic+=$inference_diagnostic
        if [[ $inference_cancellation_status != 0 ]]; then exit "$inference_cancellation_status"; fi
        if ! "$inference_retirement_confirmed" || [[ $mapping_status != 0 ]]; then
            [[ $mapping_status != 0 ]] || mapping_status=1
            exit "$mapping_status"
        fi
        IFS=: read -r worker_uid worker_gid < "$receipt"
        [[ $worker_uid =~ ^[0-9]+$ && $worker_gid =~ ^[0-9]+$ ]] \
            && cmp -s "$receipt" <(printf '%s:%s\n' "$worker_uid" "$worker_gid") \
            || { printf '%s\n' 'Cannot run contained worker: mapped owner output is invalid.' >&2; exit 2; }
    fi
}

publish_lane_run() {
    local facts=$1 status=0
    if container_native 'workflow output publication' untimed discard bash -eu -c '
        root=$1 directory=$2 facts=$3
        umask 077
        printf "%s\n" "$facts" > "$directory/result.json"
        exec python3 -B "$root/make/bootstrap/acquisition/tools/work.py" --root "$root" complete "$directory"
    ' bash "$repository_root" "$artifact_run" "$facts"; then :; else status=$?; fi
    pending_diagnostic+=$inference_diagnostic
    if [[ $status != 0 ]]; then exit "$status"; fi
    artifact_run=${artifact_run%.in-progress}
    if [[ -n $check_input_directory ]]; then check_input_directory="$artifact_run/inputs/repository"; fi
    if [[ -n $probe_directory ]]; then probe_directory="$artifact_run/outputs"; fi
}

prepare_archive_run() {
    local name capture_status
    local -a sources=(tools/artifacts.py tools/container_guard.py artifacts/release.json)
    if [[ $lane == extract ]]; then sources+=("artifacts/${archive%.zip}.selection.json"); fi
    for name in "${sources[@]}"; do
        if [[ ! -f $repository_root/$name || -L $repository_root/$name ]]; then
            printf 'Cannot capture archive input: require a regular file without a symlink at %s.\n' "$repository_root/$name" >&2
            exit 2
        fi
    done
    begin_lane_run "weights-$lane" "$archive"
    if "$print_command"; then return; fi
    umask 077
    if (
        set -e
        mkdir -- "$artifact_run/inputs/tools" "$artifact_run/inputs/artifacts" || exit "$?"
        for name in "${sources[@]}"; do
            cp -- "$repository_root/$name" "$artifact_run/inputs/$name" || exit "$?"
            chmod 600 -- "$artifact_run/inputs/$name" || exit "$?"
        done
    ); then :; else
        capture_status=$?
        # No archive worker has been dispatched; partial host capture is settled.
        python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" \
            fail "$artifact_run" --exit-status "$capture_status"
        exit "$capture_status"
    fi
    printf 'Archive workflow: %s\n' "$artifact_run" >&2
}

publish_archive_run() {
    local output="data/archives/$archive" facts
    if [[ $lane == extract ]]; then output="data/prepared/${archive%.zip}/provenance.json"; fi
    if [[ ! -f $repository_root/$output || -L $repository_root/$output ]]; then
        python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" \
            fail "$artifact_run" --exit-status 2
        artifact_run=${artifact_run%.in-progress}.failed
        printf -v pending_diagnostic 'Cannot publish archive workflow: expected verified output at %s; retain %s.\n' \
            "$repository_root/$output" "$artifact_run"
        exit 2
    fi
    printf -v facts '{"action":"%s","archive":"%s","durable_output":"%s","log":"logs/artifacts.log"}' "$lane" "$archive" "$output"
    publish_lane_run "$facts"
    next_actions=$(printf 'Workflow record: %s/result.json\nOutput log: %s/logs/artifacts.log\n%s' "$artifact_run" "$artifact_run" "$next_actions")
}

checker_image() {
    local inspect_status metadata_status
    if "$print_command"; then
        checker_image_id=CHECKER_IMAGE_ID_FROM_RECORD
        return
    fi
    source "$repository_root/tools/image_lifecycle.sh"
    image_lifecycle_lock shared
    checker_image_id=$(python3 -B "$repository_root/make/images.py" selected --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --profile checker)
    if image_input_directory=$(mktemp -d 2>/dev/null); then :; else
        metadata_status=$?
        image_input_directory=
        printf -v pending_diagnostic '%sCannot inspect checker image: private receipt directory creation failed (status %s); no private cause receipt was established.\n' \
            "$pending_diagnostic" "$metadata_status"
        exit "$metadata_status"
    fi
    # Native receipts stay as bytes. Capture files are private (0700 directory,
    # 0600 files), with a 4 KiB per-file limit and a bounded inspect deadline.
    if container_native 'checker image inspection' 10 discard bash -eu -c '
        directory=$1; shift
        umask 077
        ulimit -f 4
        : > "$directory/observed-id"
        : > "$directory/diagnostic"
        exec "$@" > "$directory/observed-id" 2> "$directory/diagnostic"
    ' bash "$image_input_directory" "${engine[@]}" image inspect --format '{{.Id}}' "$checker_image_id"; then inspect_status=0; else inspect_status=$?; fi
    pending_diagnostic+=$inference_diagnostic
    if ! "$inference_retirement_confirmed"; then exit "$inspect_status"; fi
    if [[ $inspect_status != 0 ]]; then
        printf -v pending_diagnostic '%sCannot run repository checks: checker image inspection failed (status %s); run make build PROFILE=checker if the recorded image is unavailable.\n' "$pending_diagnostic" "$inspect_status"
    elif ! cmp -s -- "$image_input_directory/observed-id" <(printf '%s\n' "$checker_image_id" 2>/dev/null) 2>/dev/null; then
        inspect_status=2
        printf -v pending_diagnostic '%s%s\n' "$pending_diagnostic" 'Cannot run repository checks: observed checker image identity differs from its byte-exact immutable record.'
    else
        return 0
    fi
    # The failed inspection is retired. Keep its private cause for the operator,
    # as failed client preparation does; it is no longer runtime cleanup input.
    printf -v pending_diagnostic '%sChecker image inspection receipts retained at %q.\n' "$pending_diagnostic" "$image_input_directory"
    image_input_directory=
    exit "$inspect_status"
}

cleanup_launcher() {
    local status=$? removal_status=0 cancelled=0
    local native_cancellation=$inference_cancellation_status
    trap - EXIT
    trap 'cancelled=129' HUP
    trap 'cancelled=130' INT
    trap 'cancelled=143' TERM
    if [[ $native_cancellation != 0 ]]; then status=$native_cancellation; fi
    if [[ $caller_cancellation != 0 ]]; then status=$caller_cancellation; fi
    if [[ $cancelled != 0 ]]; then status=$cancelled; fi
    if [[ $status != 0 && $artifact_run == *.in-progress && -d $artifact_run && ! -L $artifact_run ]] \
        && "$inference_retirement_confirmed" \
        && [[ -f $artifact_run/inputs/acquisition-retired && ! -L $artifact_run/inputs/acquisition-retired ]] \
        && cmp -s -- "$artifact_run/inputs/acquisition-retired" <(printf 'retired\n'); then
        # The worker is retired. Finish this small host metadata transaction
        # before honoring further signals, including signals sent to our group.
        trap '' HUP INT TERM
        if python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" \
            fail "$artifact_run" --exit-status "$status"; then
            artifact_run=${artifact_run%.in-progress}.failed
        else
            removal_status=$?
            printf -v pending_diagnostic '%sFailed-run processing for %s returned status %s; original worker status %s retained.\n' \
                "$pending_diagnostic" "$artifact_run" "$removal_status" "$status"
        fi
        trap 'cancelled=129' HUP
        trap 'cancelled=130' INT
        trap 'cancelled=143' TERM
    fi
    if "$inference_retirement_confirmed"; then
        if [[ -n "$image_input_directory" && -z "$image_run" ]]; then
            if rm -rf -- "$image_input_directory" 2>/dev/null; then image_input_directory=; else
                removal_status=$?
                printf -v pending_diagnostic '%sCannot confirm checker image receipt removal; attempted path %q (status %s).\n' "$pending_diagnostic" "$image_input_directory" "$removal_status"
                if [[ $status == 0 ]]; then status=$removal_status; fi
            fi
        fi
        if docker_client_cleanup 2>/dev/null; then :; else
            removal_status=$?
            printf -v pending_diagnostic '%sCannot confirm Docker client configuration removal; attempted path %q (status %s).\n' "$pending_diagnostic" "$docker_client_directory" "$removal_status"
            if [[ $status == 0 ]]; then status=$removal_status; fi
        fi
    fi
    trap 'caller_cancellation=129; exit 129' HUP
    trap 'caller_cancellation=130; exit 130' INT
    trap 'caller_cancellation=143; exit 143' TERM
    if [[ $cancelled != 0 ]]; then exit "$cancelled"; fi
    if [[ $caller_cancellation != 0 ]]; then exit "$caller_cancellation"; fi
    if [[ $native_cancellation != 0 ]]; then exit "$native_cancellation"; fi
    if "$print_command" || [[ $network == host ]]; then
        # Preview and pre-dispatch download validation own no runtime client.
        printf '%s' "$pending_diagnostic" >&2
    elif ! "$inference_retirement_confirmed"; then
        # Unknown retirement forbids another owner. Direct reporting keeps its
        # separate blocked-stderr limit; all owned resources remain untouched.
        printf '%s' "$pending_diagnostic" >&2
        printf 'Cannot confirm contained client or wheel-container retirement; owned state retained at %q, %q, %q and %q.\n' "$docker_client_directory" "$image_input_directory" "$check_input_directory" "$probe_directory" >&2
    elif [[ -n "$pending_diagnostic" ]]; then
        # Consume the payload before the reporter resets its result. It owns
        # its new fact: exit immediately, with no cleanup, retry or raw fallback.
        if container_native 'contained cleanup reporting' untimed stdio bash -eu -c \
            'printf "%s" "$1" >&2' bash "$pending_diagnostic"; then :; else
            local report_status=$?
            if [[ $inference_cancellation_status != 0 ]]; then status=$inference_cancellation_status
            elif [[ $status == 0 ]]; then status=$report_status; fi
        fi
    fi
    if [[ $status == 0 && $print_command == false && -n $next_actions ]]; then
        if report_next_actions "$next_actions"; then :; else status=$?; fi
    fi
    exit "$status"
}

trap cleanup_launcher EXIT
trap 'caller_cancellation=129; exit 129' HUP
trap 'caller_cancellation=130; exit 130' INT
trap 'caller_cancellation=143; exit 143' TERM

case "$1" in
    test/integration/wheelhouse/acquisition)
        source "$repository_root/tools/wheelhouse_path.sh"
        select_wheelhouse
        require_wheelhouse_pool
        ;;
    test/unit/provider/image|test/unit/provider/api-client) ;;
    geometry/image/build|test/integration/rdkit-runtime|test/integration/native-geometry-worker|test/integration/native-smiles-worker|provider/image/build|test/integration/provider-core*|test|test/unit/provider*|test/unit/smiles*|test/unit/bond-distances|test/unit/prediction-input|test/unit/baseline-*)
        source "$repository_root/tools/wheelhouse_path.sh"
        select_wheelhouse
        require_wheelhouse_pool
        if [[ $print_command == false ]]; then lock_wheelhouse shared; fi
        ;;
esac

case "$1" in
    provider/image/build)
        if ! "$print_command"; then
            source "$repository_root/tools/image_lifecycle.sh"
            image_lifecycle_lock shared
        fi
        build_kind=${1%%/*}
        if [[ "$caller_uid" == 0 || "$caller_gid" == 0 || "$repository_root" == *','* || "$repository_root" == *$'\n'* || "$repository_root" == *$'\r'* ]]; then
            printf -v pending_diagnostic '%s\n' 'Provider image builds require a nonzero UID/GID and a repository path without commas or line breaks.'
            exit 2
        fi
        for directory in tools requirements containers "containers/$build_kind"; do
            require_source_directory "$directory"
        done
        if [[ $build_kind == provider ]]; then
            require_source_directory nmrnet_provider
            require_source_directory nmrnet_inference
        fi
        if "$print_command"; then docker_client_prepare print || { printf '%s' "$docker_client_diagnostic" >&2; exit 2; }
        elif docker_client_prepare run; then :
        else
            preparation_status=$?; pending_diagnostic+=$docker_client_diagnostic; exit "$preparation_status"
        fi
        source "$repository_root/tools/${build_kind}_image.sh"
        "build_${build_kind}_image"
        exit
        ;;
    geometry/image/build)
        if ! "$print_command"; then
            source "$repository_root/tools/image_lifecycle.sh"
            image_lifecycle_lock shared
        fi
        if [[ "$caller_uid" == 0 || "$caller_gid" == 0 || "$repository_root" == *','* || "$repository_root" == *$'\n'* || "$repository_root" == *$'\r'* ]]; then
            printf -v pending_diagnostic '%s\n' 'RDKit image builds require a nonzero UID/GID and a repository path without commas or line breaks.'
            exit 2
        fi
        for directory in tools requirements containers containers/geometry; do
            require_source_directory "$directory"
        done
        if "$print_command"; then docker_client_prepare print || { printf '%s' "$docker_client_diagnostic" >&2; exit 2; }
        elif docker_client_prepare run; then :
        else
            preparation_status=$?; pending_diagnostic+=$docker_client_diagnostic; exit "$preparation_status"
        fi
        source "$repository_root/tools/geometry_image.sh"
        build_geometry_image
        exit
        ;;
    download-base-image)
        # Explicit bootstrap exception: the daemon pulls the same pinned base
        # used below; NETWORK_INTERFACE still governs package/artifact acquisition.
        # https://docs.docker.com/reference/cli/docker/image/pull/#pull-an-image-by-digest-immutable-identifier
        # https://docs.docker.com/engine/daemon/proxy/
        if "$print_command"; then
            docker_client_prepare print || { printf '%s' "$docker_client_diagnostic" >&2; exit 2; }
            printf '%q ' "${engine[@]}" image pull "$image"; printf '\n'
            exit
        fi
        if docker_client_prepare run; then :; else
            preparation_status=$?
            pending_diagnostic+=$docker_client_diagnostic
            exit "$preparation_status"
        fi
        if container_native 'Python base image download' untimed stdio "${engine[@]}" image pull "$image"; then download_status=0; else download_status=$?; fi
        pending_diagnostic+=$inference_diagnostic
        if [[ "$download_status" != 0 ]]; then
            printf -v pending_diagnostic '%sPython base image download did not finish successfully (status %s). Docker may retain layers or finish the download after its client stops. Retry make packages/base-images/python/download; no image removal was attempted.\n' \
                "$pending_diagnostic" "$download_status"
        else
            source "$repository_root/tools/operator_guidance.sh"
            next_actions=$(next_make_command 'To build the inference image, acquire its dependencies next if needed:' packages/wheelhouse)
        fi
        exit "$download_status"
        ;;
    test/integration/wheelhouse/acquisition|test/unit/provider/api-stage|test/unit/provider/api-client|test/unit/provider/result|\
    test/unit/provider/image|test/integration/provider-runtime|test/integration/native-smiles-worker|test/unit/smiles-worker|test/unit/smiles-protocol|test/integration/smiles-generator|test/integration/native-geometry-worker|test/integration/sdf-reader|test/integration/mol-reader|test/integration/rdkit-worker|test/integration/rdkit-runtime|test/unit/packages|test/unit/packages/wheelhouse|test/unit/packages/images|test/integration/provider-core|test/integration/provider-core/prepared-identity|test/integration/provider-core/uploads|test/integration/provider-core/smiles|test/integration/provider-core/pasted|test/integration/provider-core/output|test/integration/provider-core/interpreter|test/integration/provider-core/lifecycle|test/integration/provider-core/runtime|test/integration/provider-core/runner|test/integration/provider-core/native-factory|test/integration/provider-core/admission|test/integration/provider-core/service|test/integration/provider-core/recovery|test/integration/provider-core/interpreter-ambiguity|test/integration/provider-core/process|test/integration/provider-core/config|test/integration/provider-core/compose|test/integration/provider-core/delivery|test|test/unit/provider|test/unit/provider/pdb|test/unit/provider/mol2|test/unit/provider-geometry-worker|test/unit/provider/worker-startup|test/unit/provider/host|test/unit/bond-distances|test/unit/prediction-input|test/unit/baseline-prepare|test/unit/baseline-run|test/unit/baseline-model|test/unit/baseline-launcher|test/repository|test/repository/acquisition|test/repository/native-images|test/repository/wheelhouse|test/repository/provider|test/repository/documentation|test/repository/operator-inputs|test/repository/no-default|test/repository/lint|probe|download|check|inspect|extract)
        if [[ "$caller_uid" == 0 || "$caller_gid" == 0 ]]; then
            printf '%s\n' 'Contained lanes require a nonzero host UID and GID.' >&2
            exit 2
        fi
        if [[ "$repository_root" == *','* || "$repository_root" == *$'\n'* || "$repository_root" == *$'\r'* ]]; then
            printf '%s\n' 'Repository path cannot contain commas or line breaks in Docker bind mounts.' >&2
            exit 2
        fi
        if [[ "$1" == download ]]; then
            source "$repository_root/tools/acquisition_interface.sh"
            select_acquisition_interface
        fi
        if [[ "$1" == download || "$1" == check || "$1" == inspect || "$1" == extract ]]; then
            # Make owns public input origin and hands over only its literal
            # value alias. Ambient ARCHIVE must not select an archive action.
            if [[ ! -v NMRNET_ARCHIVE_INPUT ]] || [[ ! "$NMRNET_ARCHIVE_INPUT" =~ ^[A-Za-z0-9_.-]+\.zip$ ]]; then
                printf '%s\n' 'Select an archive on the make command line, for example make weights/check ARCHIVE=weight.zip.' >&2
                exit 2
            fi
            archive="$NMRNET_ARCHIVE_INPUT"
            source "$repository_root/tools/operator_guidance.sh"
            case "$1" in
                download|check) next_actions=$(next_make_command 'Next, extract the declared members if not already extracted:' weights/extract "ARCHIVE=$archive") ;;
                inspect) next_actions=$(next_make_command 'To extract the declared members, if needed:' weights/extract "ARCHIVE=$archive") ;;
                extract)
                    case "$archive" in
                        weight.zip|checkpoints.zip)
                            if [[ $archive == weight.zip ]]; then other_archive=checkpoints.zip; else other_archive=weight.zip; fi
                            next_actions=$(next_make_command 'If the other model archive is not yet prepared, acquire it next:' weights/download "ARCHIVE=$other_archive"; \
                                printf '%s\n' 'Once weight.zip and checkpoints.zip are both extracted, finish the images and service configuration:' \
                                '  https://numpde.github.io/nmrnet-repro/provider.html#provider-startup-configuration') ;;
                        data.zip)
                            next_actions=$(next_make_command 'For baseline reproduction, after weight.zip is also extracted:' baseline/prepare) ;;
                    esac ;;
            esac
            if [[ $1 == download ]]; then
                next_actions=$(printf 'Verified archive available at %s/data/archives/%s\n' "$repository_root" "$archive"; printf '%s\n' "$next_actions")
            elif [[ $1 == extract ]]; then
                next_actions=$(printf 'Extracted members to %s/data/prepared/%s/\n' "$repository_root" "${archive%.zip}"; printf '%s\n' "$next_actions")
            fi
            if [[ "$1" == download ]]; then
                network=host
                prepare_directory "$repository_root/data"
                prepare_directory "$repository_root/data/archives"
            elif [[ -L "$repository_root/data" || -L "$repository_root/data/archives" || ! -d "$repository_root/data/archives" ]]; then
                printf '%s\n' 'Cannot read archives: data/archives must be an existing directory without symlinks.' >&2
                exit 2
            fi
            if [[ "$1" == extract ]]; then
                selection="$repository_root/artifacts/${archive%.zip}.selection.json"
                if [[ ! -f "$selection" || -L "$selection" ]]; then
                    printf 'Cannot extract %s: expected a regular selection declaration at %s.\n' "$archive" "$selection" >&2
                    exit 2
                fi
                prepare_directory "$repository_root/data/prepared"
            fi
        fi
        if [[ "$network" == host ]]; then
            prepare_archive_run
        else
            if "$print_command"; then docker_client_prepare print || { printf '%s' "$docker_client_diagnostic" >&2; exit 2; }
            elif docker_client_prepare run; then :
            else
                preparation_status=$?
                pending_diagnostic+=$docker_client_diagnostic
                exit "$preparation_status"
            fi
        fi
        worker_image=$image
        worker_app=()
        worker_grants=(--read-only --env NMRNET_IN_CONTAINER=1)
        worker_grants+=(--cap-drop ALL
            --security-opt no-new-privileges:true
            --cpus 2 --memory 512m --memory-swap 512m --pids-limit 64
            --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m
            --workdir /workspace)
        if [[ "$1" == test/unit/provider/result || "$1" == test || "$1" == test/unit/provider || "$1" == test/unit/provider-geometry-worker || "$1" == test/unit/provider/worker-startup || "$1" == test/unit/provider/host || "$1" == test/unit/bond-distances || "$1" == test/unit/prediction-input || "$1" == test/unit/baseline-prepare || "$1" == test/unit/baseline-run || "$1" == test/unit/baseline-model || "$1" == test/unit/baseline-launcher || "$1" == test/repository || "$1" == test/repository/acquisition || "$1" == test/repository/documentation || "$1" == test/repository/operator-inputs || "$1" == test/repository/native-images || "$1" == test/repository/wheelhouse || "$1" == test/repository/provider || "$1" == test/repository/no-default || "$1" == test/repository/lint ]]; then
            # Native cancellation probes retire whole process groups. An init
            # process reaps orphaned descendants; Python as PID 1 would retain
            # zombies until the fixed 64-process budget was exhausted.
            worker_grants+=(--init)
        fi
        case "$1" in
            test/unit/provider/api-stage)
                for directory in tools tests/integration/provider_runtime tests/integration/provider_core; do require_source_directory "$directory"; done
                source "$repository_root/tools/provider_image.sh"
                require_provider_image
                worker_grants+=(--init --entrypoint /opt/provider/environment/bin/python --env PYTHONPATH=/fixture
                    --env PROVIDER_CORE_IN_CONTAINER=1 --tmpfs /fixture:rw,nosuid,nodev,noexec,size=16m
                    --mount "type=bind,src=$repository_root/tools/provider_consumer_tests.py,dst=/fixture/support.py,readonly"
                    --mount "type=bind,src=$repository_root/requirements/provider-core-release.json,dst=/fixture/core-release.json,readonly"
                    --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/binding_inputs.py,dst=/fixture/binding_inputs.py,readonly"
                    --mount "type=bind,src=$repository_root/config/provider.toml.example,dst=/fixture/provider.toml.example,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/stage_api_config.py,dst=/fixture/stage_api_config.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/interpreter_fragment.py,dst=/fixture/interpreter_fragment.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/materialize_api_config.py,dst=/fixture/materialize_api_config.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/normative/test_stage_api_config.py,dst=/fixture/test_stage_api_config_normative.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/adversarial/test_stage_api_config.py,dst=/fixture/test_stage_api_config_adversarial.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/staging_test_ports.py,dst=/fixture/staging_test_ports.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_core/config_ports.py,dst=/fixture/config_ports.py,readonly")
                worker_image="$provider_image_id"
                worker_app+=(-I -B /fixture/support.py fixture
                    --release /fixture/core-release.json --pool /wheelhouse --target /fixture --module unittest --
                    -v test_stage_api_config_normative test_stage_api_config_adversarial)
                ;;
            test/unit/provider/api-client)
                for directory in tools tests/integration/provider_runtime; do require_source_directory "$directory"; done
                [[ -v NMRNET_API_CLIENT_IMAGE_INPUT && $NMRNET_API_CLIENT_IMAGE_INPUT =~ ^sha256:[0-9a-f]{64}$ ]] || {
                    pending_diagnostic+='API client tests require explicit API_CLIENT_IMAGE as an immutable local image ID. '
                    exit 2
                }
                api_test_image=$NMRNET_API_CLIENT_IMAGE_INPUT
                worker_grants+=(--init --entrypoint /usr/local/bin/python --env PYTHONPATH=/fixture
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/api_prediction.py,dst=/fixture/api_prediction.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/normative/test_api_prediction.py,dst=/fixture/test_api_prediction_normative.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/adversarial/test_api_prediction.py,dst=/fixture/test_api_prediction_adversarial.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/prediction_test_ports.py,dst=/fixture/prediction_test_ports.py,readonly"
                    --mount "type=bind,src=$repository_root/tests/fixtures/preparation/normative/butane_conformers.sdf,dst=/fixture/butane_conformers.sdf,readonly"
                    --mount "type=bind,src=$repository_root/tests/fixtures/preparation/smiles.json,dst=/fixture/smiles.json,readonly"
                    --mount "type=bind,src=$repository_root/tests/fixtures/preparation/expected.json,dst=/fixture/expected.json,readonly"
                    --mount "type=bind,src=$repository_root/tests/fixtures/preparation/normative/atom_order.xyz,dst=/fixture/atom_order.xyz,readonly"
                    --mount "type=bind,src=$repository_root/tools/container_guard.py,dst=/fixture/tools/container_guard.py,readonly")
                worker_image="$api_test_image"
                worker_app+=(-B -m unittest -v test_api_prediction_normative test_api_prediction_adversarial)
                ;;
            test/unit/provider/image)
                worker_grants+=(--mount "type=bind,src=$repository_root/host,dst=/workspace/host,readonly")
                for directory in tools tests requirements make; do require_source_directory "$directory"; done
                if [[ ! -f "$repository_root/Makefile" || -L "$repository_root/Makefile" ]]; then
                    printf -v pending_diagnostic '%s\n' 'Cannot check provider image commands: Makefile must be a regular file without a symlink.'
                    exit 2
                fi
                checker_image
                worker_grants+=(--init
                    --mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/tests,dst=/workspace/tests,readonly"
                    --mount "type=bind,src=$repository_root/make,dst=/workspace/make,readonly"
                    --mount "type=bind,src=$repository_root/Makefile,dst=/workspace/Makefile,readonly")
                worker_image="$checker_image_id"
                worker_app+=(python3 -B -m unittest -v
                    tests.unit.normative.test_provider_image tests.unit.adversarial.test_provider_image)
                ;;
            test/integration/provider-runtime)
                for directory in tools tests/integration/provider_runtime; do require_source_directory "$directory"; done
                source "$repository_root/tools/provider_image.sh"
                require_provider_image
                worker_grants+=(--init --entrypoint /opt/provider/environment/bin/python
                    --mount "type=bind,src=$repository_root/tests/integration/provider_runtime,dst=/provider-tests,readonly"
                    --mount "type=bind,src=$repository_root/requirements/provider-core-release.json,dst=/input/provider-core-release.json,readonly"
                    --workdir /tmp)
                worker_image="$provider_image_id"
                worker_app+=(-I -B -m unittest discover -s /provider-tests -p test_runtime.py -v)
                ;;
            test/integration/rdkit-worker|test/integration/mol-reader|test/integration/sdf-reader|test/integration/smiles-generator|test/integration/native-smiles-worker|test/integration/native-geometry-worker)
                for directory in tools tests tests/integration tests/integration/rdkit_runtime requirements; do
                    require_source_directory "$directory"
                done
                if [[ ! -f "$repository_root/requirements/preparation.lock" || -L "$repository_root/requirements/preparation.lock" ]]; then
                    printf -v pending_diagnostic '%s\n' 'Cannot check the RDKit image: requirements/preparation.lock must be a regular file without a symlink.'
                    exit 2
                fi
                source "$repository_root/tools/geometry_image.sh"
                require_geometry_image
                worker_grants+=(--init
                    --mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/rdkit_runtime,dst=/native-tests,readonly"
                    --mount "type=bind,src=$repository_root/requirements/preparation.lock,dst=/input/preparation.lock,readonly")
                if [[ "$1" != test/integration/rdkit-worker ]]; then
                    for directory in nmrnet_provider nmrnet_inference tests/fixtures tests/fixtures/preparation; do
                        require_source_directory "$directory"
                    done
                    case "$1" in
                        test/integration/mol-reader) native_suite=mol ;;
                        test/integration/sdf-reader) native_suite=sdf ;;
                        test/integration/smiles-generator) native_suite=smiles ;;
                        test/integration/native-smiles-worker) native_suite=smiles_worker ;;
                        test/integration/native-geometry-worker) native_suite=geometry_worker ;;
                    esac
                    if [[ "$native_suite" == geometry_worker || "$native_suite" == smiles_worker ]]; then
                        worker_grants+=(--mount "type=bind,src=$repository_root/requirements/provider-core-release.json,dst=/input/provider-core-release.json,readonly"
                            --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly")
                    fi
                    worker_grants+=(--mount "type=bind,src=$repository_root/nmrnet_provider,dst=/workspace/nmrnet_provider,readonly"
                        --mount "type=bind,src=$repository_root/nmrnet_inference,dst=/workspace/nmrnet_inference,readonly"
                        --mount "type=bind,src=$repository_root/tests/fixtures/preparation,dst=/geometry-fixtures,readonly")
                worker_image="$geometry_image_id"
                worker_app+=(/opt/rdkit/environment/bin/python -B -m tools.rdkit_runtime_tests "$native_suite")
                else
                    worker_image="$geometry_image_id"
                worker_app+=(/opt/rdkit/environment/bin/python -B -m tools.rdkit_runtime_tests runtime)
                fi
                ;;
            test/integration/rdkit-runtime)
                for directory in tools tests tests/integration tests/integration/rdkit_runtime requirements; do
                    require_source_directory "$directory"
                done
                if [[ ! -f "$repository_root/requirements/preparation.lock" || -L "$repository_root/requirements/preparation.lock" ]]; then
                    printf -v pending_diagnostic '%s%s\n' "$pending_diagnostic" 'Cannot test RDKit dependencies: requirements/preparation.lock must be a regular file without a symlink.'
                    exit 2
                fi
                checker_image
                worker_grants+=(--init --tmpfs /runtime:rw,nosuid,nodev,exec,size=512m
                    --mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/rdkit_runtime,dst=/native-tests,readonly"
                    --mount "type=bind,src=$repository_root/requirements/preparation.lock,dst=/input/preparation.lock,readonly"
                    --mount "type=bind,src=$wheelhouse_directory,dst=/runtime-deps,readonly")
                worker_image="$checker_image_id"
                worker_app+=(python3 -B -m tools.rdkit_runtime_tests temporary)
                ;;
            test/integration/wheelhouse/acquisition)
                for directory in tools host tests requirements; do require_source_directory "$directory"; done
                checker_image
                worker_grants+=(--init
                    --mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/host,dst=/workspace/host,readonly"
                    --mount "type=bind,src=$repository_root/tests,dst=/workspace/tests,readonly"
                    --mount "type=bind,src=$repository_root/requirements,dst=/input,readonly"
                    --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly")
                worker_image="$checker_image_id"
                worker_app+=(python3 -B -m unittest -v tests.integration.shared_acquisition)
                ;;
            test/unit/packages|test/unit/packages/wheelhouse|test/unit/packages/images)
                require_source_directory tools
                require_source_directory tests
                require_source_directory make
                checker_image
                package_test_image=$checker_image_id
                if [[ "$1" == test/unit/packages/images ]]; then
                    worker_grants+=(--mount "type=bind,src=$repository_root/Makefile,dst=/workspace/Makefile,readonly"
                        --mount "type=bind,src=$repository_root/artifacts/release.json,dst=/workspace/artifacts/release.json,readonly"
                        --mount "type=bind,src=$repository_root/repository_checks,dst=/workspace/repository_checks,readonly")
                fi
                if [[ "$1" == test/unit/packages/wheelhouse ]]; then
                    require_source_directory requirements
                    require_source_directory containers/packages
                    worker_grants+=(--mount "type=bind,src=$repository_root/requirements,dst=/workspace/requirements,readonly"
                        --mount "type=bind,src=$repository_root/containers/packages/Dockerfile.lock,dst=/workspace/containers/packages/Dockerfile.lock,readonly")
                fi
                worker_grants+=(--init
                    --mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/host,dst=/workspace/host,readonly"
                    --mount "type=bind,src=$repository_root/tests,dst=/workspace/tests,readonly"
                    --mount "type=bind,src=$repository_root/make,dst=/workspace/make,readonly")
                worker_image="$package_test_image"
                worker_app+=(python3 -B -m unittest -v)
                if [[ "$1" == test/unit/packages/images ]]; then
                    worker_app+=(tests.test_image_retirement tests.test_docker_client tests.test_weights_workflow tests.test_artifacts
                        tests.unit.normative.test_provider_prepare tests.unit.adversarial.test_provider_prepare
                        tests.test_launcher
                        tests.test_acquisition_run
                        tests.test_checker_launcher
                        tests.operator.normative.test_build_selection
                        tests.operator.normative.test_runtime_outputs tests.test_acquisition_bootstrap)
                elif [[ "$1" == test/unit/packages/wheelhouse ]]; then
                    worker_app+=(tests.test_acquisition_wheelhouse tests.test_acquisition_run
                        tests.test_wheelhouse tests.test_wheelhouse_acquire tests.test_wheelhouse_launcher
                        tests.test_checker
                        tests.test_checker_launcher.CheckerLauncherTests.test_actual_operation_deadlines_stop_client_before_checker_teardown
                        tests.test_checker_launcher.CheckerLauncherTests.test_resume_stage_requires_an_explicit_valid_download_selector
                        tests.test_checker_launcher.CheckerLauncherTests.test_checker_uses_mapped_owner_and_refuses_unverified_mapping
                        tests.test_checker_launcher.CheckerLauncherTests.test_failed_captured_verification_retains_borrowed_inputs
                        tests.test_checker_launcher.CheckerLauncherTests.test_check_preview_is_offline_readonly_and_download_only_writes_owned_stage
                        tests.test_checker_launcher.CheckerLauncherTests.test_offline_build_retains_consumed_bytes_and_records_observed_id
                        tests.test_checker_launcher.CheckerLauncherTests.test_build_failure_and_wrong_observed_id_preserve_predecessor_and_captured_inputs
                        tests.test_inference_image tests.test_unicore_preparation tests.test_git_stream_sources
                        tests.unit.normative.test_wheelhouse_path tests.unit.adversarial.test_wheelhouse_path
                        tests.unit.normative.test_wheel_pool)
                else
                    worker_app+=(tests.test_package_lock tests.test_wheelhouse tests.test_guarded_tooling)
                fi
                ;;
            test/integration/provider-core|test/integration/provider-core/*)
                for directory in tools requirements nmrnet_provider nmrnet_inference tests/integration/provider_core; do
                    require_source_directory "$directory"
                done
                worker_grants+=(--mount "type=bind,src=$repository_root/nmrnet_provider,dst=/consumer/nmrnet_provider,readonly"
                    --mount "type=bind,src=$repository_root/nmrnet_inference,dst=/consumer/nmrnet_inference,readonly"
                    --mount "type=bind,src=$repository_root/tools,dst=/consumer/tools,readonly"
                    --mount "type=bind,src=$repository_root/tests/integration/provider_core,dst=/consumer-tests,readonly")
                if [[ "$1" == test/integration/provider-core || "$1" == test/integration/provider-core/uploads ]]; then
                    require_source_directory tests/fixtures
                    require_source_directory tests/fixtures/preparation
                    require_source_directory tests/fixtures/preparation/normative
                    for fixture in normative/mixed_records.xyz expected.json; do
                        if [[ ! -f "$repository_root/tests/fixtures/preparation/$fixture" || -L "$repository_root/tests/fixtures/preparation/$fixture" ]]; then
                            printf -v pending_diagnostic '%sCannot test Upload preparation: expected a regular fixture at %s.\n' "$pending_diagnostic" "$fixture"
                            exit 2
                        fi
                    done
                    worker_grants+=(--mount "type=bind,src=$repository_root/tests/fixtures/preparation/normative/mixed_records.xyz,dst=/fixtures/mixed_records.xyz,readonly"
                        --mount "type=bind,src=$repository_root/tests/fixtures/preparation/expected.json,dst=/fixtures/expected.json,readonly")
                fi
                if [[ "$1" == test/integration/provider-core || "$1" == test/integration/provider-core/lifecycle ]]; then
                    require_source_directory tests/fixtures/preparation
                    worker_grants+=(--mount "type=bind,src=$repository_root/tests/fixtures/preparation,dst=/fixtures/preparation,readonly")
                fi
                if [[ "$1" == test/integration/provider-core || "$1" == test/integration/provider-core/interpreter-ambiguity ]]; then
                    for probe_input in tests/integration/provider_runtime/interpreter_ambiguity.py tests/fixtures/preparation/interpreter_ambiguity.json tests/fixtures/preparation/interpreter_formats.json; do
                        if [[ ! -f "$repository_root/$probe_input" || -L "$repository_root/$probe_input" ]]; then
                            printf -v pending_diagnostic '%sCannot test the interpreter probe: expected a regular authored input.\n' "$pending_diagnostic"
                            exit 2
                        fi
                        probe_target=/consumer/${probe_input##*/}
                        if [[ $probe_input == *.json ]]; then probe_target=/fixture/${probe_input##*/}; fi
                        worker_grants+=(--mount "type=bind,src=$repository_root/$probe_input,dst=$probe_target,readonly")
                    done
                fi
                if [[ "$1" == test/integration/provider-core/interpreter-ambiguity ]]; then
                    worker_grants+=(--mount "type=bind,src=$repository_root/tests/integration/provider_runtime/binding_inputs.py,dst=/consumer/binding_inputs.py,readonly")
                fi
                if [[ "$1" == test/integration/provider-core/compose || "$1" == test/integration/provider-core ]]; then
                    require_source_directory tests/fixtures/scientific_inputs
                    worker_grants+=(--mount "type=bind,src=$repository_root/tests/fixtures/scientific_inputs,dst=/fixture/scientific_inputs,readonly"
                        --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/compose_peer.py,dst=/consumer/compose_peer.py,readonly"
                        --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/compose_peer_runtime.py,dst=/consumer/compose_peer_runtime.py,readonly"
                        --mount "type=bind,src=$repository_root/tests/integration/provider_runtime/binding_inputs.py,dst=/consumer/binding_inputs.py,readonly"
                        --mount "type=bind,src=$repository_root/artifacts/reference-cpu-float32.json,dst=/fixture/reference-cpu-float32.json,readonly"
                        --mount "type=bind,src=$repository_root/artifacts/prediction-cpu-float32.json,dst=/fixture/prediction-cpu-float32.json,readonly")
                fi
                checker_image
                worker_grants+=(--init --env PROVIDER_CORE_IN_CONTAINER=1
                    --tmpfs /runtime:rw,nosuid,nodev,exec,size=128m
                    --mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/requirements/provider-core-install.lock,dst=/input/provider-core-install.lock,readonly"
                    --mount "type=bind,src=$repository_root/requirements/nmr-input-install.lock,dst=/consumer/requirements/nmr-input-install.lock,readonly"
                    --mount "type=bind,src=$repository_root/requirements/provider-core-release.json,dst=/input/provider-core-release.json,readonly"
                    --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly")
                worker_image="$checker_image_id"
                worker_app+=(python3 -B -m tools.provider_test_environment integration)
                if [[ "$1" == test/integration/provider-core/uploads ]]; then
                    worker_app+=(test_nmrnet_upload_session.py test_upload_preparation.py test_nmrnet_upload_preparation.py)
                fi
                if [[ "$1" == test/integration/provider-core/smiles ]]; then
                    worker_app+=('test_nmrnet_smiles_*.py')
                fi
                if [[ "$1" == test/integration/provider-core/pasted ]]; then
                    worker_app+=(test_nmrnet_pasted.py)
                fi
                if [[ "$1" == test/integration/provider-core/interpreter ]]; then
                    worker_app+=(test_nmrnet_interpreter.py test_nmrnet_interpreter_preparation.py)
                fi
                if [[ "$1" == test/integration/provider-core/output ]]; then
                    worker_app+=(test_nmrnet_session.py test_nmrnet_prediction_recovery.py)
                fi
                if [[ "$1" == test/integration/provider-core/native-factory ]]; then
                    worker_app+=(test_nmrnet_source_call.py)
                fi
                if [[ "$1" == test/integration/provider-core/config ]]; then
                    worker_app+=(test_nmrnet_config.py)
                fi
                if [[ "$1" == test/integration/provider-core/compose ]]; then
                    worker_app+=(test_compose_scientific_inputs.py)
                fi
                if [[ "$1" == test/integration/provider-core/runtime ]]; then
                    worker_app+=(test_nmrnet_runtime.py)
                fi
                if [[ "$1" == test/integration/provider-core/admission ]]; then
                    worker_app+=(test_nmrnet_job_service.py)
                fi
                if [[ "$1" == test/integration/provider-core/service ]]; then
                    worker_app+=(test_nmrnet_job_service.py)
                fi
                if [[ "$1" == test/integration/provider-core/recovery ]]; then
                    worker_app+=(test_nmrnet_reference_lifecycle.py test_nmrnet_prediction_recovery.py test_nmrnet_prediction_contribution.py)
                fi
                if [[ "$1" == test/integration/provider-core/interpreter-ambiguity ]]; then
                    worker_app+=(test_nmrnet_interpreter_ambiguity.py)
                fi
                if [[ "$1" == test/integration/provider-core/process ]]; then
                    worker_app+=(test_nmrnet_process.py test_nmrnet_reports.py)
                fi
                if [[ "$1" == test/integration/provider-core/lifecycle ]]; then
                    worker_app+=('test_nmrnet_*_lifecycle.py')
                fi
                if [[ "$1" == test/integration/provider-core/runner ]]; then
                    worker_app+=(test_nmrnet_source_call.py)
                fi
                if [[ "$1" == test/integration/provider-core/prepared-identity ]]; then
                    worker_app+=(test_nmrnet_session.py test_nmrnet_prediction_recovery.py)
                fi
                if [[ "$1" == test/integration/provider-core/delivery ]]; then
                    worker_app+=(test_nmrnet_job_service.py)
                fi
                ;;
            test/unit/provider/result|\
            test|test/unit/smiles-worker|test/unit/smiles-protocol|test/unit/provider|test/unit/provider/pdb|test/unit/provider/mol2|test/unit/provider-geometry-worker|test/unit/provider/worker-startup|test/unit/provider/host|test/unit/bond-distances|test/unit/prediction-input|test/unit/baseline-prepare|test/unit/baseline-run|test/unit/baseline-model|test/unit/baseline-launcher)
                require_source_directory tools
                require_source_directory tests
                require_source_directory nmrnet_inference
                require_source_directory nmrnet_provider
                if [[ "$1" == test || "$1" == test/unit/provider ]]; then
                    # Host composition fixtures need the checker-owned Make/Git tools.
                    if [[ ! -f $repository_root/Makefile || -L $repository_root/Makefile \
                        || ! -f $repository_root/requirements/provider-core-install.lock \
                        || -L $repository_root/requirements/provider-core-install.lock ]]; then
                        printf -v pending_diagnostic '%s\n' 'Cannot run provider unit checks: Makefile and the released provider-core install lock must be regular files without symlinks.'
                        exit 2
                    fi
                    worker_grants+=(--mount "type=bind,src=$repository_root/Makefile,dst=/workspace/Makefile,readonly")
                fi
                unit_tests=(discover -s tests)
                if [[ "$1" == test ]]; then
                    worker_grants+=(--mount "type=bind,src=$repository_root/containers/packages/Dockerfile.lock,dst=/workspace/containers/packages/Dockerfile.lock,readonly")
                fi
                if [[ "$1" == test/unit/smiles-worker ]]; then
                    unit_tests=(-v tests.test_provider_geometry_worker.SmilesContributionTests)
                fi
                if [[ "$1" == test || "$1" == test/unit/provider ]]; then
                    require_source_directory requirements
                    worker_grants+=(--mount "type=bind,src=$repository_root/requirements,dst=/workspace/requirements,readonly")
                fi
                if [[ "$1" == test/unit/prediction-input ]]; then
                    unit_tests=(-v tests.test_prediction_input tests.test_provider_input)
                fi
                if [[ "$1" == test/unit/baseline-launcher ]]; then
                    unit_tests=(-v tests.test_prepared_reference tests.test_baseline_outputs tests.test_baseline_launcher tests.test_baseline_admission tests.test_baseline_client)
                fi
                checker_image
                unit_image=$checker_image_id
                worker_grants+=(--mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/tests,dst=/workspace/tests,readonly"
                    --mount "type=bind,src=$repository_root/host,dst=/workspace/host,readonly"
                    --mount "type=bind,src=$repository_root/make,dst=/workspace/make,readonly"
                    --mount "type=bind,src=$repository_root/nmrnet_inference,dst=/workspace/nmrnet_inference,readonly"
                    --mount "type=bind,src=$repository_root/nmrnet_provider,dst=/workspace/nmrnet_provider,readonly"
                    --env PROVIDER_CORE_IN_CONTAINER=1
                    --tmpfs /runtime:rw,nosuid,nodev,exec,size=128m
                    --mount "type=bind,src=$repository_root/nmrnet_provider,dst=/consumer/nmrnet_provider,readonly"
                    --mount "type=bind,src=$repository_root/nmrnet_inference,dst=/consumer/nmrnet_inference,readonly"
                    --mount "type=bind,src=$repository_root/tools,dst=/consumer/tools,readonly"
                    --mount "type=bind,src=$repository_root/requirements/provider-core-install.lock,dst=/input/provider-core-install.lock,readonly"
                    --mount "type=bind,src=$repository_root/requirements/nmr-input-install.lock,dst=/consumer/requirements/nmr-input-install.lock,readonly"
                    --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly")
                worker_image="$unit_image"
                worker_app+=(python3 -B -m tools.provider_test_environment unit "${unit_tests[@]}")
                if [[ "$1" == test ]]; then
                    worker_app+=(-v)
                elif [[ "$1" == test/unit/smiles-protocol ]]; then
                    worker_app+=(-p test_smiles_protocol.py -v)
                elif [[ "$1" == test/unit/smiles-worker ]]; then
                    : # The typed contribution case is selected above; SDK owns worker transport.
                elif [[ "$1" == test/unit/provider ]]; then
                    worker_app+=(-p "test_provider_*.py" -v)
                elif [[ "$1" == test/unit/provider/pdb || "$1" == test/unit/provider/mol2 ]]; then
                    worker_app+=(-p "test_provider_${1##*/}.py" -v)
                elif [[ "$1" == test/unit/provider/host ]]; then
                    worker_app+=(-p test_provider_host.py -v)
                elif [[ "$1" == test/unit/provider/result ]]; then
                    worker_app+=(-p 'test_provider_*result*.py' -v)
                elif [[ "$1" == test/unit/provider/worker-startup ]]; then
                    worker_app+=(-p test_worker_main.py -v)
                elif [[ "$1" == test/unit/provider-geometry-worker ]]; then
                    worker_app+=(-p 'test_provider_geometry*.py' -v)
                elif [[ "$1" == test/unit/bond-distances ]]; then
                    worker_app+=(-p test_bond_distances.py -v)
                elif [[ "$1" == test/unit/prediction-input ]]; then
                    : # Shared source admission and strict model input remain one focused lane.
                elif [[ "$1" == test/unit/baseline-prepare ]]; then
                    worker_app+=(-p test_baseline_prepare.py -v)
                elif [[ "$1" == test/unit/baseline-launcher ]]; then
                    : # Launcher admission and client lifecycle share this focused lane.
                elif [[ "$1" == test/unit/baseline-model ]]; then
                    worker_app+=(-p test_baseline_model.py -v)
                else
                    worker_app+=(-p test_baseline_run.py -v)
                fi
                ;;
            test/repository|test/repository/acquisition|test/repository/native-images|test/repository/wheelhouse|test/repository/provider|test/repository/documentation|test/repository/operator-inputs|test/repository/no-default|test/repository/lint)
                # Checkers read public source inputs, never workspace state or credentials.
                # A root-entry inventory makes omitted new source paths fail visibly.
                require_source_directory tools
                require_source_directory repository_checks
                # Admit optional authored roots before inspecting the engine.
                for package in nmrnet_inference nmrnet_provider; do
                    if [[ -e "$repository_root/$package" || -L "$repository_root/$package" ]]; then
                        require_source_directory "$package"
                        worker_grants+=(--mount "type=bind,src=$repository_root/$package,dst=/workspace/$package,readonly")
                    fi
                done
                if [[ ! -f "$repository_root/Makefile" || -L "$repository_root/Makefile" ]]; then
                    printf -v pending_diagnostic '%s%s\n' "$pending_diagnostic" 'Cannot run repository checks: Makefile must be a regular file without a symlink.'
                    exit 2
                fi
                checker_image
                begin_lane_run test
                check_input_directory="$artifact_run/inputs/repository"
                if ! "$print_command"; then
                    # Git and source inventory preparation are native work too. Keep
                    # their bare-errexit phase and private cause inside the same
                    # owner before granting a worker these existing outputs.
                    if container_native 'repository check input preparation' untimed discard bash -eu -c '
                        repository=$1 destination=$2
                        umask 077
                        mkdir -- "$destination"
                        find "$repository" -mindepth 1 -maxdepth 1 -printf "%y\t%f\0" > "$destination/root-entries"
                        bash "$repository/tools/check_git_inputs.sh" "$repository" "$destination/git" > "$destination/module-name"
                        printf "%s\n" "gitdir: ../.git/modules/nmrnet" > "$destination/module-pointer"
                    ' bash "$repository_root" "$check_input_directory"; then preparation_status=0; else preparation_status=$?; fi
                    pending_diagnostic+=$inference_diagnostic
                    if ! "$inference_retirement_confirmed" || [[ $inference_cancellation_status != 0 || $preparation_status != 0 ]]; then
                        if [[ $inference_cancellation_status != 0 ]]; then preparation_status=$inference_cancellation_status; fi
                        [[ $preparation_status != 0 ]] || preparation_status=1
                        # Only local capture ran; owner mapping and worker dispatch
                        # are still ahead. Confirmed local retirement settles this failure.
                        if "$inference_retirement_confirmed"; then
                            if python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" \
                                fail "$artifact_run" --exit-status "$preparation_status"; then
                                artifact_run=${artifact_run%.in-progress}.failed
                            else
                                printf -v pending_diagnostic '%sFailed-input record processing for requested record %s returned status %s; original capture status %s retained.\n' \
                                    "$pending_diagnostic" "$artifact_run" "$?" "$preparation_status"
                            fi
                        fi
                        exit "$preparation_status"
                    fi
                fi
                if "$print_command"; then
                    module_name=MODULE_NAME
                else
                    IFS= read -r module_name < "$check_input_directory/module-name"
                    [[ $module_name =~ ^[A-Za-z0-9._/-]+$ && /$module_name/ != *'/../'* && /$module_name/ != *'/./'* && $module_name != *'//'* ]] \
                        && cmp -s "$check_input_directory/module-name" <(printf '%s\n' "$module_name") \
                        || { printf '%s\n' 'Cannot run repository checks: module Git directory is invalid.' >&2; exit 2; }
                fi
                map_worker_owner "$check_input_directory/mapped-owner" 'repository checker owner mapping'
                worker_grants+=(--mount "type=bind,src=$repository_root/tools,dst=/workspace/tools,readonly"
                    --mount "type=bind,src=$repository_root/repository_checks,dst=/workspace/repository_checks,readonly"
                    --mount "type=bind,src=$repository_root/Makefile,dst=/workspace/Makefile,readonly"
                    --mount "type=bind,src=$check_input_directory/root-entries,dst=/repository-source-inventory/root-entries,readonly"
                    --mount "type=bind,src=$check_input_directory/git,dst=/workspace/.git,readonly"
                    --mount "type=bind,src=$repository_root/.git/objects,dst=/workspace/.git/objects,readonly"
                    --mount "type=bind,src=$repository_root/.git/modules/$module_name/objects,dst=/workspace/.git/modules/nmrnet/objects,readonly"
                    --env "NMRNET_EXPECTED_UID=$worker_uid" --env "NMRNET_EXPECTED_GID=$worker_gid"
                    --env "NMRNET_HOST_UID=$caller_uid" --env "NMRNET_HOST_GID=$caller_gid")
                for source_input in host tests containers requirements artifacts notes docs make compose NMRNetplusplus README.md .gitignore .gitmodules .github GNUmakefile makefile; do
                    if [[ -e "$repository_root/$source_input" || -L "$repository_root/$source_input" ]]; then
                        if [[ -L "$repository_root/$source_input" || ( ! -f "$repository_root/$source_input" && ! -d "$repository_root/$source_input" ) ]]; then
                            printf -v pending_diagnostic '%sCannot check repository source: public input must be a regular file or directory without a symlink: %s\n' "$pending_diagnostic" "$source_input"
                            exit 2
                        fi
                        worker_grants+=(--mount "type=bind,src=$repository_root/$source_input,dst=/workspace/$source_input,readonly")
                    fi
                done
                worker_grants+=(--mount "type=bind,src=$check_input_directory/module-pointer,dst=/workspace/NMRNetplusplus/.git,readonly")
                # These roots include host-local inputs. Grant only tracked
                # definitions, never ignored execution metadata or private files.
                if [[ -d "$repository_root/config" || -d "$repository_root/deployments" ]]; then
                    source "$repository_root/tools/git_metadata.sh"
                    public_configuration=$(repository_git -C "$repository_root" -c safe.directory="$repository_root" \
                        ls-tree -r --name-only HEAD -- config deployments) || exit "$?"
                    while IFS= read -r source_input; do
                        [[ -n $source_input ]] || continue
                        if [[ ! $source_input =~ ^(config|deployments)/[A-Za-z0-9_./-]+$ || /$source_input/ == */../* \
                            || ! -f $repository_root/$source_input || -L $repository_root/$source_input \
                            || $(realpath -e -- "$repository_root/$source_input") != "$repository_root/$source_input" ]]; then
                            printf -v pending_diagnostic '%s\n' 'Cannot check public configuration: tracked inputs must be regular files without links or mount delimiters.'
                            exit 2
                        fi
                        worker_grants+=(--mount "type=bind,src=$repository_root/$source_input,dst=/workspace/$source_input,readonly")
                    done <<< "$public_configuration"
                fi
                # Git ignores safe.directory in local config. A contained global
                # config admits only these root-owned mount destinations; HOME
                # remains available when source verification scrubs GIT_* vars.
                repository_tests=(discover -s repository_checks -v)
                repository_module=unittest
                if [[ "$1" == test/repository/no-default ]]; then
                    repository_module=repository_checks.no_defaults
                    repository_tests=()
                fi
                if [[ "$1" == test/repository/lint ]]; then
                    repository_tests=(-v repository_checks.test_scientific_lint)
                fi
                if [[ "$1" == test/repository/acquisition ]]; then
                    repository_tests=(-v tests.test_acquisition_bootstrap tests.test_acquisition_run
                        repository_checks.test_acquisition_inputs repository_checks.test_acquisition_client_config
                        repository_checks.test_engine_metadata_fixture)
                fi
                if [[ "$1" == test/repository/documentation ]]; then
                    repository_tests=(-v repository_checks.test_documentation)
                fi
                if [[ "$1" == test/repository/wheelhouse ]]; then
                    repository_tests=(-v repository_checks.test_wheelhouse_client_config repository_checks.test_geometry_image
                        repository_checks.test_inference_inputs repository_checks.test_engine_metadata_fixture
                    )
                fi
                if [[ "$1" == test/repository/native-images ]]; then
                    repository_tests=(-v "${native_image_tests[@]}")
                fi
                if [[ "$1" == test/repository/operator-inputs ]]; then
                    repository_tests=(-v repository_checks.test_acquisition_inputs repository_checks.test_operator_inputs_port.OperatorInputTests
                        repository_checks.test_operator_inputs_port.EngineEnvironmentTests tests.unit.normative.test_operator_guidance
                        repository_checks.test_package_inputs repository_checks.test_packages_client_config repository_checks.test_build_package_pinning_port
                        tests.unit.normative.test_provider_prepare tests.unit.adversarial.test_provider_prepare
                        tests.test_docker_context_selection)
                fi
                if [[ "$1" == test/repository/provider ]]; then
                    repository_tests=(-v tests.test_acquisition_bootstrap repository_checks.test_conventions
                        repository_checks.test_scientific_lint.ImportOrderDetectionTests
                        repository_checks.test_scientific_lint.ScientificLintTests.test_provider_core_import_order
                        repository_checks.quality.test_source_inventory
                        repository_checks.quality.test_make_hygiene
                        repository_checks.quality.test_python_cache_clutter
                        repository_checks.quality.test_repository_root_posture
                        repository_checks.quality.test_assert_equal_argument_order_posture
                        repository_checks.quality.test_python_bytecode_posture
                        repository_checks.quality.test_runtime_policy_posture
                        repository_checks.quality.test_tuple_generator_posture
                        tests.test_provider_consumer_launcher)
                fi
                worker_grants+=(--env HOME=/tmp/checker-home)
                worker_image="$checker_image_id"
                worker_app+=(bash -eu -c
                    'mkdir -m 700 /tmp/checker-home; printf "%s\n" "[safe]" "directory = /workspace" "directory = /workspace/NMRNetplusplus" > /tmp/checker-home/.gitconfig; exec python3 -B -m "$@"'
                    bash "$repository_module" "${repository_tests[@]}")
                ;;
            download|check|inspect|extract)
                if [[ $network != host ]]; then
                    prepare_archive_run
                fi
                archive_mount="type=bind,src=$repository_root/data/archives,dst=/downloads"
                if [[ "$1" != download ]]; then archive_mount+=,readonly; fi
                # Module launch keeps the artifact owner and shared guard in one namespace.
                worker_grants+=(--mount "type=bind,src=$artifact_run/inputs/tools/artifacts.py,dst=/workspace/tools/artifacts.py,readonly"
                    --mount "type=bind,src=$artifact_run/inputs/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly"
                    --mount "type=bind,src=$artifact_run/inputs/artifacts/release.json,dst=/inputs/release.json,readonly"
                    --mount "$archive_mount")
                if [[ "$1" == extract ]]; then
                    worker_grants+=(--mount "type=bind,src=$artifact_run/inputs/artifacts/${archive%.zip}.selection.json,dst=/inputs/selection.json,readonly"
                        --mount "type=bind,src=$repository_root/data/prepared,dst=/prepared")
                fi
                worker_app+=(python3 -B -m tools.artifacts "$1"
                    --declaration /inputs/release.json --directory /downloads --name "$archive")
                if [[ "$1" == extract ]]; then
                    worker_app+=(--selection /inputs/selection.json --output "/prepared/${archive%.zip}")
                fi
                ;;
            probe)
                begin_lane_run probe
                probe_directory="$artifact_run/outputs"
                if ! "$print_command"; then
                    if (umask 077; mkdir -- "$probe_directory") 2>/dev/null; then :; else
                        preparation_status=$?
                        printf -v pending_diagnostic '%sCannot prepare probe output at %q (status %s).\n' \
                            "$pending_diagnostic" "$probe_directory" "$preparation_status"
                        exit "$preparation_status"
                    fi
                fi
                map_worker_owner "$artifact_run/inputs/mapped-owner" 'probe owner mapping'
                worker_grants+=(--mount "type=bind,src=$repository_root/tools/probe.py,dst=/workspace/tools/probe.py,readonly"
                    --mount "type=bind,src=$repository_root/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly"
                    --mount "type=bind,src=$probe_directory,dst=/output")
                worker_image="$image"
                worker_app+=(python3 -B -m tools.probe "$worker_uid" "$worker_gid")
                ;;
        esac
        ;;
    *)
        printf 'Unknown container lane: %s\n' "$1" >&2
        exit 2
        ;;
esac

if [[ -z $artifact_run ]]; then begin_lane_run test; fi
command=(bash "$repository_root/tools/acquisition_run.sh")
if [[ $network != host ]]; then command+=(--offline); fi
case $lane in
    test/repository*) ;;
    test|test/*) command+=(--container-user "$caller_uid:$caller_gid") ;;
esac
if "$print_command"; then command+=(--print); fi
command+=(--retired-receipt "$artifact_run/inputs/acquisition-retired" --image "$worker_image" --
    "${worker_grants[@]}" -- "${worker_app[@]}")

if "$print_command"; then
    if [[ $network == host ]]; then
        "${command[@]}"
    else
        printf '%q ' "${command[@]}"
        printf '\n'
    fi
else
    if [[ $lane == download || $lane == check || $lane == inspect || $lane == extract ]]; then
        if controller_native 'archive worker' untimed stdio "${command[@]}" \
            > "$artifact_run/logs/artifacts.log" 2>&1; then native_status=0; else native_status=$?; fi
    else
        if controller_native 'contained worker' untimed stdio "${command[@]}"; then native_status=0; else native_status=$?; fi
    fi
    pending_diagnostic+=$inference_diagnostic
    if ! "$inference_retirement_confirmed" || [[ ! -f $artifact_run/inputs/acquisition-retired \
        || -L $artifact_run/inputs/acquisition-retired ]] \
        || ! cmp -s -- "$artifact_run/inputs/acquisition-retired" <(printf 'retired\n'); then
        printf -v pending_diagnostic '%sWorker retirement is unconfirmed; retained run: %s.\n' "$pending_diagnostic" "$artifact_run"
        if [[ $native_status == 0 ]]; then native_status=2; fi
        exit "$native_status"
    fi
    if [[ $native_status != 0 ]]; then exit "$native_status"; fi
    if [[ $lane == download || $lane == check || $lane == inspect || $lane == extract ]]; then
        publish_archive_run
        exit 0
    fi
    if [[ "$1" == probe ]]; then
        if observed_owner="$(stat -c '%u:%g' "$probe_directory/ownership" 2>/dev/null)"; then :; else
            metadata_status=$?
            printf -v pending_diagnostic '%sCannot verify probe output ownership: its metadata could not be read (status %s).\n' "$pending_diagnostic" "$metadata_status"
            exit "$metadata_status"
        fi
        if [[ "$observed_owner" != "$caller_uid:$caller_gid" ]]; then
            printf -v pending_diagnostic '%sProbe output ownership is %s; expected %s:%s.\n' "$pending_diagnostic" "$observed_owner" "$caller_uid" "$caller_gid"
            exit 1
        fi
        publish_lane_run '{"ownership_file":"outputs/ownership"}'
        if container_native 'probe ownership reporting' untimed stdio bash -eu -c \
            'printf "Probe output ownership: %s\n" "$1"' bash "$observed_owner"; then native_status=0; else native_status=$?; fi
        pending_diagnostic+=$inference_diagnostic
        exit "$native_status"
    fi
    if [[ -n $artifact_run ]]; then publish_lane_run '{}'; fi
fi
