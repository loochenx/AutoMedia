# AutoMedia

自托管媒体订阅与资产交付服务：FastAPI、SQLite WAL、React、Docker。

TMDB 订阅 → 库存核对 → 资源匹配 → 115 转存 → 整理与 STRM 交付 → 播放器识别。

## 缺集管理

打开「订阅 → 缺集管理」查看已播且未入库的剧集。库存未核实的订阅单独计数，先恢复目录挂载并重新核对库存。展开「检索记录」可以查看最近 24 条检索的来源、范围、关键词和结果。结果条数仅表示收到的资源线索，能否用于当前集还要核对编号、画质和链接。

- **待补搜** 包括初次等待、来源未配置和查询未完成。使用「补搜」检查单集或「全部补搜」分批处理。深度补搜扩展到剧名、原名和别名，最多 8 个关键词，并扩大 Telegram 历史范围。有效缓存与限流仍生效。
- **暂无资源** 表示本轮已查渠道没有可用匹配。默认在 2 小时、6 小时后再查，此后每天查，等待满 30 天后每周查。只有完整检索才计入轮次。扫描媒体目录或回填剧集编号时，补搜作业会等待 30 秒再核对库存。新来源到达时会重新匹配原任务。可在自动化中停用「订阅资源刷新」以停止定时补搜。
- **待核对** 可通过「查看任务」检查回执、文件和编号。先核对原转存，完整清单能证明缺集后再确认换源。补搜不会替代换源确认，也不会重发可能已提交的 115 请求。 原清单存在跨季编号冲突时，只有当前集有经核验的连续编号合集，才会显示「用所选合集补本集」。逐集选择并确认；有唯一证据时可选「复用已有转存」，结果变化即停，不会自动新建 115 转存。新转存使用独立按钮。原下载核查结果单独记录，不改变按 NAS 库存判断的缺集。 即使核查返回未确认，页面也会读取最新结果；读取失败时可刷新清单，不会重跑核查。

「配置 → 外部来源」可直接添加已有的 Torznab 搜索端点及 RSS / Atom 订阅地址，无需额外容器。请仅配置受信任且有权使用的来源。Torznab 按关键词搜索，订阅源默认每 30 分钟检查一次，可逐个停用。支持 115 分享、磁力和电驴链接，普通网页和单独的种子附件不是下载入口。对受信任的来源，可按来源开启[附件清单核对](docs/operations.md)，用同一条目的附件确认磁力中的文件；默认关闭。修改地址时需重新填写密钥。Telegram 历史查询仅使用已启用频道，按等待时间从近 90 天、近一年扩大到全部历史，与增量同步共用访问限制。

多个渠道提供同一磁力或电驴下载时，按内容哈希复用资源，各渠道的来源记录单独保留。已有的重复资源和转存历史保持原样。

## 开发

安装 Python 3.12、Node.js 22、Git 和 Make；Windows 使用 WSL。版本分别记录在 `.python-version`、`.nvmrc`。

```sh
git clone https://github.com/loochenx/AutoMedia.git
cd AutoMedia
make setup
```

私有仓库需先配置 GitHub 登录。`make setup` 按锁文件重建本机依赖，并为当前仓库设置快进拉取。请勿复制其他设备的 `.venv` 或 `node_modules`。

分别在两个终端启动：

```sh
export AUTOMEDIA_ADMIN_USERNAME='automedia'
export AUTOMEDIA_ADMIN_PASSWORD='替换为至少十二个字符的本机开发密码'
make backend
```

```sh
make frontend
```

本地后端使用 `data/dev`，默认关闭后台 worker；需要执行本机作业时显式设置 `AUTOMEDIA_DISABLE_WORKER=false`。

```sh
make check       # 后端、前端、契约和 Compose
make browsers    # 首次运行浏览器测试时安装
make e2e         # 浏览器回归
make contracts   # 修改响应模型后更新类型
make clean       # 清理缓存与构建产物，保留依赖和数据
```

## 多设备协作

每台设备独立 clone，同一时间使用不同功能分支。开始工作先同步：

```sh
git switch main
git pull --ff-only
git switch -c codex/设备名-任务名
```

完成修改并验证后：

```sh
git add <本次修改的文件>
git commit -m '描述变更'
git push -u origin HEAD
```

通过 PR 合入 `main`。切换设备前先提交并推送，另一台设备 `git fetch` 后检出对应分支；不要通过网盘同步整个工作目录，也不要强推共享分支。

GitHub 同步源码、文档、配置模板、依赖锁文件和开发规范。数据库、密钥、账号会话、依赖目录和缓存由各设备独立维护。

## 发布与部署

PR 和 main 推送按改动选择检查。后端改动检查 Python 与镜像，前端源码改动保留跨端契约检查。只修改浏览器用例时按文件运行所有适用浏览器，修改共享夹具时运行整套浏览器测试。 CI 使用本次构建的主镜像验证进程恢复和兼容暂停镜像。

同仓库 PR 合入 main 后，CI 核对成功运行的测试合并提交。基线、PR 提交和文件树均一致时复用通过记录，可在运行摘要查看原始结果。工作流变更和正式发布会重新验证。可在 Actions 的 CI 页面手动运行完整检查。

正式发版先统一递增 `app/version.py`、`pyproject.toml`、前端包及锁文件中的版本，再更新契约；提交或 PR 标题包含 `[release]`，也兼容 `Release v...` 提交。完整 CI 与镜像恢复验收通过后才更新发布指针。

正式镜像由 GitHub Actions 发布到 `docker.io/loochenx/automedia`。发布与切换步骤见[系统更新](docs/system-updates.md#正式版发布)。

NAS 常驻 AutoMedia、Drivemby Agent 和 PanSou。沿用原 bridge、端口和数据卷。飞牛负责镜像更新；管理页可热更新网页，或等待作业完成后重启单个业务进程。旧安装按[三容器切换步骤](docs/system-updates.md#首次切换到三容器)迁移。

[架构](docs/architecture.md) · [运维](docs/operations.md) · [更新](docs/system-updates.md) · [恢复](docs/nas-release-recovery.md) · [剧集身份与只读核对](docs/episode-identity-implementation.md)

### FFmpeg 许可与对应源码

官方镜像包含 [FFmpeg](https://ffmpeg.org/) 的精简版 ffprobe，按 [LGPL 2.1 或更新版本](https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html) 分发。每个已发布镜像摘要内都含该构建的对应源码与许可证，无需登录即可获取。见[如何从镜像取出源码、校验并重建](deploy/ffprobe/RELEASE.md#get-source-by-exact-image-digest)。
