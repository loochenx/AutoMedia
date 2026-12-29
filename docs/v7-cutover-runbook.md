# AutoMedia v7.0 Go 正式切流与回滚操作手册

本手册用于将 fnOS NAS 上的生产实例从 `v6.8.0`（Python，端口 `1158`）平滑切换至 `v7.0`（Go 单二进制 + 双 SQLite WAL，原影子验证端口 `1159`），并确保随时可在 30 秒内无损回滚至 `v6.8.0`。

## 1. 切流前核对清单（Pre-Flight）

1. **分支与构建确认**
   - `codex/v7-go` CI（`v7 Go CI`）全绿，`go test -race ./...` 全部通过。
   - 影子实例（NAS `1159` 端口）已完成前端全站无报错验证（`0` console/page/5xx 错误）。
2. **双库备份（不可跳过）**
   在 NAS 上备份现有 `v6.8.0` 数据库与配置目录：
   ```bash
   TS=$(date +%Y%m%d_%H%M%S)
   cp -a /vol1/1000/docker/automedia/data /vol1/1000/docker/automedia/data.bak_${TS}
   ```
3. **STRM 302 播放代理与签名密钥核对（关键）**
   - v7.0 `internal/proxy/playback.go` 已原生兼容 v6.8 的 `GET/HEAD /redirect?path=...&pickcode=...&driveId=...&sig=...`（HMAC-SHA256 签名算法与 `app/contracts/strm.py` 逐字节一致），并保留 `/proxy/play/{fileID}`。
   - **必须原样复制 v6.8 的 `strm-sign.key`** 到 v7.0 数据目录（或通过 `AUTOMEDIA_STRM_KEY_PATH` 指定），否则存量 `.strm` 的签名校验会返回 `503`/`403`：
     ```bash
     cp -p /vol1/1000/docker/automedia/data/strm-sign.key /vol1/1000/docker/automedia-v7/data/strm-sign.key
     chmod 600 /vol1/1000/docker/automedia-v7/data/strm-sign.key
     ```
   - 若存量 `.strm` 指向独立重定向端口 `11580`，在 v7.0 生产容器设置 `AUTOMEDIA_REDIRECT_ADDR=:11580` 并映射 `11580:11580`，即可无需重写任何 `.strm` 文件实现零感切换。
4. **115 Cookie 与影子开关确认**
   - 影子实例（`1159`）固定 `AUTOMEDIA_SHADOW_MODE=true` 且不挂载 115 Cookie。
   - 正式切流实例（`1158`）需显式设置 `AUTOMEDIA_SHADOW_MODE=false`，并注入生产 `.env` 中的 115 凭证、TMDB Key、PanSou 地址及管理员账号密码。

## 2. 停机切流步骤（预计 1–2 分钟）

1. **停止 v6.8.0 生产容器**（停止写入旧 SQLite）：
   ```bash
   docker stop automedia
   ```
2. **执行最新一次 v6 -> v7 数据迁移**（以停止后的只读旧库为唯一数据源）：
   ```bash
   docker run --rm \
     -v /vol1/1000/docker/automedia/data:/v6data:ro \
     -v /vol1/1000/docker/automedia-v7/data:/v7data \
     automedia-v7:latest \
     /app/automedia-migrate --v6-db /v6data/automedia.db --v7-dir /v7data
   ```
3. **启动 v7.0 生产容器（占用 `1158` 端口，`AUTOMEDIA_SHADOW_MODE=false`）**：
   - 使用与 `v6.8.0` 相同的媒体/STRM 卷挂载，独立挂载 `/v7data` 目录，避免覆写 `v6.8.0` 的 `automedia.db`。
4. **切流后 5 项冒烟验收**：
   - `curl -fsS localhost:1158/healthz` 返回 `200 ok`，`GET /readyz` 返回 `ready: true`。
   - 登录 Web UI，确认仪表盘作品数、订阅数、活跃资产数与迁移前一致。
   - 在 Emby / 播放器中实测播放一条 `.strm` 视频，确认 `302` 直链跳转正常。
   - 触发一次单剧 `POST /api/v1/subscriptions/{id}/prewarm`，确认盘搜命中与日志 SSE 实时推送正常。
   - 检查 `GET /api/v1/logs?level=problems` 无异常报错。

## 3. 30 秒即时回滚方案（Instant Rollback）

因切流全程保留 `v6.8.0` 原数据卷与镜像不被覆写，任何异常均可一键回滚：

```bash
docker stop automedia-v7-prod
docker start automedia
curl -fsS localhost:1158/healthz
```

回滚完成后，所有 Emby 播放、既有订阅与 115 凭证立即恢复至切流前状态；`automedia-v7-shadow`（`1159`）仍可继续用于只读排障与回归验证。
