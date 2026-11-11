# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

MediaAuto：自托管媒体订阅与自动入库服务。FastAPI + SQLite(WAL) + React 19/Vite，Docker 单实例运行。管理端口 `1158`，STRM 重定向端口 `11580`。

## 常用命令

```bash
./tools/check.sh
```

这是唯一的完整质量门禁：Shell 语法 → Ruff → Mypy → Pytest(覆盖率 ≥80%) → Vitest → 前端生产构建 → Docker Compose 校验。**它要求 `.venv` 存在且必须是 Python 3.12**，否则直接退出。

它可以按段跑，CI 的四条并行线各跑一段（跑的是同一个脚本的同一段，不会和本地漂移）：

```bash
./tools/check.sh backend    # shell 语法 + ruff + mypy + pytest；frontend / compose 同理
```

Pytest 走 `-n auto --dist loadfile`（pytest-xdist）。按文件切分是必须的：`tests/conftest.py` 在**导入时**就给每个进程开了各自的临时数据目录。

单项命令：

```bash
.venv/bin/python -m pytest tests/test_pipeline.py::test_name -q
```

```bash
.venv/bin/python -m ruff check app tests && .venv/bin/python -m mypy app
```

```bash
npm --prefix WebFrontend run test -- src/test/resources-page.test.tsx
```

E2E（Playwright，CI 上是独立一条线，不在 check.sh 内）。它跑的是**构建产物**（`vite preview`），不是 dev server——dev server 每来一个请求现编一次，多 worker 时编译自己成了瓶颈：

```bash
npm --prefix WebFrontend run test:e2e
```

本地起后端（Vite 会把 `/api`、`/healthz`、`/readyz` 代理到 `127.0.0.1:1158`）：

```bash
MEDIAAUTO_DATA_DIR="$PWD/data" MEDIAAUTO_ADMIN_PASSWORD='local-development-password' .venv/bin/python -m app.main
```

`tests/conftest.py` 会在导入时就设好 `MEDIAAUTO_DATA_DIR`（临时目录）、管理员密码和 `MEDIAAUTO_DISABLE_WORKER=true`；测试里不要另外启动 worker。

## 架构要点

### 两套执行体系，不要混淆

- **`pipeline_task`**：单部电影或单集剧集的**业务状态机**。状态定义在 `app/domain.py` 的 `TaskState`，合法流转由同文件的 `TRANSITIONS` 白名单约束；`app/services/pipeline.py` 的 `PipelineEngine` 是唯一推进者（worker loop；调度由 RuntimeScheduler 独立管理）。
- **JobRun**（`app/job_center.py`）：检索、同步、索引、预热、系统作业的**顶层执行记录**。`JobStore` 管队列/租约/事件/重试，`JobCenter` 提供 `enqueue_*` 与各 handler，`JobReadModel` 是前端专用读模型。
- **RuntimeScheduler 是唯一调度器，每 30 秒只创建到期作业，绝不直接调用外部服务或扫描目录**。健康检查、通知和清理进入维护作业。

新增作业类型需要同时改三处：`_execute` 的 handler 映射、`LANE_KINDS`（决定跑在哪条 lane）、以及对应的 `enqueue_*`。

### 并发隔离

`app/runtime.py` 的 `AppServices` 给每个执行主体分配**独立 SQLite 连接**：`db_conn`(API) / `pipeline_conn` / `telegram_conn` / `job_conn`。HTTP 请求再通过 `RequestConnection`（ContextVar）绑定自己的请求级连接，中间件负责建立与关闭。路由入队和人工导入只走 `api_jobs`，Pipeline 入队走 `pipeline_enqueue`；这些门面不启动 worker。`JobStore.enqueue` 在已有事务内使用保存点，不提交调用方事务。**worker 绝不能借用 API 连接**——`tests/test_architecture_refactor.py::test_runtime_owners_use_distinct_sqlite_connections` 守着这条约束。

JobCenter 分 3 条 lane（`system` / `resources` / `sync`）。跨 lane 的外部依赖另有进程级锁：所有 PanSou 调用走 `_pansou_lock`，所有 Telegram 调用走 `_telegram_lock`。

### 115 风控是一等公民

所有 115 请求必须经过 `app/services/pan115_guard.py` 的 `Pan115RequestCoordinator`（按 drive_id 单例，`Pan115GuardRegistry` 管理）：账号级串行队列，后台读最小间隔 1s、写 3s；429/405/`Retry-After`/风控响应触发熔断抛 `Pan115CircuitOpenError`。**不要绕过 coordinator 直接发请求**。模糊错误不得直接判定分享永久失效。

115 登录只走扫码；Cookie 存在 `secrets.json`，接口与日志都不返回。

### 数据迁移

`app/migrations/` 下每个 `vNN_*.py` 导出 `VERSION`（必须与模块名一致）和 `apply(conn)`，由 `app/migrations/__init__.py` 的 `discover()` 按数字前缀自动发现，`run_post_v15_migrations` 再按 `schema_migration` 表逐个判断是否已应用。v15 及之前的建表在 `app/db.py`。**清理退役表须有停机备份、精确迁移核对和兼容恢复镜像；业务历史不可改写。新增迁移只需加文件**，不用改 `__init__.py`；事务由 `Database.run_migrations` 持有，`apply` 里不要再写 `with conn`，也不要用 `executescript`（执行前会隐式 COMMIT）；v39 及之前有迁移两样都犯过，属于已上线的历史遗留，`tests/test_migration_guard.py` 从 v40 起把关。已应用的迁移不可修改。

