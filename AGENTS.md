# AutoMedia v7 协作指南

使用简体中文交接。先读任务所涉目录的说明。页面和后端提示还要遵循 [WebFrontend/AGENTS.md](WebFrontend/AGENTS.md)，统一使用 `WebFrontend/src/uiLabels.ts` 的状态名称。

## 接手与分支

1. 先运行 `git status -sb`、`git diff` 和 `git diff --cached`。已有修改先分清归属，排除密钥和运行数据，独立提交并推送到原工作分支保全。不能覆盖、重置或混进新任务。
2. `git fetch origin` 后核对 `origin/main` 和待接手的 PR。新任务从最新主线建 `codex/<设备>-<任务>` 分支。继续已有 PR 时核对远端提交和本机差异，只做快进同步。出现分叉先保留两边提交。
3. 两台设备各自 clone，使用独立工作分支。额外工作区放 `.worktrees/`，临时材料放 `.tmp/`，结束时仅清理本次创建的材料。禁止强推共享分支。
4. 复现问题，沿实际调用链找根因，先确定验收条件和影响范围。修复缺陷时补回归用例。对外部读写使用隔离数据与模拟响应，测试不得触发真实转存、删除或通知。

## 开发和验证

在仓库根目录执行 `make help`。Go 版本见 `go.mod`，Node 版本见 `.nvmrc`。首次运行 `make setup`，单端可用 `make setup-backend` 或 `make setup-frontend`。按 `go.sum` 和 `WebFrontend/package-lock.json` 重建依赖。v6 的 Python 检查和部署脚本不适用于 v7 日常开发。

| 改动范围 | 验证方式 |
| --- | --- |
| Go 服务、迁移、后台任务 | 先运行相关包的 `go test`，再运行 `make check-backend`，包含 vet 和竞态测试 |
| 页面、交互、提示 | `make check-frontend` 检查契约、ESLint、Vitest 和生产构建。交互变化再跑相关 Playwright 用例 |
| 接口、跨端或检查流程 | `make check`。修改 Makefile 时另核对受影响的命令和 CI 调用 |
| 镜像、挂载、Compose | `make check-compose` 和 `make docker-build`。核对端口、目录、网络、数据卷及恢复路径 |
| 仅文档 | 核实路径、命令、链接和版本，运行 `git diff --check` |

- `make backend` 使用 `data/dev`，默认仅监听 `127.0.0.1:1158` 并开启影子模式。`make frontend` 在另一终端运行。不要载入生产环境文件或复用生产目录。
- API 变更先核对 `internal/api` 的实际响应并增加测试，保持缺省、null、空值的区别。同步 `contracts/api.openapi.json` 后运行 `make contracts`，一起提交快照和生成类型。此命令只从快照生成类型，不能证明 Go 实现与快照一致。导出契约不得启动服务或读取生产凭据。
- 浏览器测试先确认运行环境。首次用 `make browsers` 安装 Chromium 和 WebKit。`make e2e` 使用项目配置，可用 `E2E_ARGS='--project=mobile 文件名.spec.ts'` 缩小范围。移动端优先，再核对桌面布局、返回路径、筛选状态和失败恢复。
- macOS 沙盒中无法确认 WindowServer、LaunchServices 权限时，不在其中直接启动本机浏览器，包括无头模式。用已授权的独立环境或申请该命令在沙盒外运行。遇到服务拒绝或 `_RegisterApplication` 崩溃即停止在原环境重试。不得降低全局安全设置。无可用环境时记录阻塞及未跑用例。

## 业务边界

- 入口见 `cmd/automedia`。保持单 Pipeline worker 和唯一调度入口。`internal/runtime/orchestrator` 的调度只判断到期并入队，执行交给 `internal/runtime/jobcenter`，保持 Express 2、Unattended 2 的并发限制。
- 所有 115 请求经 `internal/adapter/pan115.Coordinator`。超时、响应不明或 `unknown_remote` 先核对原请求、回执和远端证据，不重复提交未确认的写操作。检查重试、重启恢复和并发下的幂等性。
- `internal/storage/db` 管理 core 和 runtime 两个 SQLite 库，每库单写。请求、作业和文件操作各自管理连接及事务生命周期。同库跨仓储的原子写共用同一连接和事务。事务内不等网络或文件操作，不修改已应用迁移。
- STRM/NFO 写删经本地媒体写入协调层。路径解析见 `internal/storage/pathmap`，STRM 原子写见 `internal/adapter/strm.WriteAtomic`。保留目录绑定、冻结上下文、签名、播放器 ID、交付凭据和历史。迁移先只读核验，禁止猜测或批量重命名已有目录。
- 人工处理从订阅详情、缺集、任务中心和顶部计数逐一核对。共用可操作条件，按钮写清动作和后果。测试直达、提交、重复点击、任务已结束、返回及刷新，已结束项不再提示处理。

## 交接、审查和合并

1. 提交前再拉取远端引用，核对基线变化。如有新提交，整合到工作分支并重跑受影响的检查。检查 `git diff --check` 和暂存差异，按路径提交并推送工作分支。源码、模板和锁文件入库，凭据、会话、数据库、依赖和缓存不入库。
2. 通过草稿 PR 交接，写清范围、验收证据、未跑项目、风险及待查项。审查优先看数据丢失、重复副作用、权限、恢复及用户操作。问题附位置、触发条件和影响。
3. 获得合并授权后，按依赖顺序逐项确认目标为 `main`、最新提交、评审、冲突及必需检查。通过后转正式 PR，按已验证的提交合并。每合一项重新核对余下 PR，不绕过失败检查。
4. 合并后在干净工作区执行 `git fetch origin`、`git switch main`、`git merge --ff-only origin/main`。核对本地与远端 SHA、主线 CI 和剩余 PR。汇报变更、测试、未完成事项及实际部署状态。

## 发布与 NAS

- 日常合并只运行 CI。正式发布须有本次授权，递增版本，提交或 PR 标题含 `[release]`，兼容 `Release v...`。实际触发方式见 [v7 Release](.github/workflows/v7-release.yml)，使用已验证提交上的 `v7.*` 标签或明确指定版本与对应引用的手动运行。
- 发布前检查 CI、镜像和恢复门禁，核对版本、提交、两种架构、摘要及公开镜像 `docker.io/loochenx/automedia`。两个仓库都要验证通过。缺少 Docker Hub 凭据时停止发布。详见 [v7 发布与恢复](docs/v7-release.md)。
- 生产操作需本次明确授权。兼容更新通过 AutoMedia 网页「检查更新」手动确认，网页热切换，Go 代码等待任务结束再切换进程。首次启用或运行环境不兼容时用飞牛 Web「检查更新」升级基础镜像。保留 AutoMedia、Drivemby Agent、PanSou 三个常驻服务，沿用现有 bridge、端口、挂载和卷。禁止全局 prune、卷清理、`down -v` 及旧数据库回灌。
- 已运行 v7 的 NAS 先看[现有安装说明](docs/v7-cutover-runbook.md#已切换到-v7-的-nas)。不要重复首次切流。升级后运行 `make verify-nas EXPECTED_VERSION=v7.x.y` 核对版本和两个端口，另核对原目录。异常时停止后续写入并保留恢复证据。

参考 [v7 架构](docs/v7-go-architecture.md) · [Telegram 同步](docs/telegram-sync-v7.md) · [CI](.github/workflows/v7-go-ci.yml) · [恢复说明](docs/nas-release-recovery.md)。
