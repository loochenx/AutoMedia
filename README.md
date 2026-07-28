# MediaVault

MediaVault 是以“媒体订阅与自动入库”为核心的自托管媒体自动化服务。当前仓库只有一套运行架构：**Python 3.12 + FastAPI + SQLite WAL + WebFrontend + Docker**。

核心闭环：

```text
TMDB 已播出内容 → Emby 缺集 → 本地统一资源库（PanSou + Telegram）
→ 候选融合与链接检测 → 115 转存确认
→ 定向整理 → NAS STRM → Emby 刷新与入库确认 → 通知
```

## P0 能力

- 持久化任务状态机、SQLite 租约和重启恢复，不使用进程内 `BackgroundTasks` 执行长任务。
- Emby 每 15 分钟写入本地快照；页面刷新不会直接扫描 Emby。
- 订阅每 30 分钟核对 TMDB 已播出内容与 Emby 已入库内容。
- 盘搜只在标题、季度、集数明确匹配且只有一个高置信候选时自动选源，其余进入人工选源。
- 115 转存提交后每 120 秒增量检查，文件大小连续两次稳定才进入整理，最长等待 90 分钟。
- 整理器只处理任务发现的文件；目标冲突不覆盖。
- STRM 使用临时文件、`fsync` 和 `os.replace` 原子发布，权限为 `0644`。
- Emby 刷新后每 60 秒确认一次，20 分钟内识别成功才标记已入库。

## P1 能力

- 订阅可设置 `4K / 1080p / 720p` 分辨率，以及 Dolby Vision、HDR、HEVC、AVC、SDR 组合偏好；候选资源会识别质量元数据并按偏好稳定排序。
- 订阅支持暂停和恢复追更。暂停只阻止待搜索任务，不会中断已经进入转存、整理、STRM 或 Emby 确认阶段的任务。
- 盘搜网络错误按 5、15、30、120 分钟退避；无结果按 30 分钟、2 小时、6 小时、24 小时退避，避免频繁搜索。
- 转存后的临时业务错误按 5、15、60 分钟自动重试，三次用尽后进入可人工重试的失败状态；失效分享会永久排除并在 30 分钟后重新盘搜，目标冲突、路径错误等确定性错误不会自动重试。
- 统一任务中心按媒体入库、资源检索、同步与索引、系统任务聚合关键异步作业，展示父子关系、阶段、数量/不确定进度和脱敏错误时间线。
- 本设备主动发起的异步作业会进入全局任务进度浮窗；页面切换或刷新后继续追踪，成功自动收起，失败和等待人工持续提醒。
- 支持失败阶段重试、排队作业立即取消和运行中作业安全检查点取消；手动作业优先于定时作业，同类同目标活动作业自动去重。
- PanSou 搜索结果先进入统一资源库；任务先查本地，无高置信候选时才进入低频抓取队列。
- 创建或恢复订阅时预热资源；Emby 同步只为已订阅媒体的新缺集创建低优先级预热任务。
- 同一 115 分享按不含访问码的 `shareHash` 合并，多个来源及访问码分别保存；访问码错误只禁用对应来源。

## Telegram 资源源

Telegram 使用专用 MTProto 用户账号读取手动白名单频道，不使用通知 Bot 获取历史：

- API ID 与 API Hash 仅保存在 `/data/secrets.json`；用户 Session 使用独立密钥加密后保存。
- 登录支持二维码、过期重试、两步验证、Session 恢复和注销。
- 支持 `@username`、频道名称、`t.me`/消息链接、`tg://resolve`、`-100` ID 与私有邀请链接。
- 私有邀请链接只检查访问状态，不会自动加入频道。
- 首次回溯最近 30 天、每频道最多 1,000 条；每批 100 条并严格串行，增量周期 10 分钟。
- 只保存含 115 链接的消息；访问码不会通过 API 或候选卡回显。
- Telegram 的 FloodWait、权限或登录故障只暂停该资源源，不影响 PanSou、115 或入库任务。

## 115 保守请求模式

所有 115 请求均经过每账号唯一的优先级队列：

