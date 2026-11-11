#!/usr/bin/env bash
# Deploy the current working tree to the configured MediaAuto NAS.

set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Tailscale 地址，在家和在外都通；局域网内也可以 NAS_HOST=192.168.0.4 覆盖。
NAS_HOST="${NAS_HOST:-100.80.0.4}"
NAS_USER="${NAS_USER:-luochen}"
NAS_ROOT="${NAS_ROOT:-/vol1/1000/Docker/mediaauto}"
NAS_MEDIA_ROOT="${NAS_MEDIA_ROOT:-/vol1/1000/Media}"
NAS_BACKUP_ROOT="${NAS_BACKUP_ROOT:-/vol1/1000/Docker/backups}"
SMOKE_HTTP_PORT="${SMOKE_HTTP_PORT:-2158}"
SMOKE_REDIRECT_PORT="${SMOKE_REDIRECT_PORT:-21580}"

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

shell_quote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

command -v ssh >/dev/null 2>&1 || fail "未找到 ssh"
command -v tar >/dev/null 2>&1 || fail "未找到 tar"
[[ -x "$ROOT/tools/check.sh" ]] || fail "缺少 tools/check.sh"

STAMP="$(date +%Y%m%d-%H%M%S)"
# Keep one stable backup directory. A timestamped staging directory is used
# during deployment and is promoted after the new container is ready.
BACKUP="$NAS_BACKUP_ROOT/.mediaauto-$STAMP"
FINAL_BACKUP="$NAS_BACKUP_ROOT/latest"
STAGING="$NAS_ROOT-staging-$STAMP"
PREVIOUS="$NAS_ROOT-previous-$STAMP"
FAILED="$NAS_ROOT-failed-$STAMP"
SMOKE_CONTAINER="mediaauto-staging-check-$STAMP"
STAGING_IMAGE="mediaauto-staging:$STAMP"
ROLLBACK_IMAGE="mediaauto:rollback-$STAMP"

SSH_OPTS=(
    -o ConnectTimeout=10
    -o StrictHostKeyChecking=accept-new
)

# Prefer key authentication when the NAS already trusts this machine. It keeps
# the password out of the process environment entirely and lets the script run
# unattended. BatchMode never prompts, so this probe is safe to run first.
if ssh -o BatchMode=yes "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" true 2>/dev/null; then
    AUTH_MODE="publickey"
    SSH_OPTS+=(-o BatchMode=yes)
else
    AUTH_MODE="password"
    if [[ -z "${MEDIAAUTO_NAS_PASSWORD:-}" ]]; then
        read -r -s -p "NAS SSH 密码: " MEDIAAUTO_NAS_PASSWORD
        printf '\n'
    fi
    [[ -n "$MEDIAAUTO_NAS_PASSWORD" ]] || fail "NAS SSH 密码不能为空"
    export MEDIAAUTO_NAS_PASSWORD

    ASKPASS_DIR="$(mktemp -d "${TMPDIR:-/tmp}/mediaauto-askpass.XXXXXX")"
    ASKPASS="$ASKPASS_DIR/askpass.sh"
    umask 077
    printf '#!/bin/sh\nprintf "%%s\\n" "$MEDIAAUTO_NAS_PASSWORD"\n' > "$ASKPASS"
    chmod 700 "$ASKPASS"
    export DISPLAY=:0 SSH_ASKPASS="$ASKPASS" SSH_ASKPASS_REQUIRE=force

    cleanup_local() { rm -rf "${ASKPASS_DIR:-}"; }
    trap cleanup_local EXIT

    SSH_OPTS+=(
        -o PreferredAuthentications=password
        -o PubkeyAuthentication=no
    )
fi
echo "SSH 认证方式: $AUTH_MODE"

ssh_cmd() {
    ssh "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" "$@" < /dev/null
}

ssh_script() {
    ssh "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" "$@"
}

