.PHONY: help setup-frontend backend frontend vet test build docker-build clean require-root require-node

help:
	@printf '%s\n' \
		'make setup-frontend 安装前端锁定依赖' \
		'make backend        启动本地 Go v7 后端' \
		'make frontend       启动前端开发服务器' \
		'make vet            运行 go vet' \
		'make test           运行 Go 竞态测试' \
		'make build          构建本地 automedia 与 automedia-migrate' \
		'make docker-build   本地构建 Dockerfile.v7 镜像' \
		'make clean          清理构建产物与前端缓存'

require-root:
	@test -f go.mod -a -f WebFrontend/package.json || { printf '%s\n' '请在项目根目录运行 make'; exit 1; }

require-node: require-root
	@node -e 'if (process.versions.node.split(".")[0] !== "22") throw new Error("请按 .nvmrc 使用 Node.js 22")'

setup-frontend: require-node
	npm --prefix WebFrontend ci --no-audit --no-fund

backend: require-root
	AUTOMEDIA_DATA_DIR="$(CURDIR)/data/dev" go run ./cmd/automedia

frontend: require-node
	npm --prefix WebFrontend run dev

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