### 本地维护与响应契约

影响库存的 STRM/NFO 写删必须通过 `LocalMediaWrites` / `LocalMutationCoordinator`。冻结 root 和 bindingVersion，准备事务保存意图并失效库存，文件 I/O 在事务外，收尾同时结算事实。恢复只核对，不重放覆盖或删除。扫描发布须检查准备中维护/交付意图；补扫独立于周期扫描、大小与识别计划。新增修改入口要测试崩溃、重绑定、文件替换和取消。

任务、作业、订阅、库存响应使用 `app/contracts/api_responses.py`；路由加 `response_model_exclude_unset=True`，保持缺省与 null 的区别。变更后运行：

```sh
.venv/bin/python tools/export_api_contracts.py
npm --prefix WebFrontend run contracts:generate
```

schema 导出不得导入 `app.main`、初始化数据库或读取凭据。`check.sh backend` 校验 schema；`check.sh frontend` 校验生成客户端。资产来源只投影实际凭据、导入结果和扫描证据，不补造任务历史。跨 Store 的原子事实继续共用连接和调用方事务。

### 配置与设置

`app/config.py` 定义 `AppPaths`（`/data` 下的 `config.json`、`secrets.json`、`session.key`、`telegram-session.enc`、SQLite）与 `CredentialStore`。模块导入时即 `os.umask(0o077)`。

设置更新走 `app/services/settings.py` 的 `SettingsApplicationService`：**全量校验、全或无**，两份文档（config + secrets）预校验后 `fsync` + 原子替换，任一失败要能同时回滚。

### 安全约束

- 中间件（`app/main.py`）对 `/api/v1/*` 统一鉴权 + 非安全方法 CSRF 校验，公开路径只有 `/healthz`、`/redirect`、`/api/v1/auth/login`、`/api/v1/auth/session`。
- 日志全局挂 `SensitiveDataFilter` / `redact_sensitive`；`httpx`/`httpcore` 被压到 WARNING，因为它们会打完整 query string。任何新的错误回传路径都要过 `redact_sensitive`。
- 图片 URL 必须经 `app/api_utils.py::public_poster_url` 白名单（只放行 `image.tmdb.org` 与本地资产 artwork 接口）。
- API 响应统一 `to_camel` 转驼峰（`posterUrl` 特例为 `posterURL`）。

## 前端约定

页面文案遵循 `WebFrontend/AGENTS.md`。

React Router + TanStack Query。`src/api.ts` 集中处理 CSRF header、401 回调和异步作业回调，**所有请求走这个 `api()` 包装**，不要裸用 `fetch`。

有两组测试会对源码做静态断言，改 UI 时容易踩：

- `src/test/copy-guidelines.test.ts`：页头只允许标题 + 操作（禁止 `eyebrow=` / `description=` 属性、禁止装饰性英文大写标题、禁止已被任务浮窗承接的长提示）；导航与状态名必须用统一中文（"资源检索"/"配置中心"/"运行日志"）。
- `tests/test_frontend_security.py`：禁止 `dangerouslySetInnerHTML` 与内联事件处理器，外链协议白名单，访问码不得落本地存储。

状态与阶段的中文显示名集中在 `src/uiLabels.ts`，不要在页面里现写。

配置中心是 `/config?tab=<页签>`（`115`/`player`/`pansou`/`telegram`/`channels`/`bot`/`paths`/`network`/`resources`/`retention`）；旧的 `?section=` 与 `/integrations`、`/settings` 只保留重定向。

数据路由在 `main.tsx` 装配；`NavigationProvider` 负责未保存离开提醒与返回滚动恢复。真实保存使用 `useActionFeedback().run(operation, message, { commitDraft: true })`，测试连接与预览不清除草稿。无原生 form 的编辑器使用 `useUnsavedChanges`。手机五入口为首页、订阅、媒体库、任务、管理；`/manage`、`/subscriptions/add` 是独立页面，`/config` 根路径显示目录。样式分层从 `src/styles.css` 统一导入。实现与验收说明见 `docs/frontend-mobile.md`。

## 上线原则

上线前备份 `/data`、配置、密钥、Telegram Session 和当前镜像，并在数据库副本上执行迁移与 `PRAGMA integrity_check`。新容器只做登录、媒体库、资源库、任务摘要、健康状态和单个测试作业的即时验收；**不批量检测资源、不唤醒历史失败任务、不自动重新提交 115 转存**。

一键部署脚本 `./tools/deploy-nas.sh`（支持 `--dry-run` / `--skip-checks`），不会覆盖 NAS 上的 `/data`、`.env`、密钥、Telegram Session 和 `/media`。


用户已取消额外稳定性观察，以及等待自然新增样本或额外实机证据作为清理前提。自动化和当前可执行回归通过后可归档清理；保留兼容恢复镜像、数据与已停用原生 Emby 安装包。

## 当前架构

仅使用本地文件库存和资产交付。详见 docs/architecture.md。版本化迁移不可改写，新增迁移负责移除退役表；历史业务事实保留。
