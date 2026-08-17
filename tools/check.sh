#!/usr/bin/env bash
# MediaVault local/CI quality gate.

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYTHON="$ROOT/.venv/bin/python"

echo "==> 0. Shell syntax"
bash -n tools/check.sh tools/deploy-nas.sh

if [[ ! -x "$PYTHON" ]]; then
    echo "错误: 请先用 Python 3.12 创建 .venv 并安装 requirements-dev.txt"
    exit 1
fi

"$PYTHON" -c 'import sys; assert sys.version_info[:2] == (3, 12), "MediaVault 要求 Python 3.12"'

echo "==> 1. Ruff"
"$PYTHON" -m ruff check app tests

echo "==> 2. Mypy"
"$PYTHON" -m mypy app

echo "==> 3. Pytest + coverage"
"$PYTHON" -m pytest -q --cov=app --cov-report=term-missing --cov-fail-under=80

echo "==> 4. React unit tests"
npm --prefix WebFrontend run test

echo "==> 5. React production build"
npm --prefix WebFrontend run build

echo "==> 6. Docker Compose"
if command -v docker >/dev/null 2>&1; then
    MEDIAVAULT_ADMIN_PASSWORD=check-only-password docker compose config --quiet
else
    echo "提示: 未安装 Docker，跳过 Compose 配置检查"
fi

echo "==> 全部检查通过"
