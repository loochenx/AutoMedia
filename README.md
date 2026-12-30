# AutoMedia

自托管媒体订阅与资产交付服务：Go、SQLite WAL、React、Docker。

TMDB 订阅 → 库存核对 → 资源匹配 → 115 转存 → 整理与 STRM 交付 → 播放器识别。

## 缺集管理

打开「订阅 → 缺集管理」查看已播且未入库的剧集。库存未核实的订阅单独计数，先恢复目录挂载并重新核对库存。展开「检索记录」可以查看最近 24 条检索的来源、范围、关键词和结果。结果条数仅表示收到的资源线索，能否用于当前集还要核对编号、画质和链接。

- **待补搜** 包括初次等待、来源未配置和查询未完成。使用「补搜」检查单集或「全部补搜」分批处理。深度补搜扩展到剧名、原名和别名，最多 8 个关键词，并扩大 Telegram 历史范围。有效缓存与限流仍生效。
- **暂无资源** 表示本轮已查渠道没有可用匹配。默认在 2 小时、6 小时后再查，此后每天查，等待满 30 天后每周查。只有完整检索才计入轮次。扫描媒体目录或回填剧集编号时，补搜作业会等待 30 秒再核对库存。新来源到达时会重新匹配原任务。可在自动化中停用「订阅资源刷新」以停止定时补搜。
- **待核对** 可通过「查看任务」检查回执、文件和编号。先核对原转存，完整清单能证明缺集后再确认换源。补搜不会替代换源确认，也不会重发可能已提交的 115 请求。 原清单存在跨季编号冲突时，只有当前集有经核验的连续编号合集，才会显示「用所选合集补本集」。逐集选择并确认；有唯一证据时可选「复用已有转存」，结果变化即停，不会自动新建 115 转存。新转存使用独立按钮。原下载核查结果单独记录，不改变按 NAS 库存判断的缺集。 即使核查返回未确认，页面也会读取最新结果；读取失败时可刷新清单，不会重跑核查。

「配置 → 外部来源」可直接添加已有的 Torznab 搜索端点及 RSS / Atom 订阅地址，无需额外容器。请仅配置受信任且有权使用的来源。Torznab 按关键词搜索，订阅源默认每 30 分钟检查一次，可逐个停用。支持 115 分享、磁力和电驴链接，普通网页和单独的种子附件不是下载入口。对受信任的来源，可按来源开启[附件清单核对](docs/operations.md)，用同一条目的附件确认磁力中的文件；默认关闭。修改地址时需重新填写密钥。Telegram 历史查询仅使用已启用频道，按等待时间从近 90 天、近一年扩大到全部历史，与增量同步共用访问限制。

多个渠道提供同一磁力或电驴下载时，按内容哈希复用资源，各渠道的来源记录单独保留。已有的重复资源和转存历史保持原样。

## 开发

安装 Git、Make、Go（见 [go.mod](go.mod)）、Node.js 22（见 [.nvmrc](.nvmrc)）和支持 Go 竞态检测的 C 编译器。Windows 建议使用 WSL。

```sh
git clone https://github.com/loochenx/AutoMedia.git
cd AutoMedia
make setup
make help
```

`make setup` 下载 Go 模块并执行 `npm ci`。单端开发可选 `make setup-backend` 或 `make setup-frontend`。在两个终端分别运行 `make backend` 和 `make frontend`。仅在本机设置开发账号 `AUTOMEDIA_ADMIN_USERNAME` 和 `AUTOMEDIA_ADMIN_PASSWORD`，不要使用生产凭据。

本地后端默认使用 `data/dev` 和 `127.0.0.1:1158`。`make backend` 默认开启影子模式，后台调度仍会启动。前端开发服务器代理本机 API，访问地址以 Vite 的终端输出为准。

| 命令 | 用途 |
| --- | --- |
| `make check` | 一次运行下面两组检查 |
| `make check-backend` | Go vet 和竞态测试 |
| `make check-frontend` | OpenAPI 类型一致性、ESLint、Vitest、生产构建 |
| `make contracts` | 按更新后的 `contracts/api.openapi.json` 重新生成并校验前端类型。另需测试 Go 实际响应 |
| `make browsers` | 首次安装 Playwright 的 Chromium 和 WebKit |
| `make e2e` | 全量浏览器测试。单项示例为 `make e2e E2E_ARGS='--project=mobile file-review-receipt.spec.ts'` |
| `make check-compose` / `make docker-build` | 分别检查 v7 Compose 模板和本地镜像构建，需 Docker 环境 |

## 协作和合并

按 [AGENTS.md](AGENTS.md) 检查并保全已有改动。工作区干净时从共享基线新建分支。

```sh
git fetch origin
git switch main
git merge --ff-only origin/main
git switch -c codex/设备名-任务名
```

验证并同步最新基线后，按文件提交，`git push -u origin HEAD`。用草稿 PR 交接改动范围、验证结果和未完成事项。另一台设备独立 clone 后接手。不要强推共享分支，也不要同步密钥、会话、数据库、依赖目录或缓存。

[主线 CI](.github/workflows/v7-go-ci.yml) 在面向 `main` 的 PR 和 `main` 推送上运行，复用本地前后端检查，并验证 Linux amd64/arm64 交叉编译、Compose 和 Docker 构建。涉及前端时，可按需用 `ux-acceptance` 和 `ux-performance` 标签启动额外验收。合并后将本地 `main` 快进到远端提交。

## 发布与部署

合并到 `main` 不会自动发版。正式发布递增版本并保留 `[release]` 标记。通过 CI 和恢复验收后，推送对应提交的 `v7.*` 标签，或在 [v7 Release](.github/workflows/v7-release.yml) 选择对应引用并指定版本。核对镜像冒烟测试、双架构摘要、GitHub Release 附件与校验和。发布到 Docker Hub 需要配置 `DOCKERHUB_TOKEN`，需单独确认 `docker.io/loochenx/automedia` 对应版本可用。

已有 v7 NAS 由飞牛在原项目内升级，保留 AutoMedia、Drivemby Agent 和 PanSou 的原网络、端口和数据卷。更新前阅读 [v7 现有安装与首次切流说明](docs/v7-cutover-runbook.md)。单服务模板 `docker-compose.v7.yml` 不能直接覆盖现有三服务配置。

[v7 架构](docs/v7-go-architecture.md) · [Telegram 同步](docs/telegram-sync-v7.md) · [历史运维说明](docs/operations.md) · [恢复](docs/nas-release-recovery.md) · [剧集身份与只读核对](docs/episode-identity-implementation.md)

### FFmpeg 许可与对应源码

官方镜像包含 [FFmpeg](https://ffmpeg.org/) 的精简版 ffprobe，按 [LGPL 2.1 或更新版本](https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html) 分发。每个已发布镜像摘要内都含该构建的对应源码与许可证，无需登录即可获取。见[如何从镜像取出源码、校验并重建](deploy/ffprobe/RELEASE.md#get-source-by-exact-image-digest)。
