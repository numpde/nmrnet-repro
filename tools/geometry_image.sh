#!/usr/bin/env bash
# Geometry-image operations share container.sh's client, native and cleanup
# owners. Committed-blob capture follows inference_inputs.sh; science stays offline.

geometry_image_inputs=(containers/geometry/Dockerfile containers/geometry/Dockerfile.dockerignore
    make/bootstrap/acquisition/acquisition_tool/__init__.py
    make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json
    make/bootstrap/acquisition/type_requirements.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/adapters/__init__.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/adapters/pip_install.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/installer.py
    make/bootstrap/acquisition/acquisition_tool/installer/wheels/pip-26.2.2-py3-none-any.whl
    requirements/preparation.lock tools/artifacts.py tools/container_guard.py
    tools/rdkit_environment.py tools/wheelhouse.py
    requirements/provider-core-native-install.lock requirements/nmr-input-install.lock requirements/wheelhouse-tool-assets.in tools/streamed_build.sh host/git_stream_sources.py
    nmrnet_provider nmrnet_inference tools/provider_environment.py
    tools/baseline_prepare.py tools/container_resources.py)

capture_geometry_inputs() {
    local commit=$1 changes file
    source "$repository_root/tools/git_inputs.sh"
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] \
        || { git_input_failure 'RDKit image inputs' 'HEAD is not a full commit ID.'; return 2; }
    changes=$(repository_git -C "$repository_root" status --porcelain --untracked-files=all -- "${geometry_image_inputs[@]}")
    [[ -z "$changes" ]] \
        || { git_input_failure 'RDKit image inputs' 'build inputs must match their committed bytes and modes.'; return 2; }
    mkdir -- "$image_input_directory/context"
    copy_git_blobs 'RDKit image inputs' "$repository_root" "$commit" "$image_input_directory/context" \
        "$image_input_directory/inputs" "${geometry_image_inputs[@]}"
    # copy_git_blobs admits every selected committed record. Required COPY and
    # installed-import consumers reject missing leaves; another ls-tree over
    # these selectors would omit the same missing paths and prove nothing more.
}

source "$repository_root/tools/core_image.sh"

build_geometry_image() {
    build_core_image geometry RDKit preparation:preparation.lock runtime:provider-core-native-install.lock input:nmr-input-install.lock
    if "$print_command"; then return; fi
    source "$repository_root/tools/operator_guidance.sh"
    next_actions=$(next_make_command 'Next, build the controller image from the same verified dependency pool:' \
        build PROFILE=provider "WHEELHOUSE=$wheelhouse_directory")
}

require_geometry_image() {
    require_core_image geometry RDKit geometry_image_inputs
    geometry_image_id=$core_image_id
}

require_geometry_inputs() {
    require_core_inputs geometry RDKit "$@"
}
