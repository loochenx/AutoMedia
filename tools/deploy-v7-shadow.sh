#!/usr/bin/env bash
# Side-by-side AutoMedia v7.0 Go shadow deployer for fnOS NAS (port 1159).
# Strictly read-only against live v6.8 (/vol1/1000/Docker/automedia on port 1158).
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAS_HOST="${NAS_HOST:-192.168.0.4}"
NAS_USER="${NAS_USER:-luochen}"
LIVE_ROOT="${LIVE_ROOT:-/vol1/1000/Docker/automedia}"
SHADOW_ROOT="${SHADOW_ROOT:-/vol1/1000/Docker/automedia-v7-shadow}"
SHADOW_PORT="${SHADOW_PORT:-1159}"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new)
if [[ -f "$HOME/.ssh/id_ed25519_nas_192_168_0_4" ]]; then
  SSH_OPTS+=(-i "$HOME/.ssh/id_ed25519_nas_192_168_0_4" -o IdentitiesOnly=yes)
fi
remote() { ssh "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" "$@"; }

echo "==> 1/5 检查 NAS 架构与 1159 端口"
NAS_ARCH_RAW="$(remote 'uname -m')"
case "$NAS_ARCH_RAW" in
  x86_64|amd64) GOARCH="amd64" ;;
  aarch64|arm64) GOARCH="arm64" ;;
  *) echo "不支持的 NAS 架构: $NAS_ARCH_RAW" >&2; exit 1 ;;
esac
echo "NAS 架构: $NAS_ARCH_RAW -> linux/$GOARCH"

echo "==> 2/5 本地零 CGO 交叉编译 v7 Go 二进制 (linux/$GOARCH)"
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/automedia-v7-build.XXXXXX")"
trap 'rm -rf "$BUILD_DIR"' EXIT
(
  cd "$ROOT"
  CGO_ENABLED=0 GOOS=linux GOARCH="$GOARCH" go build -trimpath -ldflags="-s -w" -o "$BUILD_DIR/automedia" ./cmd/automedia
  CGO_ENABLED=0 GOOS=linux GOARCH="$GOARCH" go build -trimpath -ldflags="-s -w" -o "$BUILD_DIR/automedia-migrate" ./cmd/automedia-migrate
)
if [[ ! -f "$ROOT/WebFrontend/dist/index.html" ]]; then
  echo "==> 构建 WebFrontend/dist"
  npm --prefix "$ROOT/WebFrontend" run build
fi

echo "==> 3/5 上传二进制与前端静态产物到 $SHADOW_ROOT"
remote "mkdir -p '$SHADOW_ROOT/bin' '$SHADOW_ROOT/data' '$SHADOW_ROOT/WebFrontend/dist'"
scp "${SSH_OPTS[@]}" "$BUILD_DIR/automedia" "$BUILD_DIR/automedia-migrate" "$NAS_USER@$NAS_HOST:$SHADOW_ROOT/bin/"
COPYFILE_DISABLE=1 tar -C "$ROOT/WebFrontend/dist" -czf - . | remote "tar -xzf - -C '$SHADOW_ROOT/WebFrontend/dist'"

echo "==> 4/5 只读备份 v6.8 SQLite 并物化 v7 双库 (core.db + runtime.db)"
remote "set -eu
chmod +x '$SHADOW_ROOT/bin/automedia' '$SHADOW_ROOT/bin/automedia-migrate'
rm -f /tmp/am_v6_ro_snap.sqlite
python3 -c 'import sqlite3; s=sqlite3.connect(\"$LIVE_ROOT/data/automedia.sqlite\"); d=sqlite3.connect(\"/tmp/am_v6_ro_snap.sqlite\"); s.backup(d); d.close(); s.close()'
rm -rf '$SHADOW_ROOT/data/core.db'* '$SHADOW_ROOT/data/runtime.db'*
'$SHADOW_ROOT/bin/automedia-migrate' --v6-db /tmp/am_v6_ro_snap.sqlite --v7-dir '$SHADOW_ROOT/data' --dry-run=false
rm -f /tmp/am_v6_ro_snap.sqlite
ls -lh '$SHADOW_ROOT/data/'
if [ -f '$LIVE_ROOT/.env' ]; then
  grep -E '^AUTOMEDIA_ADMIN_(USERNAME|PASSWORD)=' '$LIVE_ROOT/.env' > '$SHADOW_ROOT/.env' || true
