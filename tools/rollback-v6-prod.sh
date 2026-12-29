#!/usr/bin/env bash
# 30-second instant rollback from AutoMedia v7.0 Go back to preserved v6.8.0 on fnOS NAS.
set -Eeuo pipefail

MODE="apply"
for arg in "$@"; do
  case "$arg" in
    --dry-run) MODE="dry-run" ;;
    --apply)   MODE="apply" ;;
    -h|--help)
      cat <<'USAGE'
Usage: tools/rollback-v6-prod.sh [--apply | --dry-run]

  --apply    (default) Stop automedia-v7-prod, start preserved v6.8 automedia, and verify healthz.
  --dry-run  Print rollback status and actions without changing running containers.
USAGE
      exit 0
      ;;
    *)
      echo "未知参数: $arg (支持 --apply 或 --dry-run)" >&2
      exit 2
      ;;
  esac
done

NAS_HOST="${NAS_HOST:-192.168.0.4}"
NAS_USER="${NAS_USER:-luochen}"
V6_CONTAINER="${V6_CONTAINER:-automedia}"
V7_CONTAINER="${V7_CONTAINER:-automedia-v7-prod}"
MAIN_PORT="${MAIN_PORT:-1158}"
REDIRECT_PORT="${REDIRECT_PORT:-11580}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new)
if [[ -f "$HOME/.ssh/id_ed25519_nas_192_168_0_4" ]]; then
  SSH_OPTS+=(-i "$HOME/.ssh/id_ed25519_nas_192_168_0_4" -o IdentitiesOnly=yes)
fi
remote() { ssh "${SSH_OPTS[@]}" "$NAS_USER@$NAS_HOST" "$@"; }

if [[ "$MODE" == "dry-run" ]]; then
  echo "==> [DRY-RUN] 检查 NAS 容器状态 ($NAS_USER@$NAS_HOST)"
  remote "
V6_STATE=\$(docker inspect -f '{{.State.Status}}' '$V6_CONTAINER' 2>/dev/null | head -n1)
V6_STATE=\${V6_STATE:-missing}
V7_STATE=\$(docker inspect -f '{{.State.Status}}' '$V7_CONTAINER' 2>/dev/null | head -n1)
V7_STATE=\${V7_STATE:-not-created}
echo \"当前状态: ${V6_CONTAINER}=\$V6_STATE | ${V7_CONTAINER}=\$V7_STATE\"
"
  echo "执行回滚将停止 ${V7_CONTAINER} 并重新启动 ${V6_CONTAINER}，然后校验 :${MAIN_PORT}/healthz 与 :${REDIRECT_PORT}/healthz。"
  exit 0
fi

echo "==> 1/3 停止 v7.0 生产容器 ($V7_CONTAINER)"
remote "docker stop '$V7_CONTAINER' 2>/dev/null || true"

echo "==> 2/3 启动保留的 v6.8.0 容器 ($V6_CONTAINER)"
remote "docker start '$V6_CONTAINER'"

echo "==> 3/3 校验 v6.8.0 健康检查 (:$MAIN_PORT & :$REDIRECT_PORT)"
remote "set -eu
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  if curl -fsS 127.0.0.1:${MAIN_PORT}/healthz >/dev/null 2>&1 \
     && curl -fsS 127.0.0.1:${REDIRECT_PORT}/healthz >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
echo -n 'v6.8 main /healthz:  '; curl -fsS 127.0.0.1:${MAIN_PORT}/healthz; echo ''
echo -n 'v6.8 redir /healthz: '; curl -fsS 127.0.0.1:${REDIRECT_PORT}/healthz; echo ''
docker ps --filter name='^/${V6_CONTAINER}$' --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
"

echo ""
echo "回滚完成! v6.8.0 ($V6_CONTAINER) 已恢复服务 (${NAS_HOST}:${MAIN_PORT} / :${REDIRECT_PORT})"
