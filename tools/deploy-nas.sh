#!/usr/bin/env bash
# Upload/build locally checked code; NAS controller owns backup/switch/recovery.
set -Eeuo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAS_HOST="${NAS_HOST:-192.168.0.4}"
NAS_USER="${NAS_USER:-luochen}"
NAS_ROOT="${NAS_ROOT:-/vol1/1000/Docker/automedia}"
NAS_MEDIA_ROOT="${NAS_MEDIA_ROOT:-/vol1/1000/Media}"
NAS_BACKUP_ROOT="${NAS_BACKUP_ROOT:-/vol1/1000/Docker/backups}"
NAS_RECOVERY_IMAGE="${NAS_RECOVERY_IMAGE:-}"
NAS_IDENTITY_FILE="${NAS_IDENTITY_FILE:-}"
SKIP_CHECKS=0
DRY_RUN=0
for argument in "$@"; do
    case "$argument" in
        --skip-checks) SKIP_CHECKS=1 ;;
        --dry-run) DRY_RUN=1 ;;
        *) echo "用法: $0 [--skip-checks] [--dry-run]" >&2; exit 2 ;;
    esac
done
say() { printf '\n==> %s\n' "$1"; }
fail() { echo "错误: $*" >&2; exit 1; }
quote() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
command -v ssh >/dev/null || fail "未找到 ssh"
command -v tar >/dev/null || fail "未找到 tar"
if [[ "$DRY_RUN" -eq 0 && -z "$NAS_RECOVERY_IMAGE" ]]; then
    fail "请用 NAS_RECOVERY_IMAGE 指定兼容暂停镜像；不自动回退旧镜像"
fi

SSH_OPTS=(-o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new)
if [[ -z "$NAS_IDENTITY_FILE" && "$NAS_HOST" == "192.168.0.4" \
    && -f "$HOME/.ssh/id_ed25519_nas_192_168_0_4" ]]; then
    NAS_IDENTITY_FILE="$HOME/.ssh/id_ed25519_nas_192_168_0_4"
fi
if [[ -n "$NAS_IDENTITY_FILE" ]]; then
    [[ -f "$NAS_IDENTITY_FILE" ]] || fail "SSH 密钥文件不存在"
    SSH_OPTS+=(-i "$NAS_IDENTITY_FILE" -o IdentitiesOnly=yes)
fi
if ssh -o BatchMode=yes "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" true 2>/dev/null; then
    SSH_OPTS+=(-o BatchMode=yes)
else
    if [[ -z "${AUTOMEDIA_NAS_PASSWORD:-}" ]]; then
        read -r -s -p "NAS SSH 密码: " AUTOMEDIA_NAS_PASSWORD
        printf '\n'
    fi
    [[ -n "$AUTOMEDIA_NAS_PASSWORD" ]] || fail "NAS SSH 密码不能为空"
    export AUTOMEDIA_NAS_PASSWORD
    ASKPASS_DIR="$(mktemp -d "${TMPDIR:-/tmp}/automedia-askpass.XXXXXX")"
    printf '#!/bin/sh\nprintf "%%s\\n" "$AUTOMEDIA_NAS_PASSWORD"\n' > "$ASKPASS_DIR/askpass.sh"
    chmod 700 "$ASKPASS_DIR/askpass.sh"
    export DISPLAY=:0 SSH_ASKPASS="$ASKPASS_DIR/askpass.sh" SSH_ASKPASS_REQUIRE=force
    trap 'rm -rf "${ASKPASS_DIR:-}"' EXIT
    SSH_OPTS+=(-o PreferredAuthentications=password -o PubkeyAuthentication=no)
fi
remote() { ssh "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" "$@"; }
STAMP="$(date +%Y%m%d-%H%M%S)-$$"
BACKUP="$NAS_BACKUP_ROOT/automedia-$STAMP"
STAGING="$NAS_ROOT-staging-$STAMP"
STAGING_IMAGE="automedia-staging:$STAMP"
vars="NAS_ROOT=$(quote "$NAS_ROOT") NAS_MEDIA_ROOT=$(quote "$NAS_MEDIA_ROOT") STAGING=$(quote "$STAGING") BACKUP=$(quote "$BACKUP") STAGING_IMAGE=$(quote "$STAGING_IMAGE") RECOVERY_IMAGE=$(quote "$NAS_RECOVERY_IMAGE")"

