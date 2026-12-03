FROM scratch AS science_inputs
COPY wheelhouse/science/ /wheels/
FROM scratch AS runtime_wheels
COPY wheelhouse/runtime/ /wheels/
COPY wheelhouse/input/ /wheels/
FROM docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff

# Build-time repository tools use the same admission marker as contained runtime lanes.
ENV NMRNET_IN_CONTAINER=1 \
    PROVIDER_CORE_IN_CONTAINER=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OMP_NUM_THREADS=2 \
    MKL_NUM_THREADS=2

WORKDIR /opt/build
COPY make/bootstrap/acquisition/type_requirements.py ./type_requirements.py
COPY make/bootstrap/acquisition/acquisition_tool/__init__.py ./acquisition_tool/__init__.py
COPY make/bootstrap/acquisition/acquisition_tool/installer/tools/ ./acquisition_tool/installer/tools/
COPY make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json /opt/provider-tools/installer/release.json
COPY make/bootstrap/acquisition/acquisition_tool/installer/wheels/ /opt/provider-tools/installer/wheels/
RUN NMR_PROVIDER_TOOLS_IN_CONTAINER=1 python3 -B -m acquisition_tool.installer.tools.installer \
    --record /opt/provider-tools/installer/release.json --pool /opt/provider-tools/installer/wheels
COPY tools/container_guard.py tools/artifacts.py tools/wheelhouse.py tools/build_unicore.py ./tools/
COPY requirements/inference.lock requirements/unicore-source.json /opt/inference/
RUN --mount=type=bind,from=science_inputs,source=/wheels,target=/wheelhouse \
    python3 -m pip install --no-index --require-hashes --only-binary=:all: \
        --find-links /wheelhouse --no-cache-dir --disable-pip-version-check \
        -r /opt/inference/inference.lock \
    && python3 -B -m tools.build_unicore \
        /wheelhouse /opt/inference/unicore-source.json \
    && python3 -m pip check

COPY tools/provider_environment.py tools/baseline_prepare.py tools/container_resources.py ./tools/
COPY requirements/provider-core-native-install.lock ./requirements/
COPY requirements/nmr-input-install.lock ./requirements/
COPY nmrnet_provider/ ./nmrnet_provider/
COPY nmrnet_inference/ ./nmrnet_inference/
RUN --mount=type=bind,from=runtime_wheels,source=/wheels,target=/runtime-wheels \
    NMR_PROVIDER_TOOLS_IN_CONTAINER=1 python3 -B -m tools.provider_environment --root /opt/inference --source /opt/build \
        --python /usr/local/bin/python --install-lock /opt/build/requirements/provider-core-native-install.lock --runtime-wheels /runtime-wheels \
    && python3 -I -B -m nmrnet_provider.worker_main --help \
    && rm -rf /opt/build

# -I children consume image-owned installed upstream code, without PYTHONPATH.
COPY NMRNetplusplus/uninmr/ /usr/local/lib/python3.14/site-packages/uninmr/
COPY NMRNetplusplus/LICENSE /opt/nmrnet/LICENSE
WORKDIR /opt/nmrnet
RUN install -d -m 0700 -o 1000 -g 1000 /native/prediction \
    && touch /native/prediction/.owner-session.lock \
    && chown 1000:1000 /native/prediction/.owner-session.lock \
    && chmod 0600 /native/prediction/.owner-session.lock
USER 65532:65532
CMD ["python3", "-B", "-c", "import torch, unicore, uninmr, uninmr.infer; assert torch.version.cuda is None; assert torch.get_default_dtype() == torch.float32; print('Inference imports passed: CPU float32; torch=' + torch.__version__)"]

ARG NMRNET_REVISION
ARG INFERENCE_INPUTS
ARG INFERENCE_WHEELS
LABEL io.nmrnet-repro.upstream-revision="${NMRNET_REVISION}"
LABEL io.nmrnet-repro.inference-inputs="${INFERENCE_INPUTS}"
LABEL io.nmrnet-repro.inference-wheels="${INFERENCE_WHEELS}"
