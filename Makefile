.PHONY: help setup setup-backend setup-frontend backend frontend vet test build docker-build clean require-root require-node
.PHONY: check check-backend check-frontend check-compose check-release verify-nas contracts browsers e2e

help:
	@printf '%s\n' \
		'make setup          下载 Go 模块并按锁文件安装前端依赖' \
		'make setup-backend  下载 Go 模块' \
		'make setup-frontend 安装前端锁定依赖' \
		'make backend        启动本地 Go v7 后端（默认影子模式）' \
		'make frontend       启动前端开发服务器' \
		'make check          执行后端、前端及发布规则检查' \
		'make check-backend  执行 go vet 和竞态测试' \
		'make check-frontend 检查契约、ESLint、单测及生产构建' \
		'make check-release  离线验证发布标签和主线归属' \
		'make verify-nas     只读核对服务和版本，需设置 EXPECTED_VERSION' \
		'make check-compose  校验 v7 Compose 模板（需要 Docker Compose）' \
		'make contracts      从 OpenAPI 快照重新生成并校验前端类型' \
		'make browsers       安装 Playwright Chromium 和 WebKit' \
		'make e2e            运行浏览器回归，可传 E2E_ARGS' \
		'make ci             本地执行快速检查、构建和 PR 浏览器门禁（不发布）' \
		'make browser-smoke  在已构建的 Go/UI 上运行 PR 浏览器冒烟' \
		'make browser-full   在同一构建上运行全套 Playwright（可传分片）' \
		'make vet            运行 go vet' \
		'make test           运行 Go 竞态测试' \
		'make build          构建本地 automedia 与 automedia-migrate' \
		'make docker-build   本地构建 Dockerfile.v7 镜像' \
		'make clean          清理构建产物与前端缓存'

require-root:
	@test -f go.mod -a -f WebFrontend/package.json || { printf '%s\n' '请在项目根目录运行 make'; exit 1; }

require-node: require-root
	@node -e 'if (process.versions.node.split(".")[0] !== "22") throw new Error("请按 .nvmrc 使用 Node.js 22")'

setup: setup-backend setup-frontend

setup-backend: require-root
	go mod download

setup-frontend: require-node
	npm --prefix WebFrontend ci --no-audit --no-fund

backend: require-root
	AUTOMEDIA_ADDR="$${AUTOMEDIA_ADDR:-127.0.0.1:1158}" AUTOMEDIA_SHADOW_MODE="$${AUTOMEDIA_SHADOW_MODE:-true}" \
		AUTOMEDIA_DATA_DIR="$(CURDIR)/data/dev" go run ./cmd/automedia

frontend: require-node
	npm --prefix WebFrontend run dev

check: check-backend check-frontend check-release

check-backend: vet test

check-frontend: require-node
	npm --prefix WebFrontend run contracts:check
	npm --prefix WebFrontend run lint
	npm --prefix WebFrontend test
	npm --prefix WebFrontend run build

check-release: require-root
	bash -n tools/v7-smoke.sh
	bash -n tools/v7-verify.sh
	bash tools/test-v7-release.sh

verify-nas: require-root
	bash tools/v7-verify.sh

check-compose: require-root
	AUTOMEDIA_ADMIN_PASSWORD=ci-template-only docker compose --env-file /dev/null -f docker-compose.v7.yml config --no-env-resolution --quiet
	bash tools/check-v71-compose.sh

contracts: require-node
	npm --prefix WebFrontend run contracts:generate
	npm --prefix WebFrontend run contracts:check

browsers: require-node
	WebFrontend/node_modules/.bin/playwright install chromium webkit

e2e: require-node
	npm --prefix WebFrontend run test:e2e -- $(E2E_ARGS)

vet: require-root
	go vet ./cmd/... ./internal/...

test: require-root
	go test -race -count=1 ./cmd/... ./internal/...

build: require-root
	mkdir -p dist
	go build -trimpath -o dist/automedia ./cmd/automedia
	go build -trimpath -o dist/automedia-migrate ./cmd/automedia-migrate

docker-build: require-root
	docker build -f Dockerfile.v7 -t automedia:v7-local .

clean: require-root
	rm -rf -- dist WebFrontend/dist WebFrontend/test-results WebFrontend/playwright-report
	rm -f -- WebFrontend/*.tsbuildinfo

# Reproduce the exact release/PR browser jobs after the current Go and frontend builds.
.PHONY: ci browser-smoke browser-full browser-real-regressions
ci: check build
	$(MAKE) browser-smoke
	$(MAKE) browser-real-regressions

browser-smoke: require-node
	cd WebFrontend && ./node_modules/.bin/playwright test --config=playwright.gate.config.ts --project=desktop --project=mobile --project=go-process --grep @pr-smoke $(E2E_ARGS)

browser-full: require-node
	cd WebFrontend && ./node_modules/.bin/playwright test --config=playwright.gate.config.ts $(E2E_ARGS)

# Real Go handlers, disposable SQLite fixtures and the built frontend.
# Race coverage runs in check-backend; this browser job has no C compiler dependency.
browser-real-regressions: require-node
	bash -o pipefail -c 'AUTOMEDIA_TEST_INBOX_BROWSER=1 CGO_ENABLED=0 go test -json -count=1 ./internal/api -run "^(TestV6ReviewsInboxFiltersArchivedAndSupersededFailedTransfers|TestCatalogProjectionDoesNotManufactureInboxDecisions)$$" -v | node tools/check-v7-real-browser.mjs'
