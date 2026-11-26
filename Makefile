DEV_PYTHON ?= python3.12
export TMPDIR := $(CURDIR)/.tmp

.PHONY: help setup setup-backend setup-frontend git-setup backend frontend check check-backend check-frontend check-compose browsers e2e contracts clean require-root require-python require-node temp

help:
	@printf '%s\n' 'make setup          安装锁定依赖并配置 Git' 'make backend        启动本地后端（先设置 AUTOMEDIA_ADMIN_PASSWORD）' 'make frontend       启动前端' 'make check          完整检查' 'make e2e            浏览器回归' 'make contracts      更新 API 类型' 'make clean          清理缓存和构建产物'

require-root:
	@test -f app/main.py -a -f WebFrontend/package.json || { printf '%s\n' '请在项目根目录运行 make'; exit 1; }

require-python: require-root
	@command -v "$(DEV_PYTHON)" >/dev/null || { printf '%s\n' '请先安装 Python 3.12，或设置 DEV_PYTHON'; exit 1; }
	@"$(DEV_PYTHON)" -c 'import sys; assert sys.version_info[:2] == (3, 12), "需要 Python 3.12"'

require-node: require-root
	@node -e 'if (process.versions.node.split(".")[0] !== "22") throw new Error("请按 .nvmrc 使用 Node.js 22")'

temp: require-root
	@mkdir -p "$(TMPDIR)"

git-setup: require-root
	@git config --local pull.ff only
	@git config --local fetch.prune true
	@git config --local push.default simple

setup: git-setup setup-backend setup-frontend

setup-backend: require-python temp
	@test ! -L .venv || { printf '%s\n' '.venv 不能是指向其他目录的链接'; exit 1; }
	"$(DEV_PYTHON)" -m venv --clear .venv
	.venv/bin/python -m pip install --require-hashes -r requirements-dev.txt

setup-frontend: require-node temp
	npm --prefix WebFrontend ci --no-audit --no-fund

backend: temp
	@test -n "$$AUTOMEDIA_ADMIN_PASSWORD" || { printf '%s\n' '请先设置 AUTOMEDIA_ADMIN_PASSWORD'; exit 1; }
	AUTOMEDIA_DATA_DIR="$(CURDIR)/data/dev" AUTOMEDIA_COOKIE_SECURE=false AUTOMEDIA_DISABLE_WORKER="$${AUTOMEDIA_DISABLE_WORKER:-true}" .venv/bin/python -m app.main

frontend: require-node
	npm --prefix WebFrontend run dev

check: temp
	bash tools/check.sh

check-backend: temp
	bash tools/check.sh backend

check-frontend: require-node temp
	bash tools/check.sh frontend

check-compose: temp
	bash tools/check.sh compose

e2e: require-node temp
	npm --prefix WebFrontend run test:e2e

browsers: require-node temp
	cd WebFrontend && npx --no-install playwright install --with-deps chromium webkit

contracts: require-node temp
	.venv/bin/python tools/export_api_contracts.py
	npm --prefix WebFrontend run contracts:generate

clean: require-root
	rm -rf -- .tmp .mypy_cache .pytest_cache .ruff_cache .coverage htmlcov WebFrontend/dist WebFrontend/test-results WebFrontend/playwright-report
	find app tests tools -type d -name __pycache__ -prune -exec rm -rf -- {} +
	rm -f -- WebFrontend/*.tsbuildinfo
