# MediaAuto

MediaAuto 是一个自托管的媒体订阅与自动入库服务，使用 FastAPI、SQLite、React 和 Docker 运行。它将媒体发现、资源索引、115 转存、文件整理、STRM 生成和 Emby 入库确认串成一条可恢复的流水线。

## 架构

- FastAPI 提供管理 API、认证、任务接口和公开 STRM 重定向
- SQLite WAL 保存订阅、媒体快照、资源、任务、转存记录和事件
- Pipeline Worker 处理电影及分集入库状态机
- JobCenter Worker 处理同步、检索、索引、预热和系统作业
- Scheduler 负责到期作业创建，不直接调用外部服务
- React + TypeScript + Vite 提供管理控制台
- Docker Compose 运行单实例服务，并映射管理端 `1158` 与重定向端 `11580`

## 核心流程

```text
TMDB 发现与订阅
  → Emby 本地快照与缺集计算
  → 统一资源库（PanSou / Telegram）
  → 候选匹配与人工选源
  → 115 串行转存及结果确认
  → 文件稳定检查与分类整理
  → 原子生成 STRM
  → Emby 刷新与入库确认
  → Telegram Bot 通知
```

`pipeline_task` 是电影或单集的业务状态机；`job_run` 是检索、同步、索引、预热和系统作业的顶层执行记录。任务、事件和转存历史均保留在 SQLite 中，可在服务重启后继续处理。

## 页面结构

管理端按以下信息架构组织：

- 首页：连接状态、订阅、入库和任务概览
- 媒体发现：TMDB 搜索、详情和订阅
- 我的订阅：电影、剧集和分集进度
- 媒体库：Emby 快照、媒体详情和追更入口
- 网络资源库：结构化 115 资源、来源和链接检测
- 任务中心：检索、转存、整理、STRM、Emby 入库、同步与索引、系统作业
- 集成管理：115、Emby、PanSou、Telegram 和 Telegram Bot
- 自动化：订阅核对、资源刷新和其他计划
- 运行日志：受限的结构化运行日志
- 系统设置：路径、网络、策略和安全配置

## 运行要求

- Docker 24+ 与 Docker Compose v2
- 本地开发需要 Python 3.12、Node.js 22
- `MEDIAAUTO_ADMIN_PASSWORD` 至少 12 位，不提供默认密码
- 容器用户为 `1000:1001`，挂载的媒体目录必须可写

## Docker 部署

```bash
export MEDIAAUTO_ADMIN_PASSWORD='请替换为至少12位的强密码'
docker compose up -d --build
```

默认挂载：

```text
./data                 → /data
/vol1/1000/Media       → /media
```

访问地址：

- 管理端：`http://主机地址:1158`
- STRM 重定向：`http://主机地址:11580/redirect`
- 存活检查：`GET /healthz`
- 内部就绪检查：`GET /readyz`

HTTPS 反向代理部署时设置：

```bash
export MEDIAAUTO_COOKIE_SECURE=true
```

## 一键部署到 NAS

在项目根目录执行：

```bash
./tools/deploy-nas.sh
```

脚本会依次执行本地检查、NAS 备份、临时容器验证、正式切换和即时验收。默认目标为：

```text
地址：100.80.0.4（Tailscale；在家可用 NAS_HOST=192.168.0.4 走局域网）
用户：luochen
项目目录：/vol1/1000/Docker/mediaauto
媒体目录：/vol1/1000/Media
```

NAS 密码不会写入脚本，可在运行时隐藏输入，或临时设置 `MEDIAAUTO_NAS_PASSWORD`。NAS 的 `/data`、`.env`、密钥、Telegram Session 和 `/media` 不会被本机源码覆盖。备份统一保存在：

```text
/vol1/1000/Docker/backups/latest
```

可选参数：

```bash
./tools/deploy-nas.sh --skip-checks
./tools/deploy-nas.sh --dry-run
```

## 本地开发

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

cd WebFrontend
npm ci
npm run dev
```

启动后端：

```bash
export MEDIAAUTO_DATA_DIR="$PWD/data"
export MEDIAAUTO_ADMIN_PASSWORD='local-development-password'
.venv/bin/python -m app.main
```

Vite 会将 `/api`、`/healthz` 和 `/readyz` 代理到 `127.0.0.1:1158`。

## 115 登录与风控

115 账号新增和更新均通过二维码完成。支持选择登录端，Cookie 由服务端换取并保存在受保护的 `secrets.json` 中，管理接口和日志不会返回 Cookie。

设置页提供：

- 二维码登录和重新扫码
- 账号、文件、目录和接收记录能力检查
- 115 风控状态和凭证状态
- 真实转存测试（必须用户明确确认）
- 115 临时目录和媒体目录点选

所有 115 调用经过账号级串行调度器：后台读请求最小间隔 1 秒，写请求最小间隔 3 秒；播放直链优先；429、405、`Retry-After` 和风控响应会触发熔断。模糊错误不会直接判定分享永久失效。

## 数据与安全

主要数据文件：

- `config.json`：非敏感运行配置
- `secrets.json`：TMDB、PanSou、Telegram 和 115 凭证
- `telegram-session.enc`：加密的 Telegram Session
- `session.key`：管理员会话签名密钥
- `mediaauto.sqlite`：业务数据、任务和历史事件

服务使用 `HttpOnly`、`SameSite=Strict` 会话 Cookie 和 CSRF Header。除登录、健康检查和公开重定向外，管理接口均要求管理员会话。密钥、配置和 SQLite 文件使用受限权限；设置保存采用预校验、`fsync` 和原子替换。

## 数据迁移

数据库迁移只增不删，服务启动时自动执行。当前迁移覆盖：订阅归档、任务中心、结构化资源库、Telegram 频道与近 30 天索引、115 转存确认、115 能力检查、分享链接别名和来源去重等。

升级前请备份数据库、配置、密钥和 Telegram Session，并在副本执行：

```bash
sqlite3 backup.sqlite 'PRAGMA integrity_check;'
```

归档订阅不会删除媒体任务、候选、转存或事件历史；恢复订阅会复用原记录。

## 检查与构建

```bash
./tools/check.sh
```

检查包含：

- Shell 语法
- Ruff
- Mypy
- Pytest 与覆盖率
- React 单元测试
- 前端生产构建
- Docker Compose 配置

## 上线原则

上线前先备份 `/data`、配置、密钥、Telegram Session 和当前镜像，并在数据库副本执行迁移与完整性检查。新容器只做登录、媒体库、资源库、任务摘要、健康状态和单个测试作业的即时验收；不批量检测资源、不唤醒历史失败任务、不自动重新提交 115 转存，也不进行持续健康观察。
