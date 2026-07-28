#!/usr/bin/env bash
# MediaVault Python 健康检查。任何步骤失败即非零退出。

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYTHON="python3"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
    PYTHON="$ROOT/.venv/bin/python"
fi

echo "==> 1. Python 语法检查"
"$PYTHON" -c 'import ast, pathlib; files = list(pathlib.Path("app").rglob("*.py")) + list(pathlib.Path("tests").rglob("*.py")); [ast.parse(path.read_text()) for path in files]; print(f"✓ 已解析 {len(files)} 个 Python 文件")'

echo "==> 2. pytest"
"$PYTHON" -m pytest -q

echo "==> 3. 前端 JavaScript 语法检查"
if command -v node >/dev/null 2>&1; then
    node --check WebFrontend/js/api.js
    node --check WebFrontend/js/app.js
else
    echo "提示: 未安装 Node.js，跳过 JavaScript 语法检查"
fi

echo "==> 4. Docker Compose 配置检查"
if command -v docker >/dev/null 2>&1; then
    MEDIAVAULT_ADMIN_PASSWORD=check-only-password docker compose config --quiet
else
    echo "提示: 未安装 Docker，跳过 Compose 检查"
fi

echo "==> 全部检查通过"
