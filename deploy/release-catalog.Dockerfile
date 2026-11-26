FROM scratch
ARG AUTOMEDIA_REVISION
LABEL org.opencontainers.image.revision="${AUTOMEDIA_REVISION}" io.automedia.role="catalog"
COPY release-set.json /release-set.json
