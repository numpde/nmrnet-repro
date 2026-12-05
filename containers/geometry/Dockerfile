# The shared builder supplies the single checked complete environment.
FROM environment
ENV NMRNET_IN_CONTAINER=1 PROVIDER_CORE_IN_CONTAINER=1 NMR_PROVIDER_TOOLS_IN_CONTAINER=1 PYTHONDONTWRITEBYTECODE=1
COPY make/bootstrap/acquisition/acquisition_tool/installer/tools/container_guard.py /usr/local/lib/python3.14/site-packages/acquisition_tool/installer/tools/container_guard.py
COPY nmrnet_provider/ /usr/local/lib/python3.14/site-packages/nmrnet_provider/
COPY nmrnet_inference/ /usr/local/lib/python3.14/site-packages/nmrnet_inference/
COPY tools/ /usr/local/lib/python3.14/site-packages/tools/
COPY requirements/preparation.wheelhouse.lock /opt/rdkit/preparation.wheelhouse.lock
RUN install -d -m 0700 -o 1000 -g 1000 /native/reader /native/smiles \
    && touch /native/reader/.owner-session.lock /native/smiles/.owner-session.lock \
    && chown 1000:1000 /native/reader/.owner-session.lock /native/smiles/.owner-session.lock \
    && chmod 0600 /native/reader/.owner-session.lock /native/smiles/.owner-session.lock
WORKDIR /opt/rdkit
USER 65532:65532
CMD ["python", "-I", "-B", "-c", "import rdkit, numpy, PIL"]
