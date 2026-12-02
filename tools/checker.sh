#!/usr/bin/env bash
# Explicit dependency acquisition and offline, captured checker-image builds.
# Magnet separates dependency preparation from ordinary check execution:
# https://github.com/numpde/magnet-deploy/blob/2d4ee50b0359e71900fce9289ea01f46d0f41249/Makefile#L387-L425
set -euo pipefail

readonly base='docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff'
# Finite client deadlines follow dapp32's child-before-teardown proof:
# https://github.com/numpde/dapp32/blob/39819ec60d0b38169b0beb20f0742b308eb4fe74/tests/checks/test_release_approval_image.py#L342-L360
# Keep inference_native's TERM grace and held ownership; client retirement does
# not establish daemon-side container/build retirement. Offline builds share
# provider_image.sh/geometry_image.sh's 900-second operation budget.
readonly dependency_check_seconds=60 build_seconds=900
readonly repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly caller_uid="$(id -u)" caller_gid="$(id -g)"
print_command=false
if [[ $# -gt 0 && "$1" == --print ]]; then print_command=true; shift; fi
if [[ $# -ne 1 || ! "$1" =~ ^(download|check|build)$ ]]; then
    printf '%s\n' 'Usage: bash tools/checker.sh [--print] {download|check|build}' >&2
    exit 2
fi
if [[ "$caller_uid" == 0 || "$caller_gid" == 0 ]]; then
    printf '%s\n' 'Checker preparation requires a nonzero caller UID and GID.' >&2
    exit 2
fi
if [[ "$repository_root" == *','* || "$repository_root" == *$'\n'* || "$repository_root" == *$'\r'* ]]; then
    printf '%s\n' 'Checker preparation cannot use a repository path containing commas or line breaks.' >&2
    exit 2
fi
for directory in tools requirements containers containers/checker; do
    if [[ ! -d "$repository_root/$directory" || -L "$repository_root/$directory" ]]; then
        printf '%s\n' 'Checker source inputs require regular parent directories without symlinks.' >&2
        exit 2
    fi
done
readonly declaration="$repository_root/requirements/checker-dependencies.json"
if [[ ! -f "$declaration" || -L "$declaration" ]]; then
    printf '%s\n' 'Checker preparation requires the reviewed requirements/checker-dependencies.json declaration.' >&2
    exit 2
fi
checker_cache() {
    PYTHONPATH="$repository_root" python3 -B -m make.checker_cache --root "$repository_root" "$@"
}
resume_arguments=()
resume_run=
if [[ -v NMRNET_CHECKER_RESUME_STAGE_INPUT_ORIGIN && $NMRNET_CHECKER_RESUME_STAGE_INPUT_ORIGIN == 'command line' ]]; then
    if [[ $1 != download || ! -v NMRNET_CHECKER_RESUME_STAGE_INPUT || ! $NMRNET_CHECKER_RESUME_STAGE_INPUT =~ ^[0-9]{8}-[0-9]{6}-[0-9]{6}_prepare(\.in-progress|\.failed)?$ ]]; then
        printf '%s\n' 'RESUME_STAGE must name one retained dated checker preparation run for checker download.' >&2
        exit 2
    fi
    resume_run=$NMRNET_CHECKER_RESUME_STAGE_INPUT
fi
source "$repository_root/tools/wheelhouse_path.sh"
select_wheelhouse
if [[ "$1" == download ]]; then
    if ! "$print_command"; then
        mkdir -p -- "$wheelhouse_directory"
        pool_owner=$(stat -c '%u:%g' -- "$wheelhouse_directory")
        [[ $pool_owner == "$caller_uid:$caller_gid" ]] || {
            printf 'Checker acquisition requires pool owner %s:%s; observed %s.\n' "$caller_uid" "$caller_gid" "$pool_owner" >&2
            exit 2
        }
    fi
else
    require_wheelhouse_pool
    if ! "$print_command"; then lock_wheelhouse shared; fi
fi
if ! "$print_command"; then
    source "$repository_root/tools/image_lifecycle.sh"
    if [[ $1 == download ]]; then image_lifecycle_lock exclusive; else image_lifecycle_lock shared; fi
fi
run() {
    if "$print_command"; then printf '%q ' "$@"; printf '\n'; else "$@"; fi
}
worker=(--pull never --read-only --user "$caller_uid:$caller_gid" --cap-drop ALL
    --security-opt no-new-privileges:true --cpus 2 --memory 512m --memory-swap 512m --pids-limit 64
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m --env NMRNET_IN_CONTAINER=1 --workdir /workspace)
tool_mounts=(--mount "type=bind,src=$repository_root/tools/checker.py,dst=/workspace/tools/checker.py,readonly"
    --mount "type=bind,src=$repository_root/tools/checker_acquisition.py,dst=/workspace/tools/checker_acquisition.py,readonly"
    --mount "type=bind,src=$repository_root/tools/artifacts.py,dst=/workspace/tools/artifacts.py,readonly"
    --mount "type=bind,src=$repository_root/tools/wheelhouse.py,dst=/workspace/tools/wheelhouse.py,readonly"
    --mount "type=bind,src=$repository_root/tools/wheelhouse_acquire.py,dst=/workspace/tools/wheelhouse_acquire.py,readonly"
    --mount "type=bind,src=$repository_root/tools/container_guard.py,dst=/workspace/tools/container_guard.py,readonly"
    --mount "type=bind,src=$declaration,dst=/input/dependencies.json,readonly"
    --mount "type=bind,src=$repository_root/requirements/wheelhouse-acquirer-assets.in,dst=/input/tool-assets.in,readonly"
    --mount "type=bind,src=$repository_root/requirements/wheelhouse-tool-assets.in,dst=/input/stream-assets.in,readonly")
source "$repository_root/tools/docker_client.sh"
source "$repository_root/make/bootstrap/acquisition/tools/inference_native.sh"
docker_client_directory=
capture=
image_run=
admission_directory=
inference_diagnostic=
inference_retirement_confirmed=true
inference_cancellation_status=0
caller_cancellation=0
next_actions=
cleanup() {
    local status=$? client_status=0 cancelled=0
    local native_cancellation=$inference_cancellation_status
    trap - EXIT
    if "$print_command"; then exit "$status"; fi
    trap 'cancelled=129' HUP
    trap 'cancelled=130' INT
    trap 'cancelled=143' TERM
    # Build inputs and inspection receipts belong to the retained run. Only
    # the original native owner can authorize Docker client retirement here.
    if "$inference_retirement_confirmed"; then
        if docker_client_cleanup 2>/dev/null; then :; else
            client_status=$?
            if [[ $status == 0 ]]; then status=$client_status; fi
        fi
    fi
    if [[ $status != 0 && -n $admission_directory ]]; then
        printf -v inference_diagnostic '%sChecker inspection receipt directory before publication: %q. Inspect the dated run if publication moved it.\n' \
            "$inference_diagnostic" "$admission_directory"
    fi
    trap 'caller_cancellation=129; exit 129' HUP
    trap 'caller_cancellation=130; exit 130' INT
    trap 'caller_cancellation=143; exit 143' TERM
    if [[ $cancelled != 0 ]]; then exit "$cancelled"; fi
    if [[ $caller_cancellation != 0 ]]; then exit "$caller_cancellation"; fi
    if [[ $native_cancellation != 0 ]]; then exit "$native_cancellation"; fi
    if ! "$inference_retirement_confirmed"; then
        printf '%s' "$inference_diagnostic" >&2
        printf 'Checker native retirement is unconfirmed; retain client state %q and build inputs %q.\n' \
            "$docker_client_directory" "$capture" >&2
    elif [[ -n "$inference_diagnostic$docker_client_directory" ]]; then
        if inference_native 'checker cleanup reporting' untimed stdio bash -eu -c '
            printf "%s" "$1" >&2
            if [[ -n "$2" ]]; then
                printf "Cannot confirm checker Docker client configuration removal; attempted path %q (status %s).\n" "$2" "$3" >&2
            fi
        ' bash "$inference_diagnostic" "$docker_client_directory" "$client_status"; then :; else
            local report_status=$?
            if [[ $inference_cancellation_status != 0 ]]; then status=$inference_cancellation_status
            elif [[ $status == 0 ]]; then status=$report_status; fi
        fi
    fi
    if [[ $status == 0 && -n $next_actions ]]; then
        if inference_native 'next-action reporting' untimed stdio bash -eu -c \
            'printf "%s\n" "$1" >&2' bash "$next_actions"; then :; else status=$?; fi
    fi
    exit "$status"
}

trap cleanup EXIT
trap 'caller_cancellation=129; exit 129' HUP
trap 'caller_cancellation=130; exit 130' INT
trap 'caller_cancellation=143; exit 143' TERM
if [[ "$1" == download ]]; then
    source "$repository_root/tools/acquisition_interface.sh"
    select_acquisition_interface
    if "$print_command"; then
        cache_run="$repository_root/tmp/20000101-000000-000000_prepare.in-progress"
        if [[ -n $resume_run ]]; then
            pending=$(checker_cache resume --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --name "$resume_run")
            if [[ -n $pending ]]; then resume_arguments=(--resume-stage "/output/$pending"); fi
        fi
    else
        source "$repository_root/tools/git_metadata.sh"
        revision=$(repository_git -C "$repository_root" rev-parse --verify 'HEAD^{commit}')
        cache_arguments=(begin --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --revision "$revision" --wheelhouse "$wheelhouse_directory")
        if [[ -n $resume_run ]]; then cache_arguments+=(--resume "$resume_run"); fi
        cache_paths=$(checker_cache "${cache_arguments[@]}")
        mapfile -t cache_paths <<< "$cache_paths"
        cache_run=${cache_paths[0]}
        if [[ -n ${cache_paths[1]-} ]]; then resume_arguments=(--resume-stage "/output/${cache_paths[1]}"); fi
    fi
    proxy_command=(bash "$repository_root/tools/acquisition_run.sh")
    if "$print_command"; then proxy_command+=(--print); fi
    online_worker=("${worker[@]}")
    for index in "${!online_worker[@]}"; do
        if [[ ${online_worker[index]} == --user ]]; then
            unset 'online_worker[index]' 'online_worker[index+1]'
            break
        fi
    done
    download_command=("${proxy_command[@]}" --retired-receipt "$cache_run/inputs/acquisition-retired" --image "$base" -- "${online_worker[@]}" "${tool_mounts[@]}"
        --mount "type=bind,src=$cache_run/outputs,dst=/output"
        --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse"
        -- python3 -B -m tools.checker download --declaration /input/dependencies.json
        --directory /output/dependencies --base "$base" --wheelhouse /wheelhouse --tool-assets /input/tool-assets.in --stream-assets /input/stream-assets.in "${resume_arguments[@]}")
    if "$print_command"; then "${download_command[@]}"; exit; fi
    if controller_native 'checker dependency acquisition' untimed stdio "${download_command[@]}"; then acquisition_status=0; else acquisition_status=$?; fi
    if "$inference_retirement_confirmed" && [[ $inference_cancellation_status == 0 && $caller_cancellation == 0 \
        && -f $cache_run/inputs/acquisition-retired && ! -L $cache_run/inputs/acquisition-retired ]] \
        && cmp -s -- "$cache_run/inputs/acquisition-retired" <(printf 'retired\n'); then
        if [[ $acquisition_status == 0 ]]; then
            checker_cache publish --run "$cache_run"
            next_actions=$'\nNext, verify the checker dependencies offline:\n  make checks/dependencies/check'
        else
            python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" fail "$cache_run" --exit-status "$acquisition_status"
        fi
    elif [[ $acquisition_status == 0 ]]; then
        printf -v inference_diagnostic '%sChecker dependencies were not published: acquisition retirement is unconfirmed; retain %q.\n' \
            "$inference_diagnostic" "$cache_run"
        acquisition_status=2
    fi
    exit "$acquisition_status"
fi
selected_dependencies=$(checker_cache select --engine "$NMRNET_DOCKER_ENDPOINT_INPUT")
dependencies="$(dirname -- "$selected_dependencies")/outputs/dependencies"
if "$print_command"; then docker_client_prepare print || { printf '%s' "$docker_client_diagnostic" >&2; exit 2; }
elif docker_client_prepare run; then :
else
    preparation_status=$?
    inference_diagnostic+=$docker_client_diagnostic
    exit "$preparation_status"
fi
if ! "$print_command"; then
    source "$repository_root/tools/git_metadata.sh"
    revision=$(repository_git -C "$repository_root" rev-parse --verify 'HEAD^{commit}')
    operation=build; profile=checker; output=images.json
    if [[ $1 == check ]]; then operation=check; profile=checker-dependencies; output=check.json; fi
    image_run=$(python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" begin --operation "$operation" --profile "$profile" \
        --engine "$NMRNET_DOCKER_ENDPOINT_INPUT" --revision "$revision" --output "$output" --wheelhouse "$wheelhouse_directory")
    dependencies=$(checker_cache snapshot --selected "$selected_dependencies" --run "$image_run")
    capture="$image_run/inputs/build"
    mkdir -m 700 -- "$capture"
fi
if ! "$print_command"; then
    mapped_owner=$(bash "$repository_root/tools/docker.sh" --pool-owner "$caller_uid:$caller_gid" map-owner "$base")
    [[ $mapped_owner =~ ^[0-9]+:[0-9]+$ ]] || { printf 'Cannot map checker dependency owner: unexpected mapping output %q.\n' "$mapped_owner" >&2; exit 2; }
    worker[4]=$mapped_owner
else
    printf '%s\n' 'Checker worker UID:GID is resolved through the selected engine when executed.' >&2
    worker[4]='<mapped-owner>'
fi

verify=("${engine[@]}" run --rm --network none "${worker[@]}" "${tool_mounts[@]}"
    --mount "type=bind,src=$dependencies,dst=/dependencies,readonly"
    --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly"
    "$base" python3 -B -m tools.checker check --declaration /input/dependencies.json
    --directory /dependencies --base "$base" --wheelhouse /wheelhouse --stream-assets /input/stream-assets.in)
if [[ "$1" == check ]]; then
    if "$print_command"; then run "${verify[@]}"; else
        inference_native 'checker dependency verification' "$dependency_check_seconds" stdio "${verify[@]}"
        checker_cache checked --run "$image_run"
        next_actions=$'\nNext, build the repository checker image:\n  make build PROFILE=checker'
    fi
    exit
fi
if ! "$print_command"; then
    inference_native 'checker dependency verification' "$dependency_check_seconds" stdio "${verify[@]}" >/dev/null
else
    capture="$repository_root/tmp/20000101-000000-000000_build.in-progress/inputs/build"
fi
inputs=(containers/checker/Dockerfile containers/checker/Dockerfile.dockerignore
    tools/checker.py tools/checker.sh tools/artifacts.py tools/container_guard.py requirements/checker-dependencies.json
    requirements/wheelhouse-tool-assets.in
    make/bootstrap/acquisition/type_requirements.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/adapters/__init__.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/adapters/pip_install.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/installer.py
    make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json
    make/bootstrap/acquisition/acquisition_tool/installer/wheels/pip-26.2.2-py3-none-any.whl)
if ! "$print_command"; then
    for input in "${inputs[@]}"; do
        [[ -f "$repository_root/$input" && ! -L "$repository_root/$input" ]] || {
            printf -v inference_diagnostic '%s\n' 'Checker build inputs must be regular files without symlinks.'; exit 2;
        }
        mkdir -p -- "$capture/context/$(dirname -- "$input")"
        cp --preserve=mode -- "$repository_root/$input" "$capture/context/$input"
    done
    mkdir -- "$capture/dependencies"
    cp -a -- "$dependencies"/*.deb "$dependencies/.complete" "$capture/dependencies/"
    captured_verify=("${engine[@]}" run --rm --network none "${worker[@]}")
    for tool in checker.py artifacts.py container_guard.py; do
        captured_verify+=(--mount "type=bind,src=$capture/context/tools/$tool,dst=/workspace/tools/$tool,readonly")
    done
    captured_verify+=(--mount "type=bind,src=$capture/context/requirements/checker-dependencies.json,dst=/input/dependencies.json,readonly"
        --mount "type=bind,src=$capture/dependencies,dst=/dependencies,readonly"
        --mount "type=bind,src=$wheelhouse_directory,dst=/wheelhouse,readonly"
        "$base" python3 -B -m tools.checker check --declaration /input/dependencies.json
        --directory /dependencies --base "$base" --wheelhouse /wheelhouse)
        inference_native 'checker captured dependency verification' "$dependency_check_seconds" stdio "${captured_verify[@]}" >/dev/null
        input_id="$(cd -- "$capture/context"; { sha256sum -- "${inputs[@]}"; stat -c '%a %n' -- "${inputs[@]}"; } | sha256sum | cut -d ' ' -f1)"
else
    input_id=PRINT
fi
build=("${engine[@]}" build --builder default --progress plain --network none --pull=false
    --iidfile "$capture/built-image-id"
    --label "io.nmrnet-repro.checker-inputs=$input_id"
    --file containers/checker/Dockerfile -)
if "$print_command"; then run "${build[@]}"; exit; fi
tool_line=$(grep '^https://github.com/numpde/nmr-provider-tools/releases/download/' "$capture/context/requirements/wheelhouse-tool-assets.in")
tool_url=${tool_line%%#sha256=*}; tool_hash=${tool_line##*#sha256=}; tool_name=${tool_url##*/}
[[ $tool_name =~ ^wheelhouse-tool-[0-9]+\.[0-9]+\.[0-9]+\.pyz$ && $tool_hash =~ ^[0-9a-f]{64}$ ]] || exit 2
[[ -f $wheelhouse_directory/$tool_name && ! -L $wheelhouse_directory/$tool_name ]] || {
    printf '%s\n' 'Checker stream tool must be a regular file in the selected wheelhouse.' >&2; exit 2;
}
observed=$(sha256sum -- "$wheelhouse_directory/$tool_name")
[[ ${observed%% *} == "$tool_hash" ]] || { printf '%s\n' 'Checker stream tool differs from its pin.' >&2; exit 2; }
python3 -I -S - "$capture/context" "$capture" "$tool_name" "$tool_hash" "${inputs[@]}" <<'PY'
import hashlib, json, pathlib, sys
context, output = map(pathlib.Path, sys.argv[1:3])
tool_name, tool_hash = sys.argv[3:5]
sources = []
for name in sys.argv[5:]:
    path = context / name
    sources.append({'path': str(path), 'destination': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                    'executable': bool(path.stat().st_mode & 0o111)})
declaration = json.loads((context / 'requirements/checker-dependencies.json').read_text())
for package in declaration['packages']:
    if package['name'] == 'ruff':
        continue
    path = output / 'dependencies' / package['file']
    sources.append({'path': str(path), 'destination': 'checker-dependencies/' + path.name,
                    'sha256': package['sha256'], 'executable': bool(path.stat().st_mode & 0o111)})
path = output / 'dependencies' / '.complete'
sources.append({'path': str(path), 'destination': 'checker-dependencies/.complete',
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'executable': bool(path.stat().st_mode & 0o111)})
(output / 'sources.json').write_text(json.dumps(sources))
wheel = next(package for package in declaration['packages'] if package['name'] == 'ruff')
(output / 'manifest.json').write_text(json.dumps([
    {'directory': 'checker-wheels', 'filename': wheel['file'], 'sha256': wheel['sha256']},
    {'directory': 'checker-tools', 'filename': tool_name, 'sha256': tool_hash},
]))
PY
(umask 077; : > "$image_run/logs/build.log")
if inference_native 'checker image build' "$build_seconds" stdio bash -o pipefail -c '
    tool=$1 pool=$2 sources=$3 manifest=$4; shift 4
    python3 -I -S -B "$tool" stream --pool "$pool" --source-allowlist "$sources" --manifest "$manifest" | "$@"
' bash "$wheelhouse_directory/$tool_name" "$wheelhouse_directory" "$capture/sources.json" "$capture/manifest.json" "${build[@]}" > "$image_run/logs/build.log" 2>&1; then
    build_status=0
else
    build_status=$?
fi
# The streamed sources are read by the joined local pipeline, not by a
# separate local build context. A failed pre-build bind verification is separate.
if (( build_status != 0 )); then
    printf -v inference_diagnostic '%sChecker image build returned status %s; output retained at %s/logs/build.log\n' \
        "$inference_diagnostic" "$build_status" "$image_run"
    exit "$build_status"
fi
image_id=$(python3 -B "$repository_root/make/images.py" iid "$capture/built-image-id")
admission_directory="$capture/admission"
mkdir -m 700 -- "$admission_directory"
(umask 077; : > "$admission_directory/stdout"; : > "$admission_directory/stderr")
inspect=("${engine[@]}" image inspect --format '{{.Id}} {{index .Config.Labels "io.nmrnet-repro.checker-inputs"}}' "$image_id")
# Preserve this combined ID/label receipt as bytes, as in baseline.sh admission.
# The wrapper only caps/redirects; the unchanged native owner holds its lifetime.
if inference_native 'checker image admission' 30 stdio bash -eu -c '
    directory=$1; shift
    umask 077
    ulimit -f 4
    exec "$@" > "$directory/stdout" 2> "$directory/stderr"
' bash "$admission_directory" "${inspect[@]}"; then :; else
    inspect_status=$?
    printf -v inference_diagnostic '%sCannot record checker image: local image inspection failed (status %s).\n' "$inference_diagnostic" "$inspect_status"
    exit "$inspect_status"
fi
if [[ ! -f "$admission_directory/stdout" || -L "$admission_directory/stdout" \
      || ! -f "$admission_directory/stderr" || -L "$admission_directory/stderr" ]] \
    || ! observed_size=$(stat -c '%s' -- "$admission_directory/stdout") \
    || ! diagnostic_size=$(stat -c '%s' -- "$admission_directory/stderr"); then
    printf -v inference_diagnostic '%s\n' 'Cannot record checker image: inspection receipts must be regular files without symlinks.'
    exit 2
fi
if [[ $observed_size -ge 4096 || $diagnostic_size -ge 4096 ]]; then
    printf -v inference_diagnostic '%s\n' 'Cannot record checker image: an inspection receipt reached the private 4096-byte limit.'
    exit 2
fi
if ! cmp -s -- "$admission_directory/stdout" <(printf '%s %s\n' "$image_id" "$input_id"); then
    printf -v inference_diagnostic '%s\n' 'Cannot record checker image: observed identity or captured-input label differs.'
    exit 2
fi
python3 -B "$repository_root/make/bootstrap/acquisition/tools/work.py" --root "$repository_root" publish "$image_run" \
    --image-id-file "$capture/built-image-id" --untagged
inference_native 'checker image reporting' untimed stdio bash -eu -c '
    printf "Checker image recorded: %s\n" "$1"
' bash "$image_id"
next_actions=$'\nThe repository checker is ready. To check repository conventions:\n  make test/repository'
