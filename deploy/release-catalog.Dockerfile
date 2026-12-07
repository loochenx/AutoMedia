# check=skip=InvalidDefaultArgInFrom

# The build supplies the verified runtime image through this required argument.
ARG AUTOMEDIA_RUNTIME_IMAGE
FROM ${AUTOMEDIA_RUNTIME_IMAGE} AS runtime
FROM scratch
ARG AUTOMEDIA_REVISION
LABEL org.opencontainers.image.revision="${AUTOMEDIA_REVISION}" io.automedia.role="catalog"
COPY release-set.json /release-set.json
COPY --from=runtime /opt/automedia/app-code.zip /app-code.zip
COPY --from=runtime /opt/automedia/code-release.json /code-release.json
