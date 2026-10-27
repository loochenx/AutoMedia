ARG MEDIAAUTO_RUNTIME_IMAGE
ARG DOCKER_CLIENT_IMAGE=docker:28-cli
FROM ${DOCKER_CLIENT_IMAGE} AS docker_client
FROM ${MEDIAAUTO_RUNTIME_IMAGE}
COPY --from=docker_client /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_client /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --chown=1000:1001 tools/ /controller/
ENV DOCKER_CONFIG=/registry PYTHONPATH=/app HOME=/tmp
WORKDIR /controller
USER 1000:1001
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import json,datetime; p='/vol1/1000/Docker/mediaauto-updates/channel/status/current.json'; d=json.load(open(p)); assert (datetime.datetime.now(datetime.timezone.utc)-datetime.datetime.fromisoformat(d['heartbeatAt'])).total_seconds()<60"]
ENTRYPOINT ["python", "/controller/system_update_controller.py"]
CMD []
