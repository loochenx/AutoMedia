#!/usr/bin/env bash
# MediaAuto local/CI quality gate.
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
PYTHON="$ROOT/.venv/bin/python"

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
    "$PYTHON" -c 'import sys; assert sys.version_info[:2] == (3, 12), "MediaAuto 要求 Python 3.12"'
}

if wants backend; then
    echo "==> 0. Shell syntax"
    bash -n tools/check.sh tools/deploy-nas.sh

    require_python

    echo "==> 1. Ruff"
    "$PYTHON" -m ruff check app tests

    echo "==> 2. Mypy"
    "$PYTHON" -m mypy app

    echo "==> 3. Pytest + coverage"
    # 736 个测试没有慢的单点，时间摊得很均匀——这种形状最吃并行。``--dist loadfile``
    # 让同一个文件的测试留在同一个 worker 里：conftest 在**导入时**就给每个进程开了
    # 各自的临时数据目录，按文件切分才不会让同一份 fixture 在两个进程里各建一遍。
    "$PYTHON" -m pytest -q -n auto --dist loadfile \
        --cov=app --cov-report=term-missing --cov-fail-under=80
fi

if wants frontend; then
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
        MEDIAAUTO_ADMIN_PASSWORD=check-only-password docker compose config --quiet
    else
        echo "提示: 未安装 Docker，跳过 Compose 配置检查"
    fi
fi

echo "==> 检查通过: ${SECTIONS[*]}"
