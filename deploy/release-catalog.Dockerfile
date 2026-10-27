FROM scratch
ARG MEDIAAUTO_REVISION
LABEL org.opencontainers.image.revision="${MEDIAAUTO_REVISION}" io.mediaauto.role="catalog"
COPY release-set.json /release-set.json
