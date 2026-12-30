# AutoMedia v7.0 Go 正式切流与回滚操作手册

> 已安装 v7 的日常升级和回退请按 [v7 发布与恢复](v7-release.md) 操作。不要套用旧版更新控制器或首次切流步骤。

## 已切换到 v7 的 NAS

正式项目和主容器使用 `automedia`，项目目录为 `/vol1/1000/Docker/automedia`。升级时沿用飞牛现有三服务 Compose、网络和卷，仅更新主服务。下文的 `automedia-v7-prod` 是从 v6 首次切换时的隔离目录。已使用 v7 双库的实例禁止重跑首次迁移或启动旧版回滚脚本。

- 主目录下的 `data` 对应容器 `/data`。保留原签名密钥、core.db 和 runtime.db。
- NAS 的 `/vol1/1000/Media` 对应容器 `/media`，115 正式目录默认 `/Media`。三者的大小写和用途不同。
- 新作品目录沿用 `分类/片名 (年份) {tmdb-编号}`，剧集增加 `Season 季号`。补集先校验既有目录和资产归属。若 115 仍有早期 v7 的 `[tmdbid=编号]`，且已核实的 NAS 路径使用 `{tmdb-编号}`，只沿用这一对目录，不改写签名中的云端路径。
- 从 v6 导入时，用 `--media-root` 指定实际挂载目录，`--signing-key` 指定原密钥，`--local-root` 和 `--cloud-root` 指定容器及云端路径。签名或路径不一致时先核对原记录。未提供媒体目录的影子导入不会把本地文件名当成 115 路径。

## 首次从 v6 切换


本手册用于将 fnOS NAS（`192.168.0.4`）上的生产实例从 `v6.8.0`（Python，端口 `1158` / `11580`）平滑切换至 `v7.0`（Go 单二进制 + 双 SQLite WAL），并确保随时可在 30 秒内无损回滚至 `v6.8.0`。

## 1. 一键自动化切流与回滚脚本（推荐）

仓库已提供配套脚本，均保持 `v6.8.0` 原目录 `/vol1/1000/Docker/automedia` 与原镜像不被覆写：

- **切流前只读预检（默认安全模式，不触碰线上容器）**：
  ```bash
  bash ./tools/cutover-v7-prod.sh --dry-run
  ```
  自动校验本地 Go 工具链与 `WebFrontend/dist`、NAS 架构（`x86_64` -> `linux/amd64`）、`/vol1/1000/Docker/automedia/data/automedia.sqlite`、`strm-sign.key`（32 字节）、115 Cookie 是否就绪（不回显密文）及容器状态。
- **执行正式切流（停机窗口约 10–15 秒）**：
  ```bash
  bash ./tools/cutover-v7-prod.sh --apply
  ```
  脚本会在**停机前**先完成零 CGO 交叉编译、产物上传和离线 `FROM scratch` 镜像构建，然后依次停机 `automedia` -> 备份 `data.bak_<TS>` -> 运行 `automedia-migrate` -> 原样复制 `strm-sign.key`（`0600`）-> 静默生成生产 `.env`（`AUTOMEDIA_SHADOW_MODE=false`）-> 启动 `automedia-v7-prod`（映射 `1158:1158`、`11580:11580` 及 `/vol1/1000/Media:/media`）-> 校验 `/healthz` 与 `/readyz`。
- **30 秒即时回滚**：
  ```bash
  bash ./tools/rollback-v6-prod.sh
  ```
  立即停止 `automedia-v7-prod`、重新拉起保留的 `automedia`（`v6.8.0`）并校验 `1158` 与 `11580` 健康检查。支持 `--dry-run` 预览当前容器状态。

## 2. 切流前核对清单（Pre-Flight）

1. **分支与构建确认**
   - `codex/v7-go` CI（`v7 Go CI`）全绿，`go test -race ./...` 全部通过。
   - 影子实例（NAS `1159` 端口）已完成前端全站无报错验证（`0` console/page/5xx 错误）。
2. **双库备份（不可跳过）**
   `cutover-v7-prod.sh --apply` 会自动在停机后执行：
   ```bash
   TS=$(date +%Y%m%d_%H%M%S)
   cp -a /vol1/1000/Docker/automedia/data /vol1/1000/Docker/automedia/data.bak_${TS}
   ```
3. **STRM 302 播放代理与签名密钥核对（关键）**
   - v7.0 `internal/proxy/playback.go` 已原生兼容 v6.8 的 `GET/HEAD /redirect?path=...&pickcode=...&driveId=...&sig=...`（HMAC-SHA256 签名算法与 `app/contracts/strm.py` 逐字节一致），并保留 `/proxy/play/{fileID}`。
   - **必须原样复制 v6.8 的 `strm-sign.key`** 到 `/vol1/1000/Docker/automedia-v7-prod/data/strm-sign.key`（权限 `600`），否则存量 `.strm` 的签名校验会返回 `503`/`403`。
   - 生产容器配置 `AUTOMEDIA_REDIRECT_ADDR=:11580` 并映射 `11580:11580`，存量 `.strm` 无需任何重写即可零感切换。
