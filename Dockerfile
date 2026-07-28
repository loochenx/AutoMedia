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

FROM python:3.12-slim
ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MEDIAVAULT_DATA_DIR=/data
WORKDIR /app
COPY --from=python-builder /opt/venv /opt/venv
COPY app/ /app/app/
COPY --from=frontend /frontend/dist/ /app/WebFrontend/dist/

RUN groupadd --gid 1001 mediavault \
    && useradd --uid 1000 --gid 1001 --no-create-home --home-dir /app mediavault \
    && mkdir -p /data /media \
    && chown -R 1000:1001 /app /data /media \
    && chmod 0750 /app /media \
    && chmod 0700 /data

USER 1000:1001
VOLUME ["/data"]
EXPOSE 1158 11580
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:1158/readyz', timeout=3)"]
CMD ["python", "-m", "app.main"]
