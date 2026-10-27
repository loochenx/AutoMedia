# 系统更新

运行项目由原来的四个业务容器和一个专用 `update-controller` 组成。继续使用 Docker 现有 bridge，不修改飞牛宿主网络配置。业务数据卷、Agent 身份、签名密钥和播放器 ID 不变。

## 镜像及更新范围

| 组件 | 镜像来源 | 更新方式 |
| --- | --- | --- |
| MediaAuto | 私有 `ghcr.io/loochenx/mediaauto` | 管理 → 系统更新 → 一键更新 |
| PanSou | 官方 `ghcr.io/fish2018/pansou-web:latest` | 默认每天检查并自动更新，也可一键更新 |
| Agent | 官方 `registry.cn-hangzhou.aliyuncs.com/inch-studio/drivemby-agent:latest` | 默认每天检查并自动更新，也可一键更新；与中继成对重建 |
| 大小中继 | 本项目构建镜像 | 专项验证后发布 |
| 更新控制器 | 本项目构建镜像 | 通过 Compose 发布控制器本身 |

Agent 直接使用官方入口及原始镜像；自定义网络初始化位于大小中继内。中继在共享的 Agent 网络命名空间安装精确回连规则，再撤销 `NET_ADMIN`、`SETPCAP`，服务进程只保留 `DAC_OVERRIDE`。Agent 从启动起就没有网络管理能力。Agent 内置二进制更新保持关闭，更新统一使用官方 Docker 镜像。

`pull_policy: always` 在调用 Compose 时检查镜像；定时检查及运行容器的更新由控制器负责。没有引入 Watchtower 或 Autoheal。

## 权限及通信

只有控制器挂载 Docker socket。控制器沿用 NAS 发布用户 UID 1000、GID 1001，通过附加 Docker 组 GID 994 访问 socket，不授予 Linux capabilities；副本文件因而保留与正式服务相同的可读身份。主服务继续以 UID 1000 运行，只能读取 `channel/status` 和写入 `channel/requests`，通过固定 JSON 协议提交检查、更新及自动更新设置。协议不接受镜像名称、URL、路径、命令或任意容器名。所有 API 均经过现有管理员会话及 CSRF 校验。

控制器不提供 HTTP 端口。它有修改本项目源码、数据备份和 Docker 资源的权限，Docker socket 具有管理宿主机容器的能力。控制器和发布工具共用根目录 `.release.lock`，同时只允许一个更新流程。私有日志、恢复状态和临时副本存放在主服务不可见的目录。

固定部署路径：

- 正式项目：`/vol1/1000/Docker/mediaauto`
- 更新目录：`/vol1/1000/Docker/mediaauto-updates`
- 公开进度：`channel/status/current.json`
- 单个待消费请求：`channel/requests/request.json`
- 控制器私有状态及日志：`private/`
- 只读镜像凭据挂载：`registry/` → `/registry`

安装时必须事先创建上述目录。`channel/status` 需允许主服务只读，`channel/requests` 属于 UID 1000；私有目录权限为 0700。保留原有 `.release.lock` 所有权，不能由控制器创建一个使 NAS 发布用户无权访问的新锁。

## 发布源

`Publish runtime` 只接收同仓库 main 分支推送所触发、成功通过完整 CI 的结果。它先发布同一个提交的 `sha-<40位提交ID>` 正常镜像及 `hold-<提交ID>` 兼容暂停镜像，最后移动 `latest`。较早 CI 延迟完成时不能将 `latest` 移回旧提交。镜像携带提交标识及包含源码、前端产物和发布工具的校验归档；归档排除私有环境文件、数据库及依赖缓存。

保持仓库和镜像的原有私有可见性。GitHub Actions 使用其 `GITHUB_TOKEN` 发布；NAS 使用单独的 classic PAT，仅授予 `read:packages`。凭据通过终端 `docker login --password-stdin` 或交互密码提示写入专用 registry 目录，不能发送到聊天或写入 Compose。首次发布前，页面会明确显示发布源尚不可用，不会将本地重启报告成升级成功。

```bash
# 在 NAS 登录，不将令牌写入命令参数或 shell 历史。
docker --config /vol1/1000/Docker/mediaauto-updates/registry login ghcr.io -u loochenx
```

## 升级过程

MediaAuto 一键更新先拉取和冻结正式、兼容暂停镜像，核对提交标识及暂停标志，再从镜像内提取并校验发布包。保留正式 Compose 和 `.env` 的原字节，等待在途任务结束，复用 `nas_release.py` 的冷备、数据库事实检查、隔离迁移、正常及暂停启动探针，然后切换正式数据并验证就绪。更新过程中不重新入队历史交付，不批量修改 STRM。

PanSou 更新会冻结所拉取的镜像 ID，等待业务空闲，停服复制原数据到本次私有目录，保留原外部卷、私有环境及端口，再重建并等待官方健康检查通过。候选失败时恢复原镜像，保留当前卷和故障副本，不覆盖卷中的新数据。

Agent 更新先检查官方镜像的入口、数据卷与平台契约，用身份副本和 `network: none` 启动隔离探针，确保原身份可读取且没有被重置。冻结镜像 ID 后等待业务空闲，先停止中继与 Agent，再按 Agent、中继顺序成对重建，核对身份、运行权限和大小证据健康状态。共享网络命名空间必须随 Agent 重建。失败恢复原镜像组合，继续使用当前卷，不覆盖新的 Agent 数据；恢复失败则保留现场并拒绝后续更新。

控制器以独立线程每 10 秒发布一次心跳，主服务重启不影响执行。状态超过 60 秒没有心跳时，页面保留最后进度并拒绝新请求。完成的请求 ID 持久化去重，进程中断后不重新执行同一请求。恢复会先核对上次事务；已验收、仅清理未完成的操作继续清理，未完成切换的操作恢复服务。恢复失败时拒绝后续更新并保留日志，重启控制器可再次尝试恢复。

验收成功后按当前用户要求删除本次临时备份和不再使用的已记录镜像；被其他标签或容器引用的镜像受到保护。失败时保留本次故障现场。不进行全局镜像清理、卷清理或 `down -v`，不卸载已停用的原生 Emby 安装包。

## 状态说明

代码和发布配置具备不代表发布源已经在线。部署记录应分别注明：本地门禁、控制器隔离测试、GitHub 发布、NAS 私有拉取、实际一键升级与失败恢复测试；没有完成的项不能标为通过。首次部署需要独立审核 Compose 的新增控制器和通信挂载，不能绕过代码发布工具的拓扑语义保护。
