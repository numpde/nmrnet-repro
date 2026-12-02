# Use the selected local engine's built-in Dockerfile frontend. An external
# syntax directive would add a registry fetch outside the acquisition owner;
# --network=none and --pull=false do not constrain that independent fetch.
# Existing qualified inference builds use this same local-frontend boundary:
# https://github.com/numpde/nmrnet-repro/blob/ad7048cbb8f0dd1b4d273bfdf47ac58568d34f74/containers/inference/Dockerfile
# Dependency acquisition is a separate explicit lane. This build has no network.
FROM scratch AS checker_wheels
COPY checker-wheels/ /wheelhouse/
FROM scratch AS checker_dependencies
COPY checker-dependencies/ /dependencies/
FROM scratch AS checker_tools
COPY checker-tools/ /checker-tools/
FROM docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff

ENV NMRNET_IN_CONTAINER=1 NMR_PROVIDER_TOOLS_IN_CONTAINER=1 PYTHONDONTWRITEBYTECODE=1
COPY make/bootstrap/acquisition/type_requirements.py /usr/local/lib/python3.14/site-packages/type_requirements.py
COPY make/bootstrap/acquisition/acquisition_tool/installer/tools/ /usr/local/lib/python3.14/site-packages/acquisition_tool/installer/tools/
COPY make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json /opt/provider-tools/installer/release.json
COPY make/bootstrap/acquisition/acquisition_tool/installer/wheels/ /opt/provider-tools/installer/wheels/
RUN python3 -B -m acquisition_tool.installer.tools.installer \
    --record /opt/provider-tools/installer/release.json --pool /opt/provider-tools/installer/wheels
WORKDIR /opt/checker
COPY --from=checker_tools /checker-tools/ /opt/checker-tools/
COPY tools/checker.py tools/artifacts.py tools/container_guard.py ./tools/
COPY requirements/checker-dependencies.json ./requirements/checker-dependencies.json
RUN --mount=type=bind,from=checker_dependencies,source=/dependencies,target=/dependencies,ro \
    --mount=type=bind,from=checker_wheels,source=/wheelhouse,target=/wheelhouse,ro \
    python3 -B -m tools.checker install \
        --declaration /opt/checker/requirements/checker-dependencies.json \
        --directory /dependencies --wheelhouse /wheelhouse \
        --base docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff

# The runtime launcher supplies the caller's nonzero UID/GID explicitly.
USER 65532:65532
WORKDIR /workspace