fi
python3 - <<'PY'
import json
from pathlib import Path

live_data = Path('$LIVE_ROOT/data')
shadow_env = Path('$SHADOW_ROOT/.env')
lines = []
if shadow_env.exists():
    lines = [l for l in shadow_env.read_text().splitlines() if l.strip()]

cfg_path = live_data / 'config.json'
sec_path = live_data / 'secrets.json'
cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
sec = json.loads(sec_path.read_text()) if sec_path.exists() else {}

def add(k, v):
    if v is not None and str(v).strip() != '':
        lines.append(f'{k}={str(v).strip()}')

# Strictly read-only config sync: TMDB + PanSou + Shadow Mode flag. Never copy 115 cookies!
add('AUTOMEDIA_SHADOW_MODE', 'true')
add('AUTOMEDIA_TMDB_API_KEY', sec.get('tmdb.api_key'))
add('AUTOMEDIA_TMDB_BASE_URL', cfg.get('tmdbAPIBaseURL'))
add('AUTOMEDIA_TMDB_USE_PROXY', 'true' if cfg.get('tmdbUseProxy') else 'false')
add('AUTOMEDIA_PANSOU_URL', cfg.get('pansouAPIAddress'))
add('AUTOMEDIA_PANSOU_TOKEN', sec.get('pansou.token'))
add('HTTP_PROXY', cfg.get('httpProxy'))
add('HTTPS_PROXY', cfg.get('httpProxy'))

shadow_env.write_text('\n'.join(lines) + '\n')
PY
chmod 600 '$SHADOW_ROOT/.env' 2>/dev/null || true
"

echo "==> 5/5 启动隔离影子容器 automedia-v7-shadow (端口 $SHADOW_PORT -> 1158)"
remote "cp /etc/ssl/certs/ca-certificates.crt '$SHADOW_ROOT/ca-certificates.crt'
cat > '$SHADOW_ROOT/Dockerfile' <<'EOF'
FROM scratch
COPY ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY bin/automedia /usr/local/bin/automedia
COPY WebFrontend/dist /app/WebFrontend/dist
WORKDIR /app
EXPOSE 1158
ENTRYPOINT [\"/usr/local/bin/automedia\"]
EOF
cat > '$SHADOW_ROOT/docker-compose.yml' <<'EOF'
services:
  automedia-v7-shadow:
    build:
      context: .
      dockerfile: Dockerfile
    image: automedia-v7-shadow:local
    container_name: automedia-v7-shadow
    restart: unless-stopped
    ports:
      - \"${SHADOW_PORT}:1158\"
    env_file:
      - path: .env
        required: false
    environment:
      - TZ=Asia/Shanghai
      - AUTOMEDIA_ADDR=:1158
      - AUTOMEDIA_DATA_DIR=/data
      - AUTOMEDIA_WEB_DIST=/app/WebFrontend/dist
    volumes:
      - ./data:/data
    mem_limit: 512m
EOF
cd '$SHADOW_ROOT'
docker compose up -d --build
sleep 2
curl -sf 127.0.0.1:${SHADOW_PORT}/readyz && echo ''
"

echo ""
echo "部署完成! 访问地址: ${NAS_HOST}:${SHADOW_PORT} (账号密码沿用现有 v6.8 .env)"
echo "查看日志: ssh $NAS_USER@$NAS_HOST 'docker logs -f automedia-v7-shadow'"
echo "一键下线: ssh $NAS_USER@$NAS_HOST 'cd $SHADOW_ROOT && docker compose down'"
