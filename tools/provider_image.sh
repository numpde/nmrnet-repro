#!/usr/bin/env bash
# Installed-controller build/admission ports geometry_image.sh at 9c0d9b0.
# container.sh retains its original native-client and capture cleanup owners.
# Source/context labels identify committed inputs; immutable IDs identify output.

provider_image_inputs=(containers/provider/Dockerfile containers/provider/Dockerfile.dockerignore
    requirements/provider-core-install.lock requirements/wheelhouse-tool-assets.in nmrnet_provider/about/hello.md
    host/bootstrap/acquisition/acquisition_tool/__init__.py
    host/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json
    host/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py
    host/bootstrap/acquisition/acquisition_tool/installer/tools/installer.py
    host/bootstrap/acquisition/acquisition_tool/installer/wheels/pip-26.2.2-py3-none-any.whl
    nmrnet_inference/predict.py nmrnet_inference/model.py nmrnet_inference/release.py
    nmrnet_inference/prediction_contribution.py tools/artifacts.py tools/container_guard.py
    tools/provider_deployment.py
    tools/provider_environment.py tools/provider_image.sh tools/core_image.sh tools/streamed_build.sh host/git_stream_sources.py tools/wheelhouse.py tools/baseline_prepare.py tools/container_resources.py)
# Capture controller bindings; shared runtime code enters only as a locked wheel.
for provider_input in "$repository_root"/nmrnet_provider/*.py; do
    case "$provider_input" in
        */nmrnet_provider/worker_main.py|*/nmrnet_provider/native_child.py|*/nmrnet_provider/geometry_worker.py|*/nmrnet_provider/smiles_worker.py) continue ;;
    esac
    provider_image_inputs+=("${provider_input#"$repository_root"/}")
done
unset provider_input

source "$repository_root/tools/core_image.sh"

capture_provider_inputs() {
    capture_core_inputs controller provider_image_inputs nmrnet_provider
}

build_provider_image() {
    build_core_image provider controller
    if "$print_command"; then return; fi
    source "$repository_root/tools/operator_guidance.sh"
    local -a acquisition_interface=()
    if [[ -v NMRNET_NETWORK_INTERFACE_INPUT ]] && [[ -n $NMRNET_NETWORK_INTERFACE_INPUT ]]; then acquisition_interface=("NETWORK_INTERFACE=$NMRNET_NETWORK_INTERFACE_INPUT"); fi
    next_actions=$(
        next_make_command 'If the model archives are not prepared yet:' weights/download ARCHIVE=weight.zip "${acquisition_interface[@]}"
        printf '%s\n' 'Starting the provider requires controller, prediction, geometry and delivery images and both prepared model archives.' \
            'Choose a deployment name. Write config/deployments/<name>/provider.toml and private deployment.toml; put credentials in secrets/deployments/<name>/.'
        printf '%s\n' 'Set [deployment].project and [deployment].gid in config/deployments/<name>/deployment.toml to the shared proxy/outbox project and socket group.'
        next_make_command 'After configuring that deployment, install its inputs:' provider/deployment/install 'DEPLOYMENT=<name>' \
            'SHARED_RUNTIME_IMAGE=sha256:<shared-image-id>'
        printf '%s\n' 'Install freezes and selects a provider input generation; it does not start the provider, proxy or outbox. Start the shared proxy and outbox through nmr-provider-tools before starting this provider.'
        next_make_command 'Then start the provider:' provider/deployment/up 'DEPLOYMENT=<name>'
        printf '%s\n' 'Configuration: https://numpde.github.io/nmrnet-repro/provider.html#provider-startup-configuration'
    )
}

require_provider_image() {
    require_core_image provider controller provider_image_inputs
    provider_image_id=$core_image_id
}
