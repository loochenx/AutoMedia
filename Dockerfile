FROM node:22-alpine AS frontend
WORKDIR /frontend
COPY WebFrontend/package.json WebFrontend/package-lock.json ./
RUN npm ci
COPY WebFrontend/ ./
RUN npm run build

FROM python:3.12-slim AS python-builder
ENV VIRTUAL_ENV=/opt/venv
RUN python -m venv "$VIRTUAL_ENV"
ENV PATH="$VIRTUAL_ENV/bin:$PATH"
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM python-builder AS release-bundle
WORKDIR /release
COPY app/ app/
COPY tools/ tools/
COPY deploy/ deploy/
COPY docs/ docs/
COPY tests/ tests/
COPY contracts/ contracts/
COPY WebFrontend/ WebFrontend/
COPY Dockerfile .dockerignore requirements.txt requirements-dev.txt README.md CLAUDE.md pyproject.toml compose.yaml ./
COPY --from=frontend /frontend/dist/ WebFrontend/dist/
RUN python tools/release_bundle.py pack /release /release.tar.gz
ARG AUTOMEDIA_REVISION=development
ARG AUTOMEDIA_VERSION=development
RUN python tools/code_package.py /release /code "$AUTOMEDIA_REVISION" "$AUTOMEDIA_VERSION"

FROM python:3.12-slim AS final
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
COPY --from=release-bundle /code/ /opt/automedia/
COPY --from=release-bundle /release.tar.gz /opt/automedia/release.tar.gz

RUN groupadd --gid 1001 automedia \
    && useradd --uid 1000 --gid 1001 --no-create-home --home-dir /app automedia \
    && mkdir -p /data /media \
    && chown -R 1000:1001 /app /data /media \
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
