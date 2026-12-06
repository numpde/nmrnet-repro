#!/usr/bin/env bash
# The domain recipe fixes scientific inputs and gates. Shared operations capture
# source, select/copy outputs, run workers and publish only after retirement.
set -euo pipefail
umask 077
[[ $# == 3 ]] || { printf '%s\n' 'Usage: baseline.sh ROOT ENDPOINT TARGET' >&2; exit 2; }
root=$1 endpoint=$2 target=$3
tools=${HUB_RELEASE_ROOT:?Run through make}/tools
case $target in
    baseline/prepare) action=prepare ;;
    baseline/run) action=run ;;
    prediction/tensor-parity) action=parity ;;
    prediction/model-parity) action=model-parity ;;
    prediction/model-parity/state) action=state-parity ;;
    *) printf 'Unknown scientific baseline target: %s\n' "$target" >&2; exit 2 ;;
esac
if [[ $action == run ]]; then
    : "${NMRNET_RUN_ID_INPUT:?Supply RUN_ID explicitly}"
    : "${NMRNET_LABEL_ATOL_INPUT:?Supply LABEL_ATOL explicitly}"
    : "${NMRNET_ATOL_INPUT:?Supply ATOL explicitly}"
    : "${NMRNET_RTOL_INPUT:?Supply RTOL explicitly}"
    [[ $NMRNET_RUN_ID_INPUT =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$ ]] || exit 2
fi
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$tools/container_operation.sh"
operation_begin "$root" "baseline-$action" worker-cpu baseline.json
run=$operation_record_run
operation_call --controller 'capture baseline inputs' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash \
    python3 -I -S -B "$HUB_RELEASE_ROOT/hub/image_build.py" source "$root" "$run"
checkout=$run/inputs/repository
operation_call 'render scientific image declaration' 30 stdio "${engine[@]}" compose \
    --project-directory "$checkout" --env-file /dev/null -f "$checkout/compose/images.yaml" \
    config --no-path-resolution --format json > "$run/inputs/test-profiles.json"
operation_call 'select scientific image' 30 stdio python3 -I -S -B \
    "$HUB_RELEASE_ROOT/hub/image_build.py" test-selection "$root" "$run" worker-cpu "$endpoint"
read -r image < "$run/inputs/test-image.id"
operation_host_identity "$run/inputs/hub" "$image" /usr/local/bin/python "$(id -u)" "$(id -g)"
mkdir "$run/outputs"
if [[ $action != prepare ]]; then
    operation_call 'capture intact reference preparation' 30 stdio python3 -I -S -B \
        "$HUB_RELEASE_ROOT/hub/image_build.py" snapshot "$root" "$run" baseline-prepare worker-cpu "$endpoint" \
        outputs/prepared prepared provenance.json \
        H/valid.lmdb H/valid_dbid.pkl H/dict.txt C/valid.lmdb C/valid_dbid.pkl C/dict.txt
fi
operation_call 'read captured scientific Gitlink' 30 stdio env PYTHONPATH="$run/inputs/hub" python3 -P -S -B -c \
    'from pathlib import Path; import sys; from acquisition_tool.context import source_git; sys.stdout.buffer.write(source_git(Path(sys.argv[1]), "ls-tree", "HEAD", "--", "NMRNetplusplus"))' \
    "$checkout" > "$run/inputs/upstream.txt"
if [[ $action != prepare ]]; then
    operation_call 'admit built scientific Gitlink' 30 stdio env PYTHONPATH="$run/inputs/hub" python3 -P -S -B -c \
        'import json,sys; from pathlib import Path; from acquisition_tool.context import source_git; selected=json.loads(Path(sys.argv[2]).read_text()); sys.stdout.buffer.write(source_git(Path(sys.argv[1]), "ls-tree", selected["revision"], "--", "NMRNetplusplus"))' \
        "$root" "$run/inputs/test-image.source.json" > "$run/inputs/built-upstream.txt"
    cmp -s "$run/inputs/upstream.txt" "$run/inputs/built-upstream.txt" || { printf '%s\n' 'Cannot run baseline: build the current scientific Gitlink first.' >&2; exit 2; }
