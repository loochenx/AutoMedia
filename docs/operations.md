# 运行与配置

管理端和播放器登录使用同一组部署变量。用户名由 `AUTOMEDIA_ADMIN_USERNAME` 设置，默认 `automedia`，密码沿用 `AUTOMEDIA_ADMIN_PASSWORD`。升级后在两个客户端重新登录。需要沿用旧播放器用户名的部署，可在重新创建容器前将该用户名写入环境配置。

在其他 NAS 上部署时，在 `.env` 中设置 `AUTOMEDIA_INSTALL_ROOT`、`AUTOMEDIA_UPDATE_ROOT`、`AUTOMEDIA_MEDIA_ROOT`、`AUTOMEDIA_HOST_IP` 和 `AUTOMEDIA_BRIDGE_IP`，同时核对签名密钥、证据目录和外部数据卷的实际位置。局域网与 Docker 网桥使用两个不同的私有 IPv4 地址。


播放器使用原生媒体库接口时，参见 [单媒体版本与内外网线路](player-lines.md)。

## Rex 订阅连接诊断

Mac 上可运行只读诊断：

```sh
python3 tools/rex_subscription_diagnostic.py \
  --expected-url http://192.168.0.4:1158 --username automedia
```

工具比较 Rex 偏好设置与 `RexSettingsSync/versions.json` 内的地址、用户名、启用和鉴权状态，检查正式服务的健康响应与订阅鉴权入口。它不会修改偏好或同步记录、访问钥匙串、发送密码或输出访问令牌；`--offline` 仅检查本地文件。测试连接前先排除旧测试端口或账号仍留在同步记录中的情况，避免仅修正偏好设置后又被同步覆盖。

订阅接口匿名返回 401 表示需要登录，不代表已验证密码或订阅列表；`authenticatedListVerified` 明确保持 false。正式列表验收仍以 Rex 登录后的结果或已授权的受控接口验证为准。诊断通过后完成一次客户端重启和同步，再次核对配置，不能把临时捕获服务地址留作日常地址。

## 初始配置

1. 选择 115 账号、云端临时目录、云端媒体目录，配置局域网可达的 `redirectBaseURL`。
2. 确认媒体盘已挂载，在「本地资产」登记目录并完成扫描。
3. 使用带会话与 CSRF 的 `PATCH /api/v1/settings` 保存已登记目录和账号：

```json
{
  "inventory": {"source": "filesystem", "rootId": "已登记目录ID", "bindingVersion": 1},
  "assetDelivery": {"enabled": true, "scope": "all", "rootId": "已登记目录ID", "driveId": "115账号ID"}
}
```

新任务创建前校验上下文。未配置的库存返回 503；先完成配置再运行缺集核对。

## 扫描与大小维护

资产页可开启每 15 分钟扫描。视频大小维护通过已验证的 115 原文件元数据取证，保留完整范围和未变化条目的证据时间；指定交付条目可单独续期。大小发布完成需中继校验并确认加载同一代次；播放端独立观察再核对目录大小和播放入口。失效证据不得代替现时大小。

媒体目录改变、标记缺失、挂载变化或扫描过期时先排查目录和扫描状态。不要通过重写任务或批量重试绕过暂停。

## 本地修改恢复

STRM/NFO 维护使用持久化修改意图。资产页的“本地修改待核对”表示尚未核对实际文件的操作；“最近的本地修改冲突”是保留的审计记录。扫描目录会先核对遗留修改，再读取当前目录，不重放删除或覆盖。

目录失联时先恢复挂载；绑定变化时核对原目录和登记信息，不能把旧操作转移到新目录。未知文件变化需人工确认；完成新扫描不抹掉最近冲突记录。关闭周期扫描、大小采集或播放端观察不会关闭实际修改后的补扫。

## 原转存文件恢复

文件匹配失败时，可在订阅详情指认原转存中的具体文件。系统先核对原转存和预留已完成、冻结配置仍有效、文件现时身份与清单一致，再从整理阶段继续；不会重新提交转存。任务或转存版本变化后须刷新窗口。原文件缺失、已用于另一任务、订阅暂停或远端结果不明确时，按提示先核对。

受保护的转存超时可通过任务文件接口的显式 `verify=true` 参数只读核对原目录。目录中出现候选文件不自动解除远端提交保护。只读批量报告使用 `tools/task_recovery_audit.py --database 数据库路径`，输出匹配建议与正常等待分类；该工具不访问云盘。

签名密钥只在首次安装且尚未建库时初始化。已有安装提示密钥缺失或损坏时，应恢复本安装原 `strm-sign.key`，不要删除数据库或生成新密钥绕过保护。

## 独立识别

`drivembyObservation` 配置 `enabled`、`sourceId`、`localRoot`、`fileBaseURL`、`redirectFrom`、`redirectTo`。当前运行方式设置 `entryMode: "agent-direct"`、`fileProbeURL: "http://172.17.0.1:18097"`，目录中的播放器地址保持 `http://192.168.0.4:8097`。通过 `drivembyUsername` 和 `drivembyConnectionPassword` 建立连接；服务只保存令牌，不返回密码。

观察对全部交付内容生效。观察器通过私有 Agent 验证原始 STRM 内容、签名和大小证据，HEAD 不跟随重定向，不调用 115。认证失效、映射变化或身份不一致会显示明确状态。结果中的 `public_playback_verified: false` 表示该观察不能代替实际播放器验收。

## 统一运行项目

`automedia` Compose 项目包含四个业务服务及一个专用更新控制器，沿用 Docker 默认 `bridge`。配置见根目录 `docker-compose.yml` 和与其保持一致的 `deploy/automedia-runtime.compose.yml`，镜像和私有路径输入见 `deploy/runtime.env.example`。

