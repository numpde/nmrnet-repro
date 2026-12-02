#!/usr/bin/env bash
# Installed-controller build/admission ports geometry_image.sh at 9c0d9b0.
# container.sh retains its original native-client and capture cleanup owners.
# Source/context labels identify committed inputs; immutable IDs identify output.

provider_image_inputs=(containers/provider/Dockerfile containers/provider/Dockerfile.dockerignore
    requirements/provider-core-install.lock requirements/nmr-input-install.lock requirements/wheelhouse-tool-assets.in nmrnet_provider/about/hello.md
    make/bootstrap/acquisition/acquisition_tool/__init__.py
    make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json
    make/bootstrap/acquisition/type_requirements.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/adapters/__init__.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/adapters/pip_install.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py
    make/bootstrap/acquisition/acquisition_tool/installer/tools/installer.py
    make/bootstrap/acquisition/acquisition_tool/installer/wheels/pip-26.2.2-py3-none-any.whl
    nmrnet_inference/predict.py nmrnet_inference/model.py nmrnet_inference/release.py
    nmrnet_inference/prediction_contribution.py tools/artifacts.py tools/container_guard.py
    tools/provider_environment.py tools/provider_image.sh tools/core_image.sh tools/streamed_build.sh host/git_stream_sources.py tools/wheelhouse.py tools/baseline_prepare.py tools/container_resources.py)
# Capture controller bindings; shared runtime code enters only as a locked wheel.
for provider_input in "$repository_root"/nmrnet_provider/*.py; do
    case "$provider_input" in
        */nmrnet_provider/worker_main.py) continue ;;
    esac
    provider_image_inputs+=("${provider_input#"$repository_root"/}")
done
unset provider_input

source "$repository_root/tools/core_image.sh"

capture_provider_inputs() {
    capture_core_inputs controller provider_image_inputs "$1" nmrnet_provider
}

build_provider_image() {
    build_core_image provider controller runtime:provider-core-install.lock input:nmr-input-install.lock
    if "$print_command"; then return; fi
    source "$repository_root/tools/operator_guidance.sh"
    local -a acquisition_interface=()
    if [[ -v NMRNET_NETWORK_INTERFACE_INPUT ]] && [[ -n $NMRNET_NETWORK_INTERFACE_INPUT ]]; then acquisition_interface=("NETWORK_INTERFACE=$NMRNET_NETWORK_INTERFACE_INPUT"); fi
    next_actions=$(
        next_make_command 'If the model archives are not prepared yet:' weights/download ARCHIVE=weight.zip "${acquisition_interface[@]}"
        printf '%s\n' 'Starting the provider requires controller, prediction, geometry and delivery images and both prepared model archives.' \
            'Choose deployments/<name> and configure its provider.toml, Compose bindings. Credentials stay in the common host directory.'
        next_make_command 'Inspect the named deployment:' config 'DEPLOYMENT=<name>'
        printf '%s\n' 'Start the shared proxy and outbox through their SDK owner. Review docs/notes/028_deployment_workflow_port.html before enabling this source port.'
        next_make_command 'Then start the provider:' up 'DEPLOYMENT=<name>'
        printf '%s\n' 'Configuration: https://numpde.github.io/nmrnet-repro/provider.html#provider-startup-configuration'
    )
}

require_provider_image() {
    require_core_image provider controller provider_image_inputs
    provider_image_id=$core_image_id
}
