# MediaVault

MediaVault 是以“媒体订阅与自动入库”为核心的自托管媒体自动化服务。当前仓库只有一套运行架构：

- FastAPI 管理 API 与公开 STRM 重定向
- SQLite WAL 持久化任务、资源、媒体快照与配置
- 单进程 Pipeline Worker、JobCenter Worker 和保守调度器
- React + TypeScript + Vite 管理控制台
- Docker Compose 单实例部署

不包含 Swift、SwiftUI、macOS App、Tuist 或 Xcode 工程。

## 核心链路

```text
TMDB 订阅
  → Emby 快照与缺集计算
  → 本地统一资源库
  → PanSou / Telegram 资源索引
  → 115 串行转存与稳定性确认
  → 分类整理
  → 原子生成 STRM
  → 刷新 Emby 并确认入库
  → Telegram Bot 入库通知
```

`pipeline_task` 是电影/单集入库状态机；`job_run` 是 Emby 同步、订阅核对、资源预热、Telegram 同步和链接检测等非媒体异步作业的唯一顶层记录。两者不会复制同一业务状态。

## 运行要求

- Docker 24+ 与 Docker Compose v2
- 或 Python 3.12、Node.js 22
- 管理员密码至少 12 位，不提供默认密码
- NAS 媒体目录需允许容器用户 `1000:1001` 写入

## Docker 部署

```bash
export MEDIAVAULT_ADMIN_PASSWORD='请替换为至少12位的强密码'
docker compose up -d --build
```

访问：

- 管理端：`http://NAS_IP:1158`
- STRM 重定向：`http://NAS_IP:11580/redirect`
- 存活检查：`GET /healthz`
- 内部就绪检查：`GET /readyz`

Compose 默认挂载：

```text
./data                 → /data
/vol1/1000/Media       → /media
```

公网或 HTTPS 反向代理环境应额外设置：

```bash
export MEDIAVAULT_COOKIE_SECURE=true
```

## 本地开发

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

cd WebFrontend
npm ci
npm run dev
```

后端：

```bash
export MEDIAVAULT_DATA_DIR="$PWD/data"
export MEDIAVAULT_ADMIN_PASSWORD='local-development-password'
.venv/bin/python -m app.main
```

Vite 会将 `/api`、`/healthz` 和 `/readyz` 代理到 `127.0.0.1:1158`。

## 配置与数据安全

- `config.json`：非敏感运行配置
- `secrets.json`：TMDB、PanSou、Telegram Bot 与 Telegram 用户 API 凭证
- `telegram-session.enc`：加密的 Telegram MTProto Session
- `session.key`：管理员会话签名密钥
- `mediavault.sqlite`：业务数据

文件权限统一为 `0600`，数据目录为 `0700`。设置使用完整预校验、临时文件 `fsync` 和原子替换；密钥输入留空表示保留，只有显式 `clear...` 字段会删除。

管理 API 使用 24 小时 `HttpOnly`、`SameSite=Strict` Cookie 和 CSRF Header。除登录、`/healthz`、`/readyz` 与公开 `/redirect` 外，所有管理接口均要求登录。

## 115 风控边界

- 后台读请求单并发，最小间隔 1 秒
- 写请求严格串行，最小间隔 3 秒
- 播放直链优先级最高，并使用短时缓存
- 405、429、`Retry-After` 或明确风控响应触发账号熔断
- 首次熔断 30 分钟，24 小时内再次触发为 2 小时
- 网络错误、凭证失效和模糊错误不会被误判为永久分享失效
- 永久失效复核必须由用户主动发起，且 115 仅执行一次只读验证

不要通过提高并发、代理轮换或批量扫描规避 115 风控。

## 数据迁移

数据库迁移只增不删。服务启动时使用独立连接完成迁移并关闭，随后 API、Pipeline、JobCenter、Telegram 与只读模型使用各自连接。当前新增：

- v16：订阅软归档与活跃订阅索引
- v17：任务、资源与媒体快照查询索引

升级前应备份数据库、配置、密钥与 Telegram Session，并在副本执行：

```bash
sqlite3 backup.sqlite 'PRAGMA integrity_check;'
```

归档订阅不会删除媒体任务、事件、候选或转存历史；恢复相同 TMDB/季度订阅会复用原记录。

## 工程检查

```bash
./tools/check.sh
```

门禁包含 Ruff、Mypy、Pytest/覆盖率、React 单元测试、前端生产构建与 Compose 校验。CI 额外执行 Playwright 三种视口和 Docker 镜像构建。

## NAS 上线原则

上线前备份 `/data` 与当前镜像，在数据库副本完成迁移和完整性检查。新容器启动后只做登录、媒体库分页、资源库查询、单个测试作业和公开重定向即时验收；不批量检测资源、不唤醒历史失败任务，也不进行持续健康观察。