AutoMedia 的 GitHub 仓库为 `loochenx/AutoMedia`，私有镜像仓库为 `ghcr.io/loochenx/automedia`。NAS 部署使用 `automedia` Compose 项目名与 `AUTOMEDIA_*` 环境变量。已有安装切换前须核对挂载路径、数据库和外部卷，详见[首次部署统一命名的套件](system-updates.md#首次部署统一命名的套件)。

| 服务 | 监听与入口 | 数据边界 |
| --- | --- | --- |
| AutoMedia | `1158` 管理与订阅；`11580` 兼容签名重定向；容器 `8098` 承接 NAS `192.168.0.4:8097` 和 `172.17.0.1:8097` | 原 `/data` 和媒体挂载，用户 `1000:1001` |
| Drivemby Agent | 容器 `8097`，仅发布桥侧 `172.17.0.1:18097` | 原 Agent 外部卷；媒体只读 |
| 大小中继 | 与 Agent 共享网络空间，`127.0.0.1:8099` | 媒体、证据、身份和签名密钥只读；ACK 目录可写 |
| PanSou | NAS `805` → 容器 `80` | 原 `pansou_pansou-data` 外部卷，保留原搜索与代理环境 |
| 更新控制器 | 不开放网络端口 | 独占 Docker socket，使用项目外更新目录；主服务仅通过有限文件协议通信 |

播放 `/f` 先由真实 Agent 校验文件令牌，AutoMedia 仅接受已登记来源的签名 STRM 跳转，再复用原签名校验和 115 解析。有 User-Agent 时通常直接返回最终视频地址；无 User-Agent 保留兼容中转。图片、字幕和必要的 Agent 管理路由继续转交 Agent，管理登录仍由 Agent 验证，AutoMedia 管理 API 不从此入口开放。

## Agent 外网访问

Agent 的外网地址为 `https://drivemby.fn.250410.xyz`，局域网地址为 `http://192.168.0.4:8097`。Knock 映射目标保持 `http://172.17.0.1:8097/`，转入 AutoMedia 原生播放监听；宿主机 `127.0.0.1:8097` 未发布。

AutoMedia 使用 `AUTOMEDIA_AGENT_PUBLIC_HOST`、`AUTOMEDIA_AGENT_LAN_AUTHORITY` 校验入口 Host，使用固定 `AUTOMEDIA_AGENT_UPSTREAM_URL=http://172.17.0.1:18097` 访问 Agent。域名变更必须同时审查 Agent 外网地址、入口允许的主机名与 Knock 映射，按独立配置迁移执行。

中继启动脚本只在共享的 Agent 网络命名空间安装精确的 `192.168.0.4:8097 → 172.17.0.1:8097` 回连规则，随后撤销 `NET_ADMIN`、`SETPCAP`，只保留 `DAC_OVERRIDE`（cap2）用于读取 fnOS 媒体 ACL。媒体仍为只读挂载，`NoNewPrivs=1`；不修改飞牛宿主防火墙、路由或 sysctl。Agent namespace 重建时必须同时重建共享该空间的中继。

## 升级与自恢复

管理 → 系统更新提供版本检查、一键升级和独立的自动更新设置。PanSou 使用官方 latest，保留原有自动更新开关。AutoMedia、大小中继、控制器通过同提交的发布套件升级；其自动更新默认关闭，开启后按每日计划整套更新，保留兼容暂停镜像和独立实例交接。更新控制器的首次安装、权限和恢复流程见[系统更新](system-updates.md)。

Agent 使用自身页面的手动更新和自动更新开关，AutoMedia 不再接管其日常镜像更新，也不改写原有开关值。PanSou 继续由控制器每天检查并按策略更新；自建服务使用同提交套件，更新时冻结摘要且不改变 Compose。既有 Agent 镜像更新事务保留恢复能力；首次从旧执行器接管的步骤见[系统更新](system-updates.md)。独立主服务发布工具的权限和恢复边界见[发布与恢复](nas-release-recovery.md)。

使用未展平的 Compose 模板时，主机和更新控制器都要能按同一路径读取 PanSou 环境文件。模板使用安装目录中的 `.env.pansou`。如果现有 `PANSOU_ENV_FILE` 指向挂载范围外，请将该文件复制到安装目录，保留原内容和受限权限，并在部署的 `.env` 中更新路径。控制器用户需要读取权限。已把 PanSou 环境写入私有 Compose 的部署可以继续使用该配置。

PanSou 保留镜像内置后端监控，当前间隔 30 秒、超时 10 秒、连续失败 3 次后重启后端。隔离验收中，杀死后端约 28 秒恢复，SIGSTOP 卡死约 121 秒恢复。该监控覆盖后端，不能代替整个容器或 Nginx 的故障处理；Docker `unhealthy` 本身不会触发 `restart: unless-stopped`。运行中不再依赖独立 Autoheal 服务。

验收需检查带签名的文件入口、实际读取视频及拖动进度；局域网和真实外网应分别测试。Agent 自检绿色、私有观察成功或本地访问公网域名都不能代替异地播放器验收。恢复入口见[发布与恢复](nas-release-recovery.md)。额外稳定性观察、等待自然交付样本或补充实机证据已取消为清理前提；保留已有播放验证及当前可执行回归的真实结果，不把自检改写成实播结论。

部署文件中的挂载目录须预先存在。不要把本机回环地址写入播放器使用的 URL。密钥、Cookie、令牌与 Telegram 会话不要提交 Git。
