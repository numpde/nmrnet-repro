FROM scratch AS preparation_wheels
COPY wheelhouse/preparation/ /wheels/
FROM scratch AS runtime_wheels
COPY wheelhouse/runtime/ /wheels/
COPY wheelhouse/input/ /wheels/
FROM docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff

ENV NMRNET_IN_CONTAINER=1 PROVIDER_CORE_IN_CONTAINER=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/build
COPY make/bootstrap/acquisition/acquisition_tool/__init__.py ./acquisition_tool/__init__.py
COPY make/bootstrap/acquisition/type_requirements.py ./type_requirements.py
COPY make/bootstrap/acquisition/acquisition_tool/installer/tools/ ./acquisition_tool/installer/tools/
COPY make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json /opt/provider-tools/installer/release.json
COPY make/bootstrap/acquisition/acquisition_tool/installer/wheels/ /opt/provider-tools/installer/wheels/
RUN NMR_PROVIDER_TOOLS_IN_CONTAINER=1 python3 -B -m acquisition_tool.installer.tools.installer \
        --record /opt/provider-tools/installer/release.json --pool /opt/provider-tools/installer/wheels
COPY tools/container_guard.py tools/artifacts.py tools/wheelhouse.py tools/rdkit_environment.py ./tools/
COPY requirements/preparation.lock /opt/rdkit/preparation.lock
# Hash verification and installation consume the same frozen, read-only wheels.
# Build networking is disabled by the launcher; no source distributions execute.
COPY tools/provider_environment.py tools/baseline_prepare.py tools/container_resources.py ./tools/
COPY requirements/provider-core-native-install.lock ./requirements/
COPY requirements/nmr-input-install.lock ./requirements/
COPY nmrnet_provider/ ./nmrnet_provider/
COPY nmrnet_inference/ ./nmrnet_inference/
RUN --mount=type=bind,from=preparation_wheels,source=/wheels,target=/wheels \
    --mount=type=bind,from=runtime_wheels,source=/wheels,target=/runtime-wheels \
    NMR_PROVIDER_TOOLS_IN_CONTAINER=1 python3 -B -m tools.rdkit_environment --root /opt/rdkit \
        --wheels /wheels --lock /opt/rdkit/preparation.lock \
    && NMR_PROVIDER_TOOLS_IN_CONTAINER=1 python3 -B -m tools.provider_environment --root /opt/rdkit --source /opt/build \
        --python /opt/rdkit/environment/bin/python --install-lock /opt/build/requirements/provider-core-native-install.lock --input-lock /opt/build/requirements/nmr-input-install.lock --runtime-wheels /runtime-wheels \
    && /opt/rdkit/environment/bin/python -I -B -m nmrnet_provider.worker_main --help \
    && rm -rf /opt/build

WORKDIR /opt/rdkit
RUN install -d -m 0700 -o 1000 -g 1000 /native/reader /native/smiles \
    && touch /native/reader/.owner-session.lock /native/smiles/.owner-session.lock \
    && chown 1000:1000 /native/reader/.owner-session.lock /native/smiles/.owner-session.lock \
    && chmod 0600 /native/reader/.owner-session.lock /native/smiles/.owner-session.lock
USER 65532:65532
CMD ["/opt/rdkit/environment/bin/python", "-I", "-B", "-c", "import rdkit, numpy, PIL"]

ARG GEOMETRY_INPUTS
ARG GEOMETRY_WHEELS
LABEL io.nmrnet-repro.geometry-inputs="${GEOMETRY_INPUTS}"
LABEL io.nmrnet-repro.geometry-wheels="${GEOMETRY_WHEELS}"
