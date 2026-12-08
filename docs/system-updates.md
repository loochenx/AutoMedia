# 系统更新

飞牛管理 AutoMedia、Drivemby Agent 和 PanSou 三个容器。AutoMedia 管理页只安装与当前镜像兼容的应用代码；更新目录由主容器中的固定启动程序独占，三个服务均无需 Docker socket。v4.0.49 起不再部署大小中继，不再覆写原视频大小，也不修改已保存的历史证据或交付凭据。

| 改动 | 执行方式 | 业务影响 |
| --- | --- | --- |
| 网页资源 | 系统更新 → 检查并更新或安装应用更新 | 原子切换页面，保留已打开页面所用的资源 |
| 兼容的业务代码和 HTTP 响应模型 | 同一入口 | 等在途作业完成后重启业务进程 |
| 数据库迁移、依赖、启动程序和更新通道契约 | 飞牛项目更新镜像 | 首次启动自动检查数据库并运行所需迁移 |
| Agent 或 PanSou 镜像 | 飞牛项目更新相应服务 | 保留原有网络和数据卷 |

## 首次切换到三容器

1. 已经没有中继、Agent 已直连官方上游的部署只需更新 AutoMedia，保留其他容器、端口和数据卷。先完成在途作业，核对更新状态无未完成事务，备份 Compose、私有环境和数据。预拉同一正式发布的正常与兼容暂停镜像。仍在运行独立更新控制器的五容器旧部署先按[旧版迁移说明](https://github.com/loochenx/AutoMedia/blob/f4c0f7b83c3844da80fd91fb20cc6621095dcf1f/docs/system-updates.md)完成现有事务，不使用旧控制器安装新版。
2. 对仍有中继的部署，保留 Agent 身份和外部数据卷，将 Agent 的 `DRIVEMBY_URL` 和现有数据卷 `config.json` 中的 `drivembyUrl` 一同改为 `https://drivemby.com`。只改 Compose 环境变量不会覆盖已初始化的配置。验证 Agent 能直连官方上游，并能访问现有 STRM 使用的局域网或网桥回调地址。保留主服务、PanSou、媒体目录、签名密钥和原有端口。
3. 按[三容器 Compose 模板](../compose.yaml)应用项目更新。核对管理与播放 `/readyz`、内外网播放（包括 Range 请求）、库绑定、播放器 ID 和回执，再清除项目内已停止的旧大小中继容器。不要清理卷或在本阶段删除历史镜像。

可在切换前后运行只读预检。将 `--agent-config` 指向 Agent 实际数据卷中的 `config.json`，将签名播放链接放在仅本机可读的文件中。每个样本请求一字节，验收内外网时分别从对应网络运行。输出只包含检查结果。

```sh
python3 tools/nas_upgrade_preflight.py --agent-config /实际卷路径/config.json \
  --playback-url-file /私有目录/播放样本.txt
```

首次安装时创建业务目录、外部卷及更新目录下的 `private`、`registry`、`channel/status`、`channel/requests`。业务进程以 UID 1000、GID 1001 读写数据、媒体与请求目录，并读取状态目录。私有目录限制为 0700。公开 GHCR 包可匿名读取，私有包凭据依旧使用权限 0600 的 `registry/config.json`；飞牛 Docker 拉取私有镜像需另配镜像仓库登录。NAS 的可选 HTTPS 代理继续配置在 `proxies.default.httpsProxy`，用于更新目录和代码包读取。

公开镜像和模板只使用占位域名 `playback.example.invalid`。部署前请在本机填写自己的 `AUTOMEDIA_AGENT_PUBLIC_HOST`；升级现有项目时继续使用原来的播放域名，不要用示例配置覆盖现场。

## 更新与恢复

更新器沿用原来的请求 ID、回执、去重记录、历史和独占锁。网页和业务进程只访问只读状态及可写请求通道。私有目录的父目录仅允许启动程序进入，仓库凭据通过只读挂载提供。更新器从镜像指定的发布仓库核对发布记录、运行环境指纹及压缩包摘要，再切换发布指针。

「检查并更新」用同一个请求检查并安装最新兼容应用包。已有待更新版本时，「安装应用更新」按页面所示版本执行。候选内容或更新方式变化后，需要重新确认安装预览。

后端更新会先阻止新增业务写入和定时入队，等待并复核数据库空闲。等待阶段显示占用切换的任务和作业总数，并分别提供最多五个任务详情链接，可在管理页取消本次更新。候选进程须通过就绪探针，且实际进程版本、后端指纹和首页摘要均匹配。失败会恢复先前的指针、网页资源与业务进程。页面在通过就绪检查后显示已恢复的版本；恢复未完成时会保留事务并暂停更新。断电后先读取持久化事务，再启动业务。已验证事务只在目标指针仍然匹配时收尾。飞牛换镜像时，在独占锁内收尾旧提交的事务，并使用新镜像自带的代码。冷启动和回滚验证本地能力，播放上游异常由完整就绪状态单独报告。更新状态离线时可按原请求 ID 查询回执。执行器先持久化本次操作的最终结果，再公布历史回执。若两次写入之间断电，重启会重新公布已保存的历史；查询回执时，已持久化的终态优先于较早的进行中状态。

热更新时，转存结果已确认完成、交付已暂停且没有执行租约的任务会保留原状态和记录。

如果通道最新版需要换镜像，页面会优先提供当前镜像仍可安装的较新应用包。兼容更新用完后，页面会显示通道最新版本及飞牛更新提示。

新镜像第一次打开已有数据库时检查迁移版本。需要迁移时，先在 SQLite 一致性副本上执行目标迁移，核对完整性、外键和已有业务事实，再迁移当前数据库。切换或验收中断时，保留 `/data/.automedia-migration`，下次启动使用同一份原始事实继续核对。失败现场使用同提交的兼容暂停镜像处理，见[恢复说明](nas-release-recovery.md)。

## 飞牛镜像升级

在飞牛打开 Docker → Compose，进入原 `automedia` 项目。使用目标正式发布的正常镜像，保留现有配置、端口和数据挂载，通过飞牛构建或更新并启动。Beta 或需要固定版本时，使用同一发布目录的正常镜像摘要。遇到迁移失败时，查看回执或容器日志并按对应提示恢复。

## 镜像升级预检与回执

新镜像启动时会自动核对数据库。管理员需要提前排查时，可用即将安装的正常镜像进行只读预检。将 `NORMAL_IMAGE` 设为本次发布的正常镜像摘要，`DATA_DIR` 设为原项目的数据库挂载目录。为两份临时 SQLite 副本准备独立的 `SCRATCH_DIR`，确保 UID 1000 可写并有足够空间。

```sh
docker run --rm --network none --read-only --user 1000:1001 \
  --mount "type=bind,src=$DATA_DIR,dst=/data,readonly" \
  --mount "type=bind,src=$SCRATCH_DIR,dst=/tmp" \
  --entrypoint python "$NORMAL_IMAGE" -I /opt/automedia/supervisor.py --migration-preflight
```

JSON 输出包含目标版本、待应用迁移及阻塞的任务或作业。退出码 0 表示通过，75 表示受阻，1 表示检查失败。预检使用当时的数据库快照，镜像启动时会复核。只读挂载无法打开 SQLite 的 WAL 时，可用完整的一致性备份运行预检。

启动迁移会把阶段和结果保存到数据卷的 `.automedia-migration-receipt.json`。管理页的「系统更新 → 镜像迁移回执」可以查看结果并复制诊断。网页未启动时，读取原数据卷上的回执文件，或用同一目标镜像查看：

```sh
docker run --rm --network none --read-only --user 1000:1001 \
  --mount "type=bind,src=$DATA_DIR,dst=/data,readonly" \
  --entrypoint python "$NORMAL_IMAGE" -I /opt/automedia/supervisor.py --migration-receipt
```

`resume_target` 表示保留检查点，使用同一目标镜像继续。 `retry_target` 表示排除在途作业、空间或权限问题后重试。 `review_required` 表示需要先核对现场和回执。回执中的 `holdImage` 指向同一发布的暂停镜像。若数据卷暂时无法写入，迁移子进程仍会把回执输出到容器日志。

## 正式版与 Beta

正式版通过 main CI、镜像校验、数据库迁移、浏览器旧资源加载、故障回滚、Docker 重启和暂停镜像验收后，才推进正式发布指针。每次 NAS 升级从已通过验收的发布目录或 GitHub Actions 的 `nas-release-set` 获取发布提交及对应镜像摘要。新发布目录协议 4 只包含 `normal` 和 `hold` 两个不可变摘要，不再推送中继镜像。仓库模板默认使用 `ghcr.io/loochenx/automedia:latest` 供飞牛检查版本，Compose 不会每次启动都强制拉取；需要固定版本时设置 `AUTOMEDIA_RUNTIME_IMAGE` 为已验收的摘要。用 `latest` 安装前核对它仍指向本次待安装摘要，并保留同版暂停摘要。当前更新器只读取协议 4。需要核对协议 2/3 的历史目录时，可使用[对应发布版本的目录工具](https://github.com/loochenx/AutoMedia/blob/f4c0f7b83c3844da80fd91fb20cc6621095dcf1f/tools/release_catalog.py)。Beta 由专用发布机运行 `tools/publish_beta.sh`，使用独立的 `release-beta` 目录，页面仅允许手动安装。正式版自动应用更新默认关闭。

### Docker Hub 正式版

在 Docker Hub 创建仓库 `loochenx/automedia`。把有推送权限的令牌存为 GitHub Actions Secret `DOCKERHUB_TOKEN`，再设置仓库的 Actions Variable `AUTOMEDIA_PUBLISH_DOCKER_HUB=true`。下一次正式发布会单独验收 Docker Hub 的正常镜像、暂停镜像和热更新目录，再推进该仓库的正式标签。验收后的摘要保存在 `nas-release-set-dockerhub`。

在飞牛使用 `AUTOMEDIA_RUNTIME_IMAGE=docker.io/loochenx/automedia:latest` 或本次发布中对应的正常镜像摘要。公开仓库的镜像和正式热更新包可匿名读取。私有仓库需要在飞牛登录 Docker Hub，并在更新器的 `registry/config.json` 里配置独立的只读凭据，Docker Hub 登录项采用 `https://index.docker.io/v1/` 键。Docker Hub 镜像的正式应用更新从 Docker Hub 下载，Beta 继续从 GHCR 下载。
