# The shared builder supplies the single checked complete environment.
FROM environment
ENV PROVIDER_CORE_IN_CONTAINER=1 NMR_PROVIDER_TOOLS_IN_CONTAINER=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=hub /container_guard.py /usr/local/lib/python3.14/site-packages/acquisition_tool/installer/tools/container_guard.py
COPY ./ /usr/local/lib/python3.14/site-packages/nmrnet_provider/
COPY --from=inference / /usr/local/lib/python3.14/site-packages/nmrnet_inference/
COPY --from=tools /*.py /usr/local/lib/python3.14/site-packages/tools/
RUN install -d -m 0700 -o 1000 -g 1000 /srv/nmrnet/attempts /route
COPY --from=requirements /provider.wheelhouse.lock /opt/provider/provider.wheelhouse.lock
WORKDIR /opt/provider
USER 65532:65532
ENTRYPOINT ["python", "-I", "-B", "-m", "nmrnet_provider.process"]