fi
read -r mode kind revision path < "$run/inputs/upstream.txt"
[[ $mode == 160000 && $kind == commit && $revision =~ ^[0-9a-f]{40}$ ]] || exit 2
memory=4g
if [[ $action == prepare ]]; then memory=2g; fi
grants=(--pull never --network none --init --read-only --user "$operation_host_uid:$operation_host_gid"
    --cap-drop ALL --security-opt no-new-privileges --cpus 2 --memory "$memory" --pids-limit 64
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=256m --workdir /workspace
    --env PROVIDER_CORE_IN_CONTAINER=1 --env NMR_PROVIDER_TOOLS_IN_CONTAINER=1 --env NMRNET_IN_CONTAINER=1
    --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/workspace:/bootstrap
    --mount "type=bind,src=$checkout,dst=/workspace,readonly"
    --mount "type=bind,src=$checkout/artifacts,dst=/input,readonly"
    --mount "type=bind,src=$checkout/requirements/inference.wheelhouse.lock,dst=/input/inference.wheelhouse.lock,readonly"
    --mount "type=bind,src=$checkout/requirements/unicore-source.json,dst=/input/unicore-source.json,readonly"
    --mount "type=bind,src=$run/inputs/hub/acquisition_tool,dst=/bootstrap/acquisition_tool,readonly"
    --mount "type=bind,src=$run/inputs/hub/hub/image_build.py,dst=/bootstrap/hub/image_build.py,readonly"
    --mount "type=bind,src=$run/inputs/hub/tools/inference_native.sh,dst=/bootstrap/tools/inference_native.sh,readonly"
    --mount "type=bind,src=$run/inputs/hub/tools/container_operation.sh,dst=/bootstrap/tools/container_operation.sh,readonly"
    --mount "type=bind,src=$run/outputs,dst=/outputs")
identity=(--image-id "$image" --repository-revision "$operation_source_revision")
for source in tools/artifacts.py tools/baseline_prepare.py; do identity+=(--tool-source "$source" "/workspace/$source"); done
if [[ $action == prepare ]]; then
    grants+=(--mount "type=bind,src=$root/data/prepared/data,dst=/prepared/data,readonly"
        --mount "type=bind,src=$root/data/prepared/weight,dst=/prepared/weight,readonly")
    operation_run untimed "${grants[@]}" --entrypoint /bin/bash "$image" -eu -c '
        python -B -m tools.baseline_prepare --prepared-root /prepared --declaration /workspace/artifacts/release.json \
            --data-selection /workspace/artifacts/data.selection.json --dictionary-selection /workspace/artifacts/weight.selection.json \
            --output /outputs/prepared --count 2 --max-atoms 128 --max-tokens 130 "$@"
        exec python -B -m tools.baseline_output admit-completion prepare /outputs
    ' baseline "${identity[@]}"
elif [[ $action == run ]]; then
    grants+=(--mount "type=bind,src=$run/inputs/prepared,dst=/prepared,readonly"
        --mount "type=bind,src=$root/data/prepared/checkpoints,dst=/checkpoints,readonly")
    for source in nmrnet_inference/model.py tools/baseline_model.py tools/baseline_output.py tools/baseline_result.py tools/baseline_run.py; do
        identity+=(--tool-source "$source" "/workspace/$source")
    done
    operation_run untimed "${grants[@]}" --entrypoint /bin/bash "$image" -eu -c '
        run_id=$1; shift
        python -B -m tools.baseline_run --prepared /prepared --checkpoint-root /checkpoints \
            --declaration /workspace/artifacts/release.json --selection /workspace/artifacts/checkpoints.selection.json \
            --lock /workspace/requirements/inference.wheelhouse.lock --source /workspace/requirements/unicore-source.json \
            --output "/outputs/$run_id" "$@"
        exec python -B -m tools.baseline_output admit-completion run /outputs --run-id "$run_id"
    ' baseline "$NMRNET_RUN_ID_INPUT" --upstream-revision "$revision" \
        --label-atol "$NMRNET_LABEL_ATOL_INPUT" --atol "$NMRNET_ATOL_INPUT" --rtol "$NMRNET_RTOL_INPUT" "${identity[@]}"
else
    grants+=(--mount "type=bind,src=$run/inputs/prepared,dst=/prepared,readonly"
        --env "NMRNET_QUALIFICATION_IMAGE_ID=$image"
        --env "NMRNET_QUALIFICATION_REPOSITORY_REVISION=$operation_source_revision"
        --env "NMRNET_QUALIFICATION_UPSTREAM_REVISION=$revision")
    if [[ $action == parity ]]; then
        selection=(discover -s tests/integration/prediction_parity -p test_prediction_model.py -v)
    else
        grants+=(--mount "type=bind,src=$root/data/prepared/checkpoints,dst=/checkpoints,readonly"
            --mount "type=bind,src=$root/data/prepared/weight,dst=/weight,readonly")
        selection=(discover -s tests/integration/prediction_parity -p test_prediction_release.py -v)
        if [[ $action == state-parity ]]; then
            selection=(tests.integration.prediction_parity.test_prediction_release.ReleasedPredictionTests.test_loaded_state_matches_verified_checkpoint_bytes -v)
        fi
    fi
    operation_run untimed "${grants[@]}" --entrypoint python "$image" -B -m unittest "${selection[@]}"
fi
