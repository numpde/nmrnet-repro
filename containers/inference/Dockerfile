# The shared builder supplies the single checked complete environment.
FROM environment
ENV NMRNET_IN_CONTAINER=1 PROVIDER_CORE_IN_CONTAINER=1 NMR_PROVIDER_TOOLS_IN_CONTAINER=1 PYTHONDONTWRITEBYTECODE=1
COPY make/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py /usr/local/lib/python3.14/site-packages/acquisition_tool/installer/tools/container_guard.py
COPY nmrnet_provider/ /usr/local/lib/python3.14/site-packages/nmrnet_provider/
COPY nmrnet_inference/ /usr/local/lib/python3.14/site-packages/nmrnet_inference/
COPY tools/ /usr/local/lib/python3.14/site-packages/tools/
ENV OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
COPY --from=upstream uninmr/ /usr/local/lib/python3.14/site-packages/uninmr/
COPY --from=upstream LICENSE /opt/nmrnet/LICENSE
COPY requirements/inference.wheelhouse.lock requirements/unicore-source.json /opt/inference/
RUN install -d -m 0700 -o 1000 -g 1000 /native/prediction \
    && touch /native/prediction/.owner-session.lock \
    && chown 1000:1000 /native/prediction/.owner-session.lock \
    && chmod 0600 /native/prediction/.owner-session.lock
WORKDIR /opt/nmrnet
RUN python -I -B -c "import torch, unicore, uninmr, uninmr.infer; assert torch.version.cuda is None; assert torch.get_default_dtype() == torch.float32"
USER 65532:65532
CMD ["python", "-I", "-B", "-c", "import torch, unicore, uninmr, uninmr.infer; assert torch.version.cuda is None; assert torch.get_default_dtype() == torch.float32"]