remote_vars() {
    printf 'NAS_ROOT=%s NAS_MEDIA_ROOT=%s NAS_BACKUP_ROOT=%s BACKUP=%s FINAL_BACKUP=%s STAGING=%s PREVIOUS=%s FAILED=%s STAMP=%s SMOKE_CONTAINER=%s STAGING_IMAGE=%s ROLLBACK_IMAGE=%s SMOKE_HTTP_PORT=%s SMOKE_REDIRECT_PORT=%s' \
        "$(shell_quote "$NAS_ROOT")" "$(shell_quote "$NAS_MEDIA_ROOT")" \
        "$(shell_quote "$NAS_BACKUP_ROOT")" "$(shell_quote "$BACKUP")" \
        "$(shell_quote "$FINAL_BACKUP")" \
        "$(shell_quote "$STAGING")" "$(shell_quote "$PREVIOUS")" \
        "$(shell_quote "$FAILED")" "$(shell_quote "$STAMP")" \
        "$(shell_quote "$SMOKE_CONTAINER")" "$(shell_quote "$STAGING_IMAGE")" \
        "$(shell_quote "$ROLLBACK_IMAGE")" "$(shell_quote "$SMOKE_HTTP_PORT")" \
        "$(shell_quote "$SMOKE_REDIRECT_PORT")"
}

remote_prefix() {
    printf '%s sh -s' "$(remote_vars)"
}

say "检查本地环境"
if [[ "$SKIP_CHECKS" -eq 0 ]]; then
    "$ROOT/tools/check.sh"
else
    echo "已跳过本地完整检查"
fi

say "检查 NAS 连接与运行目录"
ssh_script "$(remote_prefix)" <<'REMOTE_PREFLIGHT'
set -eu
test -d "$NAS_ROOT"
test -d "$NAS_MEDIA_ROOT"
test -f "$NAS_ROOT/docker-compose.yml"
test -f "$NAS_ROOT/.env"
grep -q '^MEDIAAUTO_ADMIN_PASSWORD=' "$NAS_ROOT/.env"
command -v docker >/dev/null 2>&1
docker compose version >/dev/null
command -v curl >/dev/null 2>&1
command -v python3 >/dev/null 2>&1
REMOTE_PREFLIGHT

if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "DRY_RUN_OK: NAS 连接、Compose、运行目录和管理员密码配置均可用"
    exit 0
fi

say "备份 NAS 数据与当前镜像"
ssh_script "$(remote_prefix)" <<'REMOTE_BACKUP'
set -eu
root="$NAS_ROOT"
mkdir -p "$NAS_BACKUP_ROOT"
find "$NAS_BACKUP_ROOT" -maxdepth 1 -mindepth 1 -type d -name '.mediaauto-*' -exec rm -rf -- {} +
mkdir -p "$BACKUP"
mkdir -p "$STAGING"
# Quiesce SQLite before copying the database and WAL files.  A live file copy
# can pass integrity_check while still representing mixed transactions.
was_running=0
restore_on_error() {
    if [ "$was_running" -eq 1 ]; then
        docker compose -f "$root/docker-compose.yml" start >/dev/null 2>&1 || true
    fi
}
# BusyBox/ash (used by some NAS images) does not implement Bash's ERR trap.
# Use the POSIX exit trap so a failed backup never leaves the production
# container stopped, while keeping the trap portable across remote shells.
backup_ok=0
restore_on_exit() {
    status=$?
    if [ "$backup_ok" -ne 1 ]; then
        restore_on_error
    fi
    trap - 0
    exit "$status"
}
trap restore_on_exit 0
if docker ps --format '{{.Names}}' | grep -qx 'mediaauto'; then
    docker inspect mediaauto > "$BACKUP/container.inspect.json"
    was_running=1
    docker compose -f "$root/docker-compose.yml" stop
fi
cp -a "$root/data" "$BACKUP/data"
cp -a "$root/docker-compose.yml" "$root/Dockerfile" "$root/.env" "$BACKUP/"
for name in config.json secrets.json telegram-session.enc telegram-session.key session.key \
            mediaauto.sqlite mediaauto.sqlite-shm mediaauto.sqlite-wal; do
    if [ -e "$root/data/$name" ]; then cp -a "$root/data/$name" "$BACKUP/data/$name"; fi
done
if docker image inspect mediaauto >/dev/null 2>&1; then
    docker image inspect mediaauto > "$BACKUP/image.inspect.json"
    docker image tag mediaauto "$ROLLBACK_IMAGE"
fi
if [ "$was_running" -eq 1 ]; then
    docker compose -f "$root/docker-compose.yml" start
fi
backup_ok=1
printf 'backup=%s\n' "$BACKUP"
REMOTE_BACKUP

