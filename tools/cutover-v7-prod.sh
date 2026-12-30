#!/usr/bin/env bash
# Production cutover automation for AutoMedia v7.0 Go on fnOS NAS (ports 1158 & 11580).
# Safe by default: runs in --dry-run mode unless explicitly passed --apply.
set -Eeuo pipefail

MODE="dry-run"
for arg in "$@"; do
  case "$arg" in
    --dry-run) MODE="dry-run" ;;
    --apply)   MODE="apply" ;;
    -h|--help)
      cat <<'USAGE'
Usage: tools/cutover-v7-prod.sh [--dry-run | --apply]

  --dry-run  (default) Read-only pre-flight check against NAS; never touches live v6.8.
  --apply    Execute full production cutover (backup -> stop v6.8 -> migrate -> start v7.0).
USAGE
      exit 0
      ;;
    *)
      echo "未知参数: $arg (支持 --dry-run 或 --apply)" >&2
      exit 2
      ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAS_HOST="${NAS_HOST:-192.168.0.4}"
NAS_USER="${NAS_USER:-luochen}"
LIVE_ROOT="${LIVE_ROOT:-/vol1/1000/Docker/automedia}"
PROD_ROOT="${PROD_ROOT:-/vol1/1000/Docker/automedia-v7-prod}"
MEDIA_ROOT="${MEDIA_ROOT:-/vol1/1000/Media}"
V6_CONTAINER="${V6_CONTAINER:-automedia}"
V7_CONTAINER="${V7_CONTAINER:-automedia-v7-prod}"
MAIN_PORT="${MAIN_PORT:-1158}"
REDIRECT_PORT="${REDIRECT_PORT:-11580}"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new)
if [[ -f "$HOME/.ssh/id_ed25519_nas_192_168_0_4" ]]; then
  SSH_OPTS+=(-i "$HOME/.ssh/id_ed25519_nas_192_168_0_4" -o IdentitiesOnly=yes)
fi
remote() { ssh "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" "$@"; }

echo "==> 模式: $MODE (目标 NAS: $NAS_USER@$NAS_HOST, 主端口 $MAIN_PORT, 重定向端口 $REDIRECT_PORT)"

echo "==> 1/8 检查本地构建工具链与前端产物"
command -v go >/dev/null 2>&1 || { echo "未找到 go 工具链" >&2; exit 1; }
echo "Go 版本: $(go version)"
if [[ -f "$ROOT/WebFrontend/dist/index.html" ]]; then
  echo "WebFrontend/dist: 就绪"
else
  if [[ "$MODE" == "dry-run" ]]; then
    echo "WebFrontend/dist: 未构建（--apply 时会自动执行 npm run build）"
  else
    echo "构建 WebFrontend/dist..."
    npm --prefix "$ROOT/WebFrontend" run build
  fi
fi

echo "==> 2/8 检查 NAS 连通性、架构与生产前置条件"
NAS_ARCH_RAW="$(remote 'uname -m')"
case "$NAS_ARCH_RAW" in
  x86_64|amd64) GOARCH="amd64" ;;
  aarch64|arm64) GOARCH="arm64" ;;
  *) echo "不支持的 NAS 架构: $NAS_ARCH_RAW" >&2; exit 1 ;;
esac
echo "NAS 架构: $NAS_ARCH_RAW -> linux/$GOARCH"