4. **115 Cookie 与影子开关确认**
   - 影子实例（`1159`）固定 `AUTOMEDIA_SHADOW_MODE=true` 且不挂载 115 Cookie。
   - 正式切流实例（`1158`）设置 `AUTOMEDIA_SHADOW_MODE=false`，由脚本在 NAS 本机从停止后的 v6.8 `cloud_drive_config` / `secrets.json` / `.env` 静默同步 `AUTOMEDIA_PAN115_COOKIE`、`AUTOMEDIA_TMDB_API_KEY`、`AUTOMEDIA_PANSOU_URL` 及管理员凭据。

## 3. 切流后 5 项冒烟验收

1. 脚本自动验证 `127.0.0.1:1158/healthz`、`127.0.0.1:1158/readyz`、`127.0.0.1:11580/healthz` 均返回 `200`。
2. 登录 Web UI（`192.168.0.4:1158`），确认仪表盘作品数、订阅数、活跃资产数与迁移前一致。
3. 在 Emby / 播放器中实测播放一条存量 `.strm` 视频，确认 `11580/redirect` 返回 `302` 直链跳转正常。
4. 触发一次单剧 `POST /api/v1/subscriptions/{id}/prewarm`，确认盘搜命中与日志 SSE 实时推送正常。
5. 检查 `GET /api/v1/logs?level=problems` 无异常报错。

## 4. 30 秒手工回滚命令（备用）

若不通过脚本，可直接在 NAS 上执行：

```bash
docker stop automedia-v7-prod
docker start automedia
curl -fsS 127.0.0.1:1158/healthz && curl -fsS 127.0.0.1:11580/healthz
```

回滚完成后，所有 Emby 播放、既有订阅与 115 凭证立即恢复至切流前状态；`automedia-v7-shadow`（`1159`）仍可继续用于只读排障与回归验证。

### 已迁移实例：缺集数显示为零，但订阅有可验证的历史缺集

早期迁移仅从已匹配媒体资产创建分集。不能用最大集号、目录空位或旧任务推定缺集，也不要重跑整库切流。此修复只投影有原生作品编号、适用订阅范围和有效已播日期的旧日程记录，既不认领云文件，也不补搜、下单或重提已有转存。

1. 使用 SQLite Backup 得到一致的离线 v6 快照、v7 核验副本；现有库只准使用 `--catalog-only --missing-only`。为已审核的 **N 个实际缺集**恢复历史目录，不向有活跃资产的集写任何目录数据。核验前后均不调用 115/TG/TMDB，不读写媒体文件。若存在未合并 WAL/事务日志，立即停下，不手动删除 sidecar。
2. 在隔离副本预览，例：`automedia-migrate --catalog-only --missing-only --expected-count 32 --v6-db /offline/v6.db --v7-dir /offline/v7 --catalog-as-of <备份的RFC3339时间> --write-manifest /offline/review.json --dry-run=true`。新文件不覆盖。人工逐项对照**此前核准的对象**（不是见到 32 就接受）：订阅 ID/创建时间、作品、季集、当前分集 ID（如有）、订阅季/起点、播出日；核实源快照与截止时刻。独立记录核准的 `manifest_sha256`，**应用时不能从一份重新生成或修改的清单上取摘要来代替之前核准的值**。
3. 先在隔离副本演练：保持前述路径、截止时间、预期数量不变，去掉 `--write-manifest`，增加 `--manifest /offline/review.json --manifest-sha256 <此前核准的64位摘要>`，先 `--dry-run=true`，通过后再 `--dry-run=false`。应用只写 `migration_episode_evidence` 的 `hold=1`，不补建表或触碰 runtime.db。当前目标、源快照、证据或数量不符一律零写入；已有精确相同证据只计 `already_restored`，不再插入。复跑应为 `inserted=0` 且所有核准记录均已存在；核对两库完整性、外键、资产及任务/转存计数、浏览器订阅详情和缺集筛选。历史缺集应可见但没有补搜操作；后续获取新 TMDB 元数据也不得使其自动重提。涉及历史 hold 的作品，候选分享复用原有一次根目录快照，只允许提交以明确单季单集文件名和原生坐标匹配的文件 ID；不猜测目录内容，不递归扫描、不扩大提交范围，无法覆盖本次冻结的完整目标集合则不发受理请求。此保护不适用于无历史 hold 的普通作品。原始 hold 不因 TMDB 主/别名号调整、分集 ID 重建而清除；已验证且唯一的逐集关联会沿相关坐标传递，缺少逐集映射、映射冲突/撤销或已修改的关联（可能丢失旧映射）时，相关作品范围保守暂停而非猜测新集号或释放旧保护。关联或逐集改写前，同一 core.db 事务存下已经生效的旧保护坐标（来源和时间可查），即使旧主作品或旧集号映射从当前关联图消失也继续生效；不修改原始历史证据。所选分享的显式 share_code 必须一致，根文件必须有 cid=0 证明；无此证明或快照字段冲突，不发起转存也不额外扫描。
4. 线上操作另行授权，停写所有进程，备份并验证恢复；用原先核准的同一份清单和同一摘要重新预览后才可应用，不重新生成清单。恢复时必须同时恢复审核过的软件与相应一致快照，不可仅运行旧版进程忽略新防重。禁止替换线上数据文件为练习副本、读取 115 核对、批量补搜或重放旧转存。无法证明身份、存在别名冲突或需还原未决远端回执的记录，保持原状另行核验。