say "上传当前工作区"
(
    cd "$ROOT"
    COPYFILE_DISABLE=1 tar \
        --exclude='./.git' --exclude='./.venv' \
        --exclude='./WebFrontend/node_modules' --exclude='./.coverage' \
        --exclude='./.mypy_cache' --exclude='./.pytest_cache' \
        --exclude='./.ruff_cache' --exclude='*/__pycache__' \
        --exclude='./data' -czf - .
) | ssh_script "$(remote_vars) tar -xzf - -C $(shell_quote "$STAGING")"

say "构建并验证临时容器"
ssh_script "$(remote_prefix)" <<'REMOTE_SMOKE'
set -eu
root="$NAS_ROOT"
cp "$root/.env" "$STAGING/.env"
build_log="$BACKUP/build.log"
if ! docker build --pull=false -t "$STAGING_IMAGE" "$STAGING" > "$build_log" 2>&1; then
    if ! docker image inspect mediaauto:latest >/dev/null 2>&1; then
        tail -80 "$build_log" >&2
        exit 1
    fi
    cat > "$STAGING/Dockerfile" <<'OFFLINE_DOCKERFILE'
FROM mediaauto:latest
USER root
COPY app/ /app/app/
COPY WebFrontend/dist/ /app/WebFrontend/dist/
RUN chown -R 1000:1001 /app/app /app/WebFrontend/dist
USER 1000:1001
OFFLINE_DOCKERFILE
    printf '\n离线构建：复用 NAS 现有运行镜像\n' >> "$build_log"
    if ! docker build --pull=false -t "$STAGING_IMAGE" "$STAGING" >> "$build_log" 2>&1; then
        tail -80 "$build_log" >&2
        exit 1
    fi
fi
smoke_data="$STAGING/data-smoke"
cleanup() {
    docker rm -f "$SMOKE_CONTAINER" >/dev/null 2>&1 || true
    rm -rf "$smoke_data"
}
trap cleanup EXIT
cp -a "$BACKUP/data" "$smoke_data"
# The worker stays off in the throwaway container.  It would lease real tasks
# from this copy of the database and act on them for real: submit 115
# transfers, refresh Emby, poll Telegram.  Keeping it off also means the
# migration comparison below measures the migration and nothing else.
docker run -d --name "$SMOKE_CONTAINER" \
    -p "$SMOKE_HTTP_PORT:1158" -p "$SMOKE_REDIRECT_PORT:11580" \
    --env-file "$STAGING/.env" \
    -e MEDIAAUTO_DISABLE_WORKER=true \
    -v "$smoke_data:/data" \
    -v "$NAS_MEDIA_ROOT:/media:ro" \
    "$STAGING_IMAGE" >/dev/null
ready=0
for attempt in $(seq 1 30); do
    if curl -fsS --max-time 3 "http://127.0.0.1:$SMOKE_HTTP_PORT/readyz" > "$BACKUP/ready.json" 2>/dev/null; then
        ready=1
        break
    fi
    sleep 2
done
if [ "$ready" -ne 1 ]; then
    docker logs --tail 80 "$SMOKE_CONTAINER" >&2
    exit 1
fi
curl -fsS --max-time 3 "http://127.0.0.1:$SMOKE_HTTP_PORT/healthz" >/dev/null
docker exec "$SMOKE_CONTAINER" python -c 'import sqlite3; c=sqlite3.connect("/data/mediaauto.sqlite"); assert c.execute("pragma integrity_check").fetchone()[0] == "ok"'
# Compare the untouched backup against the copy the staging container just
# migrated.  This is the only point in the deployment where both the pre- and
# post-migration state exist side by side, so data-repair migrations are
# verified here rather than after the formal switch.
python3 - "$BACKUP/data/mediaauto.sqlite" "$smoke_data/mediaauto.sqlite" <<'MIGRATION_CHECK'
import sqlite3
import sys

TERMINAL = {"completed", "failed"}