- 读请求单并发，最小间隔 1 秒；写请求严格串行，最小间隔 3 秒。
- 同目录扫描至少间隔 120 秒；目录 ID 缓存 10 分钟；单轮最多展开 20 个目录。
- 播放直链优先级最高并缓存 60 秒；相同请求自动合并。
- 网络错误最多重试两次，采用 5 秒、15 秒加抖动退避。
- 405、429、`Retry-After` 或风控提示会立即熔断：首次 30 分钟，24 小时内再次触发为 2 小时。
- 401 会停止该账号自动任务，重新配置 Cookie 后才恢复。

本项目不会使用并发扫盘、代理轮换或任何规避 115 风控的方式。

## Docker 部署

管理员密码至少 12 位且无默认值：

```bash
export MEDIAVAULT_ADMIN_PASSWORD='replace-with-a-strong-password'
docker compose up -d --build
```

默认端口：

- 管理端与 API：`1158`
- 公开 STRM 重定向：`11580`
- 健康检查：`GET /healthz`

Compose 按 NAS 目录挂载：

```yaml
volumes:
  - ./data:/data
  - /vol1/1000/Media:/media:rw
```

容器以 `1000:1001` 非 root 用户运行。首次切换前需要安全备份，再将持久化目录迁移为该用户可读写：

```bash
sudo chown -R 1000:1001 ./data
sudo chmod 700 ./data
```

公网或 HTTPS 反向代理部署必须设置：

```bash
export MEDIAVAULT_COOKIE_SECURE=true
```

## 媒体目录

云端根目录默认为 `/Media`，本地根目录默认为 `/media`，两者使用相同相对结构：

```text
/Media/电影  ↔ /media/电影
/Media/剧集  ↔ /media/剧集
/Media/动漫  ↔ /media/动漫
/Media/综艺  ↔ /media/综艺
```

纪录片按电影或剧集形态进入对应分类。Emby 媒体库映射可在管理端配置。

## 安全

- 除静态登录页、`/healthz` 和 `/redirect` 外，管理 API 全部需要会话。
- 会话 Cookie 为 `HttpOnly`、`SameSite=Strict`；所有修改请求要求 CSRF Token。
- 115 Cookie、OpenList Token、Emby API Key、TMDB Key、Telegram API 凭证、Bot Token 和加密 Session 不通过查询 API 回显。
- 密钥输入留空表示保留，必须使用显式清除字段删除。
- `config.json`、`secrets.json`、`session.key` 和 SQLite 文件使用受限权限。
- 日志会脱敏授权头、Cookie、Token、API Key 和扫码签名。

## 数据迁移

数据库迁移只增不删：旧云盘、媒体服务器、订阅、凭证、STRM 记录和历史任务日志均保留。v14 增加 `job_run`、`job_relation`、`job_event`；v15 增加资源库查询索引、来源级检测哈希和追加式资源验证历史，并允许经 PanSou + 115 只读复核恢复误判的永久失效资源。媒体流水线仍以 `pipeline_task` 为业务状态源并通过适配器展示，不复制历史任务。旧 `task_log` 会复制为不可变 `pipeline_event`，旧 TMDB Key 会迁移到 `secrets.json`。

上线前应备份整个 `/data`、当前镜像和配置，并在副本执行：

```sql
PRAGMA integrity_check;
```

升级后只执行即时验收：检查数据库完整性、`/media` 可写、容器健康、重启次数、现有任务数量及 115 队列。按当前发布策略不进行持续健康观察；若即时检查失败，停止新容器并恢复备份与旧镜像。

## 本地开发与检查

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
export MEDIAVAULT_DATA_DIR="$PWD/data"
export MEDIAVAULT_ADMIN_PASSWORD='development-password-123'
bash tools/check.sh
```

目录：

```text
app/routes/           FastAPI 路由
app/services/         任务引擎与外部集成
app/domain.py         状态与缺集/匹配规则
app/pipeline_store.py 持久化任务和快照仓库
app/resource_catalog.py 统一资源库、查询缓存与预热任务
app/services/telegram_source.py Telegram 登录、频道解析与索引
WebFrontend/          深色媒体控制台
tests/                单元、API、安全和迁移测试
```
