ARG AUTOMEDIA_PYTHON_BASE=python:3.12-slim
ARG PROBE_RUNTIME_STAGE=ffprobe-runtime
FROM node:22-alpine AS frontend
WORKDIR /frontend
COPY WebFrontend/package.json WebFrontend/package-lock.json ./
RUN npm ci
COPY WebFrontend/ ./
RUN npm run build

FROM ${AUTOMEDIA_PYTHON_BASE} AS python-builder
ENV VIRTUAL_ENV=/opt/venv
RUN python -m venv "$VIRTUAL_ENV"
ENV PATH="$VIRTUAL_ENV/bin:$PATH"
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM ${AUTOMEDIA_PYTHON_BASE} AS ffprobe-reference
# Ship a distro-maintained probe. Runtime access still requires both the
# explicit feature flag and the account-specific HTTPS host allowlist.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && ffprobe -v error -show_entries stream_side_data_list -sections >/dev/null \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /usr/share/doc/automedia-ffprobe \
    && dpkg-query -W ffmpeg > /usr/share/doc/automedia-ffprobe/BUILD-ID

FROM ${AUTOMEDIA_PYTHON_BASE} AS ffprobe-builder
ARG AUTOMEDIA_PYTHON_BASE
COPY deploy/ffprobe/build.sh deploy/ffprobe/REBUILD.md /recipe/
RUN sh /recipe/build.sh

FROM scratch AS ffprobe-source
COPY --from=ffprobe-builder /source-artifact/ /

FROM ${AUTOMEDIA_PYTHON_BASE} AS ffprobe-runtime
LABEL io.automedia.ffprobe.license="LGPL-2.1-or-later" \
    io.automedia.ffprobe.source="/usr/share/doc/automedia-ffprobe/corresponding-source.tar.gz"
COPY --from=ffprobe-builder /runtime/ /
COPY --from=ffprobe-builder /source-layer/ /usr/share/doc/automedia-ffprobe/
RUN ldconfig && ffprobe -v error -show_entries stream_side_data_list -sections >/dev/null \
    && test "$(ffprobe -v error -protocols | awk '/^  / {print $1}' | sort -u)" = pipe \
    && ! command -v ffmpeg

FROM ${PROBE_RUNTIME_STAGE} AS probe-runtime

FROM python-builder AS code-bundle
WORKDIR /release
COPY app/ app/
COPY tools/code_package.py tools/start_application.py tools/runtime_supervisor.py tools/update_owner.py tools/code_update.py tools/code_registry.py tools/nas_release.py tools/nas_migration.py tools/release_catalog.py tools/update_feedback.py tools/
COPY deploy/ deploy/
COPY --from=probe-runtime /usr/share/doc/automedia-ffprobe/BUILD-ID deploy/ffprobe/BUILD-ID
COPY Dockerfile .dockerignore requirements.txt compose.yaml ./
COPY --from=frontend /frontend/dist/ WebFrontend/dist/
ARG AUTOMEDIA_REVISION=development
ARG AUTOMEDIA_VERSION=development
RUN python tools/code_package.py /release /code "$AUTOMEDIA_REVISION" "$AUTOMEDIA_VERSION"

FROM probe-runtime AS final
ARG AUTOMEDIA_REVISION=development
ARG AUTOMEDIA_VERSION=development
LABEL org.opencontainers.image.source="https://github.com/loochenx/AutoMedia" \
    org.opencontainers.image.title="AutoMedia" \
    org.opencontainers.image.version="${AUTOMEDIA_VERSION}" \
    org.opencontainers.image.revision="${AUTOMEDIA_REVISION}" \
    io.automedia.role="normal"
ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AUTOMEDIA_DATA_DIR=/data
WORKDIR /app
COPY --from=python-builder /opt/venv /opt/venv
COPY app/ /app/app/
COPY --from=frontend /frontend/dist/ /app/WebFrontend/dist/
COPY tools/start_application.py /opt/automedia/start.py
COPY --chmod=0444 tools/runtime_supervisor.py /opt/automedia/supervisor.py
COPY --chmod=0444 tools/update_owner.py tools/code_update.py tools/code_package.py tools/code_registry.py tools/nas_release.py tools/nas_migration.py tools/release_catalog.py tools/update_feedback.py /opt/automedia/

COPY --from=code-bundle /code/ /opt/automedia/
COPY compose.yaml /opt/automedia/compose.yaml

RUN groupadd --gid 1001 automedia \
    && useradd --uid 1000 --gid 1001 --no-create-home --home-dir /app automedia \
    && mkdir -p /data /media \
    && chown -R 1000:1001 /app /data /media \
    && mkdir -m 0700 /opt/automedia/private \
    && chmod 0755 /opt/automedia \
    && chmod 0444 /opt/automedia/start.py \
    && chmod 0750 /app /media \
    && chmod 0700 /data

USER 1000:1001
VOLUME ["/data"]
EXPOSE 1158 11580
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:1158/readyz', timeout=3)"]
CMD ["python", "/opt/automedia/start.py"]