def transfers(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(transfer_job)")}
    if "receive_phase" not in columns:
        conn.close()
        return None
    rows = {
        row[0]: (row[1], row[2])
        for row in conn.execute("SELECT id, state, receive_phase FROM transfer_job")
    }
    conn.close()
    return rows


before = transfers(sys.argv[1])
after = transfers(sys.argv[2])
if after is None:
    raise SystemExit("迁移后缺少 transfer_job.receive_phase 列")

stranded = [
    row_id for row_id, (state, phase) in after.items()
    if state in TERMINAL and phase == "submitted"
]
if stranded:
    raise SystemExit(
        f"v40 未生效：{len(stranded)} 行终态转存仍停留在 submitted"
    )

if before is None:
    print("迁移校验: 备份早于 v25，跳过前后比对；终态行均已带结果")
else:
    repaired = 0
    for row_id, (state, phase) in after.items():
        if row_id not in before:
            continue
        old_state, old_phase = before[row_id]
        if (state, phase) == (old_state, old_phase):
            continue
        if state != old_state:
            raise SystemExit(f"迁移改动了 transfer_job.state: {row_id}")
        if old_state not in TERMINAL or old_phase != "submitted":
            raise SystemExit(f"迁移改动了在途转存: {row_id} {old_phase} -> {phase}")
        if phase != old_state:
            raise SystemExit(f"迁移映射结果不符: {row_id} -> {phase}")
        repaired += 1
    in_flight = sum(1 for state, _ in before.values() if state not in TERMINAL)
    print(
        f"迁移校验: 修复 {repaired} 行历史转存，"
        f"{in_flight} 行在途转存未被改动"
    )

# v46 carries the identity of a file into the Emby snapshot so a confirmation
# can tell *this* task's STRM from another release of the same episode.  It is
# pure DDL, so the check is that the columns arrived and that nothing else did:
# an ALTER TABLE that lost rows would take the library's history with it.
ADDED = (
    ("emby_episode_snapshot", "path"),
    ("emby_media_snapshot", "path"),
    ("pipeline_task", "strm_written_at"),
)


def shape(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    columns = {}
    counts = {}
    for table, _ in ADDED:
        found = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        columns[table] = found
        counts[table] = (
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if found else None
        )
    conn.close()
    return columns, counts


before_columns, before_counts = shape(sys.argv[1])
after_columns, after_counts = shape(sys.argv[2])
for table, column in ADDED:
    if column not in after_columns[table]:
        raise SystemExit(f"v46 未生效：{table} 缺少 {column} 列")
    if before_counts[table] is None:
        continue
    if before_counts[table] != after_counts[table]:
        raise SystemExit(
            f"迁移改动了 {table} 的行数：{before_counts[table]} -> {after_counts[table]}"
        )
print(
    "迁移校验: v46 三列已就位，"
    + "、".join(f"{table} {after_counts[table]} 行" for table, _ in ADDED)
    + " 未变"
)

# v68 重新解析每一条 resource_origin 的标题，只为了记下「这条的季号是解析兜底猜
# 出来的」。重解析是它最危险的地方——一旦顺手写回了别的列，事后再也分不清哪一笔
# 是谁写的（v64 就是这么留下的坑）。所以这里逐行比 structured_season：允许出现的
# 变化只有 season_guessed 这一列本身。


def guessed(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(resource_origin)")}
    seasons = {
        row[0]: row[1]
        for row in conn.execute("SELECT id, structured_season FROM resource_origin")
    }
    flagged = (
        conn.execute(
            "SELECT count(*) FROM resource_origin WHERE season_guessed = 1"
        ).fetchone()[0]
        if "season_guessed" in columns else None
    )
    conn.close()
    return columns, seasons, flagged


_, before_seasons, _ = guessed(sys.argv[1])
origin_columns, after_seasons, flagged = guessed(sys.argv[2])
if "season_guessed" not in origin_columns:
    raise SystemExit("v68 未生效：resource_origin 缺少 season_guessed 列")
if len(before_seasons) != len(after_seasons):
    raise SystemExit(
        f"迁移改动了 resource_origin 的行数：{len(before_seasons)} -> {len(after_seasons)}"
    )
moved = [
    row_id for row_id, season in after_seasons.items()
    if before_seasons.get(row_id) != season
]
if moved:
    raise SystemExit(f"v68 动了 structured_season：{len(moved)} 行，例如 {moved[0]}")
print(
    f"迁移校验: v68 在 {len(after_seasons)} 条资源里标出 {flagged} 条兜底季号，"
    "structured_season 逐行未变"
)

# v67 只在同族名单上挂两个空列，等探测作业去填。它唯一可能出的事就是把名单弄丢。
SIBLING = ("seasons_json", "poster_path")


def siblings(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tmdb_sibling)")}
    total = (
        conn.execute("SELECT count(*) FROM tmdb_sibling").fetchone()[0]
        if columns else None
    )
    conn.close()
    return columns, total


before_sibling, before_total = siblings(sys.argv[1])
after_sibling, after_total = siblings(sys.argv[2])
missing = [column for column in SIBLING if column not in after_sibling]
if missing:
    raise SystemExit(f"v67 未生效：tmdb_sibling 缺少 {'、'.join(missing)}")
if before_total is not None and before_total != after_total:
    raise SystemExit(f"迁移改动了同族名单的行数：{before_total} -> {after_total}")
print(f"迁移校验: v67 两列已就位，同族名单 {after_total} 行未变")
MIGRATION_CHECK
set -a
. "$STAGING/.env"
set +a
payload=$(python3 -c 'import json,os; print(json.dumps({"password": os.environ["MEDIAAUTO_ADMIN_PASSWORD"]}))')
cookie="$BACKUP/smoke-cookie.txt"
login="$BACKUP/smoke-login.json"
code=$(curl -fsS --max-time 8 -c "$cookie" -H 'Content-Type: application/json' -d "$payload" -o "$login" -w '%{http_code}' "http://127.0.0.1:$SMOKE_HTTP_PORT/api/v1/auth/login")
[ "$code" = 200 ]
python3 -c 'import json,sys; assert json.load(open(sys.argv[1])).get("csrfToken")' "$login"
for path in '/api/v1/library?limit=1' '/api/v1/resources?limit=1' '/api/v1/jobs/summary'; do
    code=$(curl -fsS --max-time 8 -b "$cookie" -o /dev/null -w '%{http_code}' "http://127.0.0.1:$SMOKE_HTTP_PORT$path")
    [ "$code" = 200 ]
done
rm -f "$cookie" "$login"
printf 'smoke=ok\n'
REMOTE_SMOKE

say "切换正式容器"
ssh_script "$(remote_prefix)" <<'REMOTE_SWITCH'
set -eu
root="$NAS_ROOT"
rollback() {
    set +e
    docker compose -f "$root/docker-compose.yml" down >/dev/null 2>&1 || true
    if [ -d "$root" ] && [ -d "$PREVIOUS" ]; then
        mv "$root" "$FAILED" || true
        mv "$PREVIOUS" "$root" || true
        if [ -d "$FAILED/data" ]; then mv "$FAILED/data" "$root/data" || true; fi
    fi
    if docker image inspect "$ROLLBACK_IMAGE" >/dev/null 2>&1; then
        docker image tag "$ROLLBACK_IMAGE" mediaauto >/dev/null 2>&1 || true
    fi
    if [ -f "$root/docker-compose.yml" ]; then
        docker compose -f "$root/docker-compose.yml" up -d --no-build >/dev/null 2>&1 || true
    fi
    echo "正式切换失败，已尝试恢复旧版本；失败目录: $FAILED" >&2
    exit 1
}
docker compose -f "$root/docker-compose.yml" down
mv "$root" "$PREVIOUS"
mv "$STAGING" "$root"
mv "$PREVIOUS/data" "$root/data"
cd "$root"
if ! docker compose build --pull=false > "$BACKUP/deploy-build.log" 2>&1; then
    tail -80 "$BACKUP/deploy-build.log" >&2
    rollback
fi
if ! docker compose up -d > "$BACKUP/deploy-up.log" 2>&1; then
    cat "$BACKUP/deploy-up.log" >&2
    rollback
fi
ready=0
for attempt in $(seq 1 30); do
    if curl -fsS --max-time 3 http://127.0.0.1:1158/readyz > "$BACKUP/formal-ready.json" 2>/dev/null; then
        ready=1
        break
    fi
    sleep 2
done
if [ "$ready" -ne 1 ]; then
    docker compose -f "$root/docker-compose.yml" logs --tail 80 >&2 || true
    rollback
fi
# Keep only the stable backup folder after a successful switch. The old source
# tree is no longer needed once readiness has been verified.
rm -rf "$FINAL_BACKUP"
mv "$BACKUP" "$FINAL_BACKUP"
rm -rf "$PREVIOUS" "$FAILED"
# Rollback and staging tags are only needed while switching. Keeping them after
# a successful deployment would recreate the old-image buildup this script is
# intended to avoid.
docker image rm "$ROLLBACK_IMAGE" "$STAGING_IMAGE" >/dev/null 2>&1 || true
printf 'formal=ready\nbackup=%s\n' "$FINAL_BACKUP"
REMOTE_SWITCH

say "部署完成"
echo "NAS: $NAS_HOST"
echo "备份: $NAS_BACKUP_ROOT/latest"
echo "旧版本目录: 已清理（失败时才保留回滚目录）"
