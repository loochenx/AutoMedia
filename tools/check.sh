#!/usr/bin/env bash
# AutoMedia local/CI quality gate.
#
# 不带参数 = 全跑，本地就用这个。CI 把它拆成几条并行的线，各跑一段：
#
#     ./tools/check.sh backend     # shell 语法 + ruff + mypy + pytest
#     ./tools/check.sh frontend    # vitest + 生产构建
#     ./tools/check.sh compose     # docker compose 配置
#
# 分段的意义只在于并行，不在于「可以少跑一段」：CI 上四条线合起来仍是这一个
# 脚本的全部，本地一条命令跑的也是同一份。段名写错要当场报错，不许静悄悄跳过。

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYTHON="${MEDIAAUTO_CHECK_PYTHON:-$ROOT/.venv/bin/python}"

SECTIONS=("$@")
if [[ ${#SECTIONS[@]} -eq 0 ]]; then
    SECTIONS=(backend frontend compose)
fi
for section in "${SECTIONS[@]}"; do
    case "$section" in
        backend | frontend | compose) ;;
        *)
            echo "错误: 不认识的检查段「$section」，可选 backend / frontend / compose"
            exit 2
            ;;
    esac
done
wants() { [[ " ${SECTIONS[*]} " == *" $1 "* ]]; }

require_python() {
    if [[ ! -x "$PYTHON" ]]; then
        echo "错误: 请先用 Python 3.12 创建 .venv 并安装 requirements-dev.txt"
        exit 1
    fi
    "$PYTHON" -c 'import sys; assert sys.version_info[:2] == (3, 12), "AutoMedia 要求 Python 3.12"'
}

if wants backend; then
    echo "==> 0. Shell syntax"
    bash -n tools/check.sh tools/deploy-nas.sh
    sh -n deploy/relay-network-init.sh

    require_python

    echo "==> API schema"
    "$PYTHON" tools/export_api_contracts.py --check

    echo "==> 1. Ruff"
    "$PYTHON" -m ruff check app tests tools/nas_release.py tools/nas_release_probe.py \
        tools/nas_runtime_build.py \
        tools/nas_compose_guard.py tools/nas_offline_boot.py tools/export_api_contracts.py \
        tools/nas_refactor_probe.py tools/nas_refactor_cold.py \
        tools/release_bundle.py tools/system_update_controller.py tools/nas_update_install.py \
        tools/agent_group.py tools/nas_official_agent.py tools/compose_file.py tools/nas_compose_repair.py \
        tools/release_catalog.py tools/suite_update.py tools/suite_probe.py tools/updater_health.py tools/official_versions.py tools/update_feedback.py \
        tools/publish_release_set.py tools/bootstrap_suite_updates.py tools/suite_integration.py tools/upstream_batch.py \
        tools/image_deployment.py tools/task_recovery_audit.py tools/nas_background_workload.py tools/rex_subscription_diagnostic.py

    echo "==> 2. Mypy"
    "$PYTHON" -m mypy app tests/current_pipeline.py

    echo "==> 3. Pytest + coverage"
    # 736 个测试没有慢的单点，时间摊得很均匀——这种形状最吃并行。``--dist loadfile``
    # 让同一个文件的测试留在同一个 worker 里：conftest 在**导入时**就给每个进程开了
    # 各自的临时数据目录，按文件切分才不会让同一份 fixture 在两个进程里各建一遍。
    "$PYTHON" -m pytest -q -n auto --dist loadfile \
        --cov=app --cov-report=term-missing --cov-fail-under=80
fi

if wants frontend; then
    echo "==> API client contracts"
    npm --prefix WebFrontend run contracts:check

    echo "==> 4. ESLint"
    npm --prefix WebFrontend run lint

    echo "==> 5. React unit tests"
    npm --prefix WebFrontend run test

    echo "==> 6. React production build"
    npm --prefix WebFrontend run build
fi

if wants compose; then
    echo "==> 7. Docker Compose"
    if command -v docker >/dev/null 2>&1; then
        python3 - "$ROOT" <<'COMPOSE_CHECK'
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

root = Path(sys.argv[1])
raw = (root / "docker-compose.yml").read_text()
try:
    deployed = json.loads(raw)
except ValueError:
    deployed = None
environment = os.environ.copy()
with ExitStack() as cleanup:
    managed_yaml = raw.partition("\n")[0].casefold() in (
        "# automedia managed runtime compose",
        "# mediaauto managed runtime compose",
    )
    if managed_yaml or (isinstance(deployed, dict) and isinstance(deployed.get("services"), dict)):
        # The NAS keeps resolved private YAML (legacy JSON is also accepted).
        # Compare it with the template
        # using its actual env file, without shell overrides winning precedence.
        env_file = root / ".env"
        if not env_file.is_file():
            raise SystemExit("Frozen runtime Compose requires its existing .env")
        for line in env_file.read_text().splitlines():
            key = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            if key:
                environment.pop(key[1], None)
    else:
        # Repository validation never reads a developer's private .env.
        fixture = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="mediaauto-compose-check-")))
        (fixture / "pansou.env").write_text("")
        env_file = Path("/dev/null")
        environment.update(MEDIAAUTO_ADMIN_PASSWORD="check-only-password", MEDIAAUTO_COOKIE_SECURE="false",
            DRIVEMBY_SIZE_RELAY_IMAGE="validation-only-relay",
            PANSOU_ENV_FILE=str(fixture / "pansou.env"),
            DRIVEMBY_SIZE_EVIDENCE_DIR=str(fixture / "evidence"), DRIVEMBY_SIZE_STATUS_DIR=str(fixture / "status"),
            MEDIAAUTO_STRM_SIGN_KEY=str(fixture / "sign.key"), DRIVEMBY_SNAPSHOT_LEASE_SECONDS="300")
    configs = []
    for relative in ("docker-compose.yml", "deploy/mediaauto-runtime.compose.yml"):
        result = subprocess.run(["docker", "compose", "--project-name", "mediaauto",
            "--project-directory", str(root), "--env-file", str(env_file),
            "-f", str(root / relative), "config", "--format", "json"],
            capture_output=True, text=True, check=False, env=environment)
        if result.returncode:
            raise SystemExit("Compose validation failed: " + relative)
        try:
            configs.append(json.loads(result.stdout))
        except ValueError:
            raise SystemExit("Compose returned invalid JSON: " + relative) from None
    if env_file == root / ".env":
        from tools.nas_compose_guard import effective_config
        configs = [effective_config(config) for config in configs]
    if configs[0] != configs[1]:
        raise SystemExit("Root and migration Compose templates differ")
COMPOSE_CHECK
    else
        echo "提示: 未安装 Docker，跳过 Compose 配置检查"
    fi
fi

echo "==> 检查通过: ${SECTIONS[*]}"
