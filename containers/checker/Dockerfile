# The shared builder supplies the single checked complete environment.
FROM environment
ENV NMRNET_IN_CONTAINER=1 PROVIDER_CORE_IN_CONTAINER=1 NMR_PROVIDER_TOOLS_IN_CONTAINER=1 PYTHONDONTWRITEBYTECODE=1
COPY make/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py /usr/local/lib/python3.14/site-packages/acquisition_tool/installer/tools/container_guard.py
COPY nmrnet_provider/ /usr/local/lib/python3.14/site-packages/nmrnet_provider/
COPY nmrnet_inference/ /usr/local/lib/python3.14/site-packages/nmrnet_inference/
COPY tools/ /usr/local/lib/python3.14/site-packages/tools/
# Only the declared Debian closure is assembled here; Python comes from the
# shared complete environment and is never installed as a second graph.
COPY requirements/checker-dependencies.json /opt/checker/dependencies.json
RUN --mount=type=bind,from=checker-dependencies,target=/dependencies,ro \
    python -B -m tools.checker install --declaration /opt/checker/dependencies.json \
        --directory /dependencies --base docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff
WORKDIR /workspace
USER 65532:65532