say "检查 NAS 运行目录"
remote "$vars sh -s" <<'PREFLIGHT'
set -eu
test -d "$NAS_ROOT/data"
test -d "$NAS_MEDIA_ROOT"
test -f "$NAS_ROOT/docker-compose.yml"
test -f "$NAS_ROOT/.env"
grep -q '^AUTOMEDIA_ADMIN_PASSWORD=' "$NAS_ROOT/.env"
command -v docker >/dev/null
command -v python3 >/dev/null
docker compose version >/dev/null
if [ -n "$RECOVERY_IMAGE" ]; then docker image inspect "$RECOVERY_IMAGE" >/dev/null; fi
PREFLIGHT
if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "DRY_RUN_OK: NAS 连接、Compose 和运行目录可用；未备份、构建或切换"
    exit 0
fi
say "检查并构建本地代码"
if [[ "$SKIP_CHECKS" -eq 0 ]]; then
    "$ROOT/tools/check.sh"
else
    # Offline image builds still need a fresh frontend bundle.
    npm --prefix "$ROOT/WebFrontend" run build
fi
say "上传源码并构建候选镜像"
remote "umask 077; mkdir $(quote "$STAGING")" < /dev/null
(
    cd "$ROOT"
    # BSD tar can synthesize AppleDouble from extended attributes. The env
    # flag prevents that; exclusions also remove helpers already on disk.
    COPYFILE_DISABLE=1 tar --exclude='._*' --exclude='*/._*' \
        --exclude='.DS_Store' --exclude='*/.DS_Store' \
        --exclude='./.git' --exclude='./.venv' \
        --exclude='./WebFrontend/node_modules' --exclude='./.coverage' \
        --exclude='./.mypy_cache' --exclude='./.pytest_cache' --exclude='./.ruff_cache' \
        --exclude='*/__pycache__' --exclude='./data' --exclude='./.env' --exclude='./docker-compose.yml' -czf - .
) | remote "tar -xzf - -C $(quote "$STAGING")"
remote "$vars sh -s" <<'BUILD'
set -eu
cp "$NAS_ROOT/.env" "$STAGING/.env"
cp "$STAGING/compose.yaml" "$STAGING/docker-compose.yml"
# Compare the secret-free repository template with the live runtime, then keep
# its exact deployment bytes for nas_release.py's strict cutover guard.
python3 "$STAGING/tools/nas_compose_guard.py" --root "$NAS_ROOT" --staging "$STAGING"
if ! docker build --pull=false -t "$STAGING_IMAGE" "$STAGING" > "$STAGING/build.log" 2>&1; then
    cmp "$NAS_ROOT/requirements.txt" "$STAGING/requirements.txt"
    cmp "$NAS_ROOT/Dockerfile" "$STAGING/Dockerfile"
    base=$(docker inspect --format '{{.Image}}' automedia)
    base_tag="automedia-build-base:${STAGING_IMAGE#*:}"
    docker image tag "$base" "$base_tag"
    python3 "$STAGING/tools/nas_runtime_build.py" --base-image "$base_tag" --output "$STAGING/Dockerfile.offline"
    docker build --network none --pull=false -f "$STAGING/Dockerfile.offline" -t "$STAGING_IMAGE" "$STAGING" >> "$STAGING/build.log" 2>&1
fi
python3 "$STAGING/tools/nas_release.py" prepare --root "$NAS_ROOT" --staging "$STAGING" \
    --backup "$BACKUP" --candidate "$STAGING_IMAGE" --recovery-image "$RECOVERY_IMAGE"
BUILD
say "保存本批备份并验证候选与兼容暂停镜像"
remote "python3 $(quote "$BACKUP/nas_release.py") verify --backup $(quote "$BACKUP") --media-root $(quote "$NAS_MEDIA_ROOT")" < /dev/null
say "切换主服务"
remote "python3 $(quote "$BACKUP/nas_release.py") switch --backup $(quote "$BACKUP")" < /dev/null
say "部署完成"
echo "备份与日志: $BACKUP"
echo "恢复命令: python3 $BACKUP/nas_release.py recover --backup $BACKUP"
