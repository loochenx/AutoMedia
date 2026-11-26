ARG AUTOMEDIA_RUNTIME_IMAGE
ARG DOCKER_CLIENT_IMAGE=docker:28-cli
FROM ${DOCKER_CLIENT_IMAGE} AS docker_client
FROM ${AUTOMEDIA_RUNTIME_IMAGE}
LABEL io.automedia.role="updater"
COPY --from=docker_client /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_client /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --chown=1000:1001 tools/*.py /controller/
ENV DOCKER_CONFIG=/registry PYTHONPATH=/app HOME=/tmp
WORKDIR /controller
USER 1000:1001
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "/controller/updater_health.py"]
ENTRYPOINT ["python", "/controller/system_update_controller.py"]
CMD []
