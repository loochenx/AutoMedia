# 系统更新

四容器版由飞牛管理 Docker 镜像。已有生产安装使用 v4.0.43 或更新版本，兼容保留早期 Telegram 迁移记录的数据库。AutoMedia 管理页只更新与当前镜像兼容的应用代码。常驻服务为 AutoMedia、Drivemby Agent、大小中继和 PanSou。更新目录由主容器中的固定启动程序独占，四个服务均无需 Docker socket。

| 改动 | 执行方式 | 业务影响 |
| --- | --- | --- |
| 网页资源 | 管理 → 系统更新 → 一键更新 | 原子切换页面；已打开的页面可加载上一版本资源 |
| 兼容的 Python 业务代码 | 同一入口 | 暂缓新请求与定时入队，等在途作业完成，重启一个业务进程 |
| 数据库迁移、依赖、启动程序、契约、中继 | 飞牛项目更新镜像 | 重建涉及的容器；首次启动检查当前数据库 |
| Agent 或 PanSou 镜像 | 飞牛项目更新相应服务 | 保留原有网络和数据卷 |

## 从五容器切换

1. 先使用 v4.0.41 过渡版和旧五服务模板。将主服务、中继和控制器指向该次发布的不可变镜像，在控制器设置 `AUTOMEDIA_IMAGE_OWNER=nas`。在管理页执行版本检查，确认仅显示 AutoMedia，检查试运行及更新历史。五容器版本的配置和恢复程序保存在[过渡版](https://github.com/loochenx/AutoMedia/tree/111a27df625f93cebb099b180ff524e62ab97f8d)。
2. 在同一飞牛项目中预拉目标版本的正常、中继和兼容暂停镜像，分别为 `sha-<完整提交>`、`relay-<完整提交>`、`hold-<完整提交>`。Beta 在这些标签前加 `beta-`。私有包路径为 `ghcr.io/loochenx/automedia`。保留原 Compose、私有环境文件和更新状态，备份本次切换时的配置及数据。更新前等待业务空闲、当前更新完成并关闭自动更新。
3. 使用旧 Compose 停止项目自己的 `update-controller`，检查更新目录 `private/state.json` 的 `transaction` 为 null，当前批次已结束。尚有事务时用原控制器及其原镜像完成恢复。保留 `private`、`channel/status`、`channel/requests` 和 `registry` 的原路径及内容。停止老主服务后再次核对数据库中的在途作业，忙时恢复原项目并稍后重试。
4. 在原飞牛项目保存本版唯一的 [Compose 模板](../compose.yaml)，保留原项目名、宿主 IP、端口、库目录、卷名、签名密钥、私有环境和既有挂载。按 [环境示例](../deploy/runtime.env.example) 设置唯一的发布提交 `AUTOMEDIA_NAS_REVISION`，主服务和中继由此固定到同一版。主服务必须采用模板中的启动命令、只读根文件系统、私有存储及只读状态挂载。先启动主服务和中继；Agent 和 PanSou 使用原实例。核对 `/readyz`、库绑定、播放器入口、请求历史以及飞牛服务状态，然后删除已经停止的旧控制器容器。四服务切换完成后可按原偏好重新开启应用自动更新。

旧容器停止后可在旧控制器镜像中离线核查空闲状态。命令在原项目目录执行，沿用部署的 Compose 文件和环境：

```sh
docker compose run --rm -T --no-deps --entrypoint python update-controller -c \
  'import os; from pathlib import Path; from nas_release import Release; r=object.__new__(Release); r.root=Path(os.environ["AUTOMEDIA_INSTALL_ROOT"]); r.require_idle()'
```

首次安装时创建原部署约定的业务目录、外部卷及更新目录下的 `private`、`registry`、`channel/status`、`channel/requests`。业务进程以 UID 1000、GID 1001 读写数据、媒体与请求目录，并读取状态目录。私有目录限制为 0700，仓库读取配置保存为 `registry/config.json`，权限 0600。飞牛拉取私有镜像需要在飞牛中另外配置镜像仓库登录。需要代理访问 GHCR 时，可在该私有 JSON 的 `proxies.default.httpsProxy` 中设置 NAS 已验证的代理地址，只有发布目录与代码包下载使用它。

## 更新与恢复

更新器沿用原来的请求 ID、回执、去重记录、历史和独占锁。网页和业务进程只访问只读状态及可写请求通道。私有目录的父目录仅允许启动程序进入，仓库凭据通过只读挂载提供。更新器从 GHCR 核对发布记录、运行环境指纹及压缩包摘要，再切换发布指针。

后端更新会先阻止新增业务写入和定时入队，等待并复核数据库空闲。等待阶段显示占用切换的任务和作业数量，可在管理页取消本次更新。候选进程须通过就绪探针，且实际进程版本、后端指纹和首页摘要均匹配。失败会恢复先前的指针、网页资源与业务进程。断电后先读取持久化事务，再启动业务。已验证事务只在目标指针仍然匹配时收尾。飞牛换镜像时，在独占锁内收尾旧提交的事务，并使用新镜像自带的代码。冷启动和回滚验证本地能力，播放上游异常由完整就绪状态单独报告。更新状态离线时可按原请求 ID 查询回执。

新镜像第一次打开已有数据库时检查迁移版本。需要迁移时，先在 SQLite 一致性副本上执行目标迁移，核对完整性、外键和已有业务事实，再迁移当前数据库。切换或验收中断时，保留 `/data/.automedia-migration`，下次启动使用同一份原始事实继续核对。失败现场使用同提交的兼容暂停镜像处理，见[恢复说明](nas-release-recovery.md)。

## 正式版与 Beta

正式版通过 main CI、镜像校验、数据库迁移、浏览器旧资源加载、故障回滚、Docker 重启和暂停镜像验收后，才推进正式发布指针。每次 NAS 升级从已通过验收的发布目录或 GitHub Actions 的 `nas-release-set` 获取发布提交及对应镜像摘要。仓库模板通过一个提交固定两个镜像。仍使用滚动镜像标签的四容器项目应一次替换为同版固定引用。已展平的生产项目使用同一份发布目录里的 `normal` 和 `relay` 摘要，再一次应用 Compose 更改。Beta 由专用发布机运行 `tools/publish_beta.sh`，使用独立的 `release-beta` 目录，页面仅允许手动安装。正式版自动应用更新默认关闭。