remote "set -eu
test ! -e '$LIVE_ROOT/data/core.db' || { echo '当前目录已运行 v7，请在原项目更新镜像' >&2; exit 1; }
test ! -e '$PROD_ROOT/data/core.db' && test ! -e '$PROD_ROOT/data/runtime.db' || { echo '迁移目标已有数据库，请核对目录' >&2; exit 1; }
test -f '$LIVE_ROOT/data/automedia.sqlite' || { echo '缺少 v6.8 数据库: $LIVE_ROOT/data/automedia.sqlite' >&2; exit 1; }
test -f '$LIVE_ROOT/data/strm-sign.key' || { echo '缺少 STRM 签名密钥: $LIVE_ROOT/data/strm-sign.key' >&2; exit 1; }
test -d '$MEDIA_ROOT' || { echo '缺少媒体目录: $MEDIA_ROOT' >&2; exit 1; }
KEY_BYTES=\$(wc -c < '$LIVE_ROOT/data/strm-sign.key' | tr -d ' ')
DB_SIZE=\$(du -h '$LIVE_ROOT/data/automedia.sqlite' | awk '{print \$1}')
V6_STATE=\$(docker inspect -f '{{.State.Status}}' '$V6_CONTAINER' 2>/dev/null | head -n1)
V6_STATE=\${V6_STATE:-missing}
V7_STATE=\$(docker inspect -f '{{.State.Status}}' '$V7_CONTAINER' 2>/dev/null | head -n1)
V7_STATE=\${V7_STATE:-not-created}
COOKIE_OK=\$(python3 - <<'PY'
import json, sqlite3
from pathlib import Path
found = False
db_path = Path('$LIVE_ROOT/data/automedia.sqlite')
if db_path.exists():
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        row = conn.execute(\"SELECT value FROM cloud_drive_config WHERE key='cookie' AND TRIM(IFNULL(value,'')) != '' LIMIT 1\").fetchone()
        if row and row[0]:
            found = True
    finally:
        conn.close()
if not found:
    sec_path = Path('$LIVE_ROOT/data/secrets.json')
    if sec_path.exists():
        sec = json.loads(sec_path.read_text())
        for k in ('pan115.cookie', '115.cookie', 'cookie'):
            if str(sec.get(k) or '').strip():
                found = True
                break
print('yes' if found else 'no')
PY
)
echo \"v6.8 DB: $LIVE_ROOT/data/automedia.sqlite (\$DB_SIZE)\"
echo \"strm-sign.key: \${KEY_BYTES} bytes\"
echo \"115 cookie detected (value hidden): \$COOKIE_OK\"
echo \"容器状态: $V6_CONTAINER=\$V6_STATE | $V7_CONTAINER=\$V7_STATE\"
"

if [[ "$MODE" == "dry-run" ]]; then
  cat <<PLAN

[DRY-RUN 通过] 未对线上 $V6_CONTAINER ($MAIN_PORT/$REDIRECT_PORT) 做任何修改。
正式切流请执行:
  bash ./tools/cutover-v7-prod.sh --apply

--apply 将依次执行:
  3/8 本地零 CGO 交叉编译 linux/$GOARCH (automedia + automedia-migrate)
  4/8 上传二进制与前端并预构建离线镜像 $V7_CONTAINER:local（v6.8 仍在服务，最小化停机窗口）
  5/8 停止 $V6_CONTAINER 并对 $LIVE_ROOT/data 执行时间戳全量备份 (data.bak_<TS>)
  6/8 运行 automedia-migrate 迁移至 $PROD_ROOT/data 并原样复制 strm-sign.key (0600)
  7/8 在 NAS 本机生成 $PROD_ROOT/.env (0600, 不回显任何密钥, AUTOMEDIA_SHADOW_MODE=false)
  8/8 启动 $V7_CONTAINER ($MAIN_PORT & $REDIRECT_PORT, 挂载 $MEDIA_ROOT:/media) 并验收 /healthz + /readyz

30 秒即时回滚命令:
  bash ./tools/rollback-v6-prod.sh
PLAN
  exit 0
fi

echo "==> 3/8 本地零 CGO 交叉编译 v7 Go 二进制 (linux/$GOARCH)"
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/automedia-v7-prod-build.XXXXXX")"
trap 'rm -rf "$BUILD_DIR"' EXIT
(
  cd "$ROOT"
  CGO_ENABLED=0 GOOS=linux GOARCH="$GOARCH" go build -trimpath -ldflags="-s -w" -o "$BUILD_DIR/automedia" ./cmd/automedia
  CGO_ENABLED=0 GOOS=linux GOARCH="$GOARCH" go build -trimpath -ldflags="-s -w" -o "$BUILD_DIR/automedia-migrate" ./cmd/automedia-migrate
)

echo "==> 4/8 上传二进制与前端并预构建离线镜像（停机前完成）"
remote "mkdir -p '$PROD_ROOT/bin' '$PROD_ROOT/data' '$PROD_ROOT/WebFrontend/dist'"
scp "${SSH_OPTS[@]}" "$BUILD_DIR/automedia" "$BUILD_DIR/automedia-migrate" "$NAS_USER@$NAS_HOST:$PROD_ROOT/bin/"
COPYFILE_DISABLE=1 tar -C "$ROOT/WebFrontend/dist" -czf - . | remote "tar -xzf - -C '$PROD_ROOT/WebFrontend/dist'"

remote "set -eu
chmod +x '$PROD_ROOT/bin/automedia' '$PROD_ROOT/bin/automedia-migrate'
cp /etc/ssl/certs/ca-certificates.crt '$PROD_ROOT/ca-certificates.crt'
cat > '$PROD_ROOT/Dockerfile' <<'EOF'
FROM scratch
COPY ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY bin/automedia /usr/local/bin/automedia
COPY WebFrontend/dist /app/WebFrontend/dist
WORKDIR /app
EXPOSE 1158 11580
ENTRYPOINT [\"/usr/local/bin/automedia\"]
EOF
cat > '$PROD_ROOT/docker-compose.yml' <<EOF
services:
  automedia-v7-prod:
    build:
      context: .
      dockerfile: Dockerfile
    image: automedia-v7-prod:local
    container_name: ${V7_CONTAINER}
    restart: unless-stopped
    stop_grace_period: 30s
    ports:
      - \"${MAIN_PORT}:1158\"
      - \"${REDIRECT_PORT}:11580\"
    env_file:
      - path: .env
        required: false
    environment:
      - TZ=Asia/Shanghai
      - AUTOMEDIA_ADDR=:1158
      - AUTOMEDIA_REDIRECT_ADDR=:11580
      - AUTOMEDIA_DATA_DIR=/data
      - AUTOMEDIA_WEB_DIST=/app/WebFrontend/dist
      - AUTOMEDIA_STRM_KEY_PATH=/data/strm-sign.key
    volumes:
      - ./data:/data
      - ${MEDIA_ROOT}:/media
    mem_limit: 512m
EOF
cd '$PROD_ROOT'
docker compose build
"

# Verify the live mount before downtime, then repeat against the stopped snapshot.
import_inventory() {
  remote "set -eu
test ! -e '$PROD_ROOT/data/core.db' && test ! -e '$PROD_ROOT/data/runtime.db' || exit 1
python3 - <<'PY'
import json, subprocess
from pathlib import Path
data = Path('$LIVE_ROOT/data')
cfg = json.loads((data / 'config.json').read_text()) if (data / 'config.json').exists() else {}
if (cfg.get('localMediaRoot') or '/media') != '/media':
    raise SystemExit('请先核对原媒体挂载，自定义容器路径不能自动切换')
subprocess.run([
    '$PROD_ROOT/bin/automedia-migrate', '--v6-db', str(data / 'automedia.sqlite'),
    '--v7-dir', '$PROD_ROOT/data', '--dry-run=$1', '--media-root', '$MEDIA_ROOT',
    '--signing-key', str(data / 'strm-sign.key'), '--local-root', '/media',
    '--cloud-root', cfg.get('targetDir') or '/Media',
], check=True)
PY
"
}
import_inventory true

echo "==> 5/8 停止 v6.8 容器 ($V6_CONTAINER) 并创建时间戳备份"
TS="$(date +%Y%m%d_%H%M%S)"
remote "set -eu
docker stop '$V6_CONTAINER'
cp -a '$LIVE_ROOT/data' '$LIVE_ROOT/data.bak_${TS}'
echo '备份完成: $LIVE_ROOT/data.bak_${TS}'
"

echo "==> 6/8 迁移静态 v6.8 SQLite 至 v7 双库并复制 strm-sign.key"
if ! import_inventory false; then
  remote "docker start '$V6_CONTAINER'"
  exit 1
fi
remote "set -eu
cp -p '$LIVE_ROOT/data/strm-sign.key' '$PROD_ROOT/data/strm-sign.key'
chmod 600 '$PROD_ROOT/data/strm-sign.key'
ls -lh '$PROD_ROOT/data/'
"

echo "==> 7/8 在 NAS 本机同步生产 .env（静默写入，不打印任何密钥）"
remote "set -eu
python3 - <<'PY'
import json, sqlite3
from pathlib import Path

live_root = Path('$LIVE_ROOT')
live_data = live_root / 'data'
prod_env = Path('$PROD_ROOT/.env')

env_map = {}
live_env_file = live_root / '.env'
if live_env_file.exists():
    for raw in live_env_file.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        if k in ('AUTOMEDIA_ADMIN_USERNAME', 'AUTOMEDIA_ADMIN_PASSWORD'):
            env_map[k] = v.strip()

cfg_path = live_data / 'config.json'
sec_path = live_data / 'secrets.json'
cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
sec = json.loads(sec_path.read_text()) if sec_path.exists() else {}

def put(k, v):
    if v is None:
        return
    s = str(v).replace('\r', '').replace('\n', '').strip()
    if s:
        env_map[k] = s

put('AUTOMEDIA_SHADOW_MODE', 'false')
put('AUTOMEDIA_REDIRECT_BASE_URL', cfg.get('redirectBaseURL'))
put('AUTOMEDIA_CLOUD_MEDIA_ROOT', cfg.get('targetDir'))
put('AUTOMEDIA_CLOUD_TEMP_ROOT', cfg.get('tempDir'))
put('AUTOMEDIA_LOCAL_STRM_ROOT', cfg.get('localMediaRoot'))
put('AUTOMEDIA_TMDB_API_KEY', sec.get('tmdb.api_key'))
put('AUTOMEDIA_TMDB_BASE_URL', cfg.get('tmdbAPIBaseURL'))
if 'tmdbUseProxy' in cfg and type(cfg['tmdbUseProxy']) is bool:
    put('AUTOMEDIA_TMDB_USE_PROXY', 'true' if cfg['tmdbUseProxy'] else 'false')
put('AUTOMEDIA_PANSOU_URL', cfg.get('pansouAPIAddress'))
put('AUTOMEDIA_PANSOU_TOKEN', sec.get('pansou.token'))
put('HTTP_PROXY', cfg.get('httpProxy'))
put('HTTPS_PROXY', cfg.get('httpProxy'))

cookie_val = ''
ua_val = ''
drive_id_val = ''
db_path = live_data / 'automedia.sqlite'
if db_path.exists():
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        rows = conn.execute(
            \"SELECT drive_id, key, value FROM cloud_drive_config WHERE key IN ('cookie','userAgent') ORDER BY drive_id\"
        ).fetchall()
        for did, k, v in rows:
            if k == 'cookie' and not cookie_val and str(v or '').strip():
                cookie_val = str(v).strip()
                if not drive_id_val and str(did or '').strip():
                    drive_id_val = str(did).strip()
            elif k == 'userAgent' and not ua_val and str(v or '').strip():
                ua_val = str(v).strip()
    finally:
        conn.close()

if not cookie_val:
    for k in ('pan115.cookie', '115.cookie', 'cookie'):
        if str(sec.get(k) or '').strip():
            cookie_val = str(sec[k]).strip()
            break

put('AUTOMEDIA_PAN115_COOKIE', cookie_val)
put('AUTOMEDIA_PAN115_UA', ua_val)
put('AUTOMEDIA_PAN115_DRIVE_ID', drive_id_val)

lines = [f'{k}={v}' for k, v in env_map.items()]
prod_env.write_text('\n'.join(lines) + '\n')
print(f'已写入 .env ({len(lines)} 项, cookie_synced={bool(cookie_val)})')
PY
chmod 600 '$PROD_ROOT/.env'
"

echo "==> 8/8 启动 $V7_CONTAINER 并执行切流后冒烟检查"
if ! remote "set -eu
cd '$PROD_ROOT'
docker compose up -d --no-build
for i in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fsS 127.0.0.1:${MAIN_PORT}/healthz >/dev/null 2>&1 \
     && curl -fsS 127.0.0.1:${MAIN_PORT}/readyz >/dev/null 2>&1 \
     && curl -fsS 127.0.0.1:${REDIRECT_PORT}/healthz >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
echo -n 'main /healthz: '; curl -fsS 127.0.0.1:${MAIN_PORT}/healthz; echo ''
echo -n 'main /readyz:  '; curl -fsS 127.0.0.1:${MAIN_PORT}/readyz; echo ''
echo -n 'redir /healthz: '; curl -fsS 127.0.0.1:${REDIRECT_PORT}/healthz; echo ''
"; then
  echo "" >&2
  echo "[切流冒烟失败] 请立即执行 30 秒回滚:" >&2
  echo "  bash ./tools/rollback-v6-prod.sh" >&2
  exit 1
fi

echo ""
echo "正式切流完成! $V7_CONTAINER 已接管 ${NAS_HOST}:${MAIN_PORT} 与 :${REDIRECT_PORT}"
echo "如发现任何异常，30 秒无损回滚: bash ./tools/rollback-v6-prod.sh"
