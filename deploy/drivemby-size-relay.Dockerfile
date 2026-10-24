ARG MEDIAAUTO_RUNTIME_IMAGE
FROM ${MEDIAAUTO_RUNTIME_IMAGE}
COPY --chown=1000:1001 app/services/drivemby_size_relay.py /app/app/services/drivemby_size_relay.py
COPY --chown=1000:1001 app/services/video_size_publication.py /app/app/services/video_size_publication.py
# Both modules are pure reads: do not import MediaAuto config/runtime.
COPY --chown=1000:1001 app/contracts/strm.py /app/app/contracts/strm.py
COPY --chown=1000:1001 app/services/filesystem_catalog/reader.py /app/app/services/filesystem_catalog/reader.py
HEALTHCHECK NONE
ENTRYPOINT ["python", "-m", "app.services.drivemby_size_relay"]
