# 系统更新

运行项目由原来的四个业务容器和一个专用 `update-controller` 组成。继续使用 Docker 现有 bridge，不修改飞牛宿主网络配置。业务数据卷、Agent 身份、签名密钥和播放器 ID 不变。

## 镜像及更新范围

| 组件 | 镜像来源 | 更新方式 |
| --- | --- | --- |
| AutoMedia | 私有 `ghcr.io/loochenx/automedia` | 与中继、控制器组成套件，一键更新或按独立开关自动更新 |
| PanSou | 官方 `ghcr.io/fish2018/pansou-web:latest` | 默认每天检查并自动更新，也可一键更新 |
| Agent | 官方 `registry.cn-hangzhou.aliyuncs.com/inch-studio/drivemby-agent:latest` | 使用 Agent 自带的手动及自动更新，不参与 AutoMedia 一键更新 |
| 大小中继 | 同仓库 `relay-<提交>` | 自建套件统一更新 |
| 更新控制器 | 同仓库 `updater-<提交>` | 临时执行器完成自身更新和交接 |

Agent 直接使用官方入口及原始镜像；自定义网络初始化位于大小中继内。中继在共享的 Agent 网络命名空间安装精确回连规则，再撤销 `NET_ADMIN`、`SETPCAP`，服务进程只保留 `DAC_OVERRIDE`。Agent 从启动起就没有网络管理能力。

Agent 官方页面负责自身更新。播放入口透传其手动更新请求、鉴权和结果，原样保存 `autoUpdate`、`disableAutoUpdate` 等配置字段；AutoMedia 不强制启停 Agent 自动更新。之前已关闭的开关保持原值，可在 Agent 页面重新开启。AutoMedia 的每日镜像检查、自动策略和一键更新仅管理自建套件与 PanSou，不再拉取或升级 Agent 镜像。

系统更新页的“自动更新”分别设置自建套件和 PanSou。自建套件默认关闭，已有安装不会自动开启；PanSou 保留原有设置。开启自建套件后，每日检查发现更新时，只有三个组件的候选镜像全部可用才提交整套更新，沿用同提交摘要冻结、等待空闲、备份、验收和恢复流程。修改开关只保存策略，不立即重启服务。套件暂不可用时，仍可独立自动更新可用的 PanSou。

`pull_policy: always` 在主动调用 Compose 时检查镜像；PanSou 的定时镜像检查由控制器负责，Agent 使用自身更新。没有引入 Watchtower 或 Autoheal。

## 正式版与 Beta

在「管理 → 系统更新 → 自建套件更新通道」选择正式版或 Beta。默认正式版读取私有包 `ghcr.io/loochenx/automedia:release-latest`，由现有 GitHub 发布工作流验收后发布。Beta 读取同一私有包的 `release-beta`，版本显示为 `v主.次.补丁-beta.提交前12位`。切换会清除先前候选并关闭套件自动安装；点击「检查更新」查看新候选，「一键更新」执行安装。Beta 只接受手动安装。切回正式版时，版本号较低的套件会等待新版。PanSou 和 Agent 沿用独立的更新策略。

### 本地发布 Beta

指定一台一次性 Linux/amd64 虚拟机作为唯一发布机。需要 Git、项目锁定的 Python/Node 和 Chromium/WebKit、systemd、sudo、Docker Engine、Compose 和 Buildx。验收会重启虚拟机的 Docker 守护进程；使用没有业务容器及生产数据挂载的虚拟机。构建和验收使用本机算力。

1. 用发布账户登录 GHCR。Token (classic) 需要 `write:packages` 和新包的写权限。NAS 和验收容器各使用具备新包读取权限的独立只读 Docker 配置。将包保持私有，正式版工作流所属仓库需要该包的 Actions 写权限。
2. 在干净的测试分支提交上运行 `make setup`、`make browsers`，再执行 `tools/publish_beta.sh /绝对路径/只读凭据/config.json`。发布端凭据由本机 Docker 客户端读取。只读配置必须能在 Linux 容器内独立使用。
3. 脚本运行本地检查和浏览器回归，从 Git 提交归档构建四个角色的镜像，验证版本、摘要和目录。随后在一次性 VM 内运行进程中止、Docker 重启、交接和恢复验收，成功后才推进 `release-beta`。失败保留按提交标记的候选供重试。推送测试分支和运行这个脚本无需创建 PR 或触发 Actions。

### 首次切换镜像仓库

旧控制器只认识安装时的包地址，需要先在 NAS 上引入新控制器。等新的正式套件已发布、新包只读拉取成功后，选定该次已验收发布的完整 Git SHA。在「系统更新」确认没有排队、执行或恢复中的批次；保留现有 Compose、工作目录和镜像。对于使用本文标准 `mediaauto-updater:current` 本地别名的 v2 安装，在 NAS 项目目录按以下步骤更新控制器。使用固定远端镜像的安装，先将 Compose 中的控制器镜像设为该已验收新镜像。若曾手工设置 `MEDIAAUTO_RELEASE_CATALOG`，移除固定值后才可使用网页通道选择。

```bash
: "${suite_revision:?请先设置已验收正式版的完整提交 SHA}"
registry_config=/vol1/1000/Docker/mediaauto-updates/registry
image="ghcr.io/loochenx/automedia:updater-${suite_revision}"
docker --config "$registry_config" pull "$image" &&
  test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" = "$suite_revision" &&
  test "$(docker image inspect --format '{{index .Config.Labels "io.mediaauto.role"}}' "$image")" = updater &&
  docker tag "$image" mediaauto-updater:current &&
  docker compose up -d --no-deps --pull never --force-recreate update-controller
```

待控制器健康后，从原网页检查并手动更新正式套件；主服务升级后显示通道选择。历史恢复中的安装须先用原批次完成恢复。协议 v1 安装使用本文的协议 v2 引导流程。

## 权限及通信

只有控制器挂载 Docker socket。控制器沿用 NAS 发布用户 UID 1000、GID 1001，通过附加 Docker 组 GID 994 访问 socket，不授予 Linux capabilities；副本文件因而保留与正式服务相同的可读身份。主服务继续以 UID 1000 运行，只能读取 `channel/status` 和写入 `channel/requests`，通过固定 JSON 协议提交检查、更新及自动更新设置。协议不接受镜像名称、URL、路径、命令或任意容器名。所有 API 均经过现有管理员会话及 CSRF 校验。

控制器不提供 HTTP 端口。它有修改本项目源码、数据备份和 Docker 资源的权限，Docker socket 具有管理宿主机容器的能力。控制器和发布工具共用根目录 `.release.lock`，同时只允许一个更新流程。私有日志、恢复状态和临时副本存放在主服务不可见的目录。

## Compose 文件与飞牛登记

所有运行容器只通过固定的 `/vol1/1000/Docker/mediaauto/docker-compose.yml` 创建。临时批次文件只提供冻结镜像和交接命令参数；控制器先比较 Docker 合并前后的完整配置，将参数短暂投影到固定文件，运行单文件 `compose up`，最后恢复原文件字节。`.compose-file.lock` 与 `.compose-operation` 日志保护这个过程；发布、恢复和执行器接管前先恢复未完成的文件投影。遇到外部编辑时保留冲突现场，不覆盖编辑。

容器通过冻结镜像创建后，Docker 的 `Config.Image` 可以合法地记录镜像 ID。主服务升级从固定 Compose 的实际渲染结果读取可切换镜像标签，并核对它仍指向当前运行镜像；不再把容器内的创建记录当成 Compose 配置。Compose 本身直接引用摘要、标签指向另一镜像或容器名不符时，仍在备份与停机前拒绝升级。隔离验收覆盖登记修复后的真实再次升级，不能仅用同版本无更新检查代替。

隔离验证会恢复原服务，其调度器可能在正式切换前再次入队。遇到这类忙碌状态，控制器等待作业结束并最多重试三次；仅在 `switch_started=false` 时重试。切换已经开始则进入原有恢复流程，不重复迁移或重放交付。

飞牛当前 Docker 页面把项目 `configFiles` 当作单个文件下载。旧版更新使用多个 `-f` 创建容器后，Docker 将这些路径用逗号登记；飞牛因此下载失败并显示空白。转换文件格式无法修复已有标签，必须使用相同镜像重新创建容器。禁止修改 Docker 数据库、伪造标签或修改飞牛系统文件。

升级到支持本节流程的控制器后，一次性执行：

```bash
docker exec mediaauto-update-controller python /controller/nas_compose_repair.py launch
```

它启动 `mediaauto-compose-repair` 临时执行器，继承控制器的受限权限和挂载。执行器持有发布锁及修复锁，核实没有更新或在途任务，保存原配置和五个实际镜像，转换为语义一致的 YAML，然后按 Agent、中继、PanSou、主服务、控制器顺序使用原镜像重新登记。过程有短暂服务中断，不拉取镜像，不修改业务数据、不回灌数据库。控制器的旧批次命令归零；身份、密钥、运行权限、端口、卷、网络和健康检查必须一致。新控制器在修复锁释放前只保持独立健康心跳，用户请求继续留在原队列。

执行器使用可恢复的重启策略；中断后继续同一日志，每个已确认步骤无需重新创建。检查 `private/compose-repair-<ID>/repair.json` 的 `phase=verified`、执行器退出码为 0，以及五个容器的 `com.docker.compose.project.config_files` 均为固定单文件。核对飞牛 YAML 页面、播放入口、身份和大小证据后，删除这一修复批次和已停止的临时执行器。失败时保留日志和原镜像，先排除错误，再启动原执行器继续；不得运行卷清理或恢复旧数据库。

固定部署路径：

- 正式项目：`/vol1/1000/Docker/mediaauto`
- 更新目录：`/vol1/1000/Docker/mediaauto-updates`
- 公开进度：`channel/status/current.json`
- 单个待消费请求：`channel/requests/request.json`
- 控制器私有状态及日志：`private/`
- 只读镜像凭据挂载：`registry/` → `/registry`

安装时必须事先创建上述目录。`channel/status` 需允许主服务只读，`channel/requests` 属于 UID 1000；私有目录权限为 0700。保留原有 `.release.lock` 所有权，不能由控制器创建一个使 NAS 发布用户无权访问的新锁。

## 版本展示

正式版本由 `app/version.py` 定义，线上版本以系统更新页及实际容器为准；Python 项目与前端包版本保持一致。发布流程将该版本写入正常镜像的 OCI version 标签，中继、控制器和兼容暂停镜像继承同一标签；四个版本不一致时禁止发布和更新。验收通过后发布同名版本标签；已发布版本不能绑定另一个提交，后续发布须递增源版本及包版本。页面只显示正式版本号，不展示提交哈希、镜像摘要或内部镜像地址。官方 Agent 优先读取其 `/ui/api/session` 返回的程序版本，并按实际镜像缓存；不同候选镜像在无外网、无业务卷、无端口映射的临时容器中读取版本，容器自行退出清理。官方镜像无正式版本号时显示“Tag latest · 构建 YYYY-MM-DD”，日期取官方构建标签或镜像创建时间；没有构建时间时仍显示可核实的 Tag，全部信息缺失才显示“未知版本”。这不是自行编造的软件版本号。

镜像摘要与提交继续用于冻结更新和判断实际变化，不按展示版本比较。因此同版本不同镜像仍能被识别，旧镜像未标注版本也不影响首次升级。发布目录格式和状态协议不变，现有 v2 控制器可以直接更新到带版本号的套件。

本次恢复验收同时修复了 Docker 重启后中继停止、但恢复目标镜像未变化时的处理：按当前 Agent 网络空间重新创建中继，并在初始化健康后核对权限，避免把“镜像相同”当成“服务已经恢复”。

## 发布源

`Publish runtime` 只接收同仓库 main 分支推送所触发、成功通过完整 CI 的显式发版：提交或 PR 标题须含 `[release]`，兼容以 `Release v` 开头的提交。普通推送只执行 CI。它先发布同一个提交的正常、兼容暂停、中继、控制器镜像和不可变发布目录，通过真实容器恢复验收后，最后移动 `latest` 与 `release-latest`。较早 CI 延迟完成时不能将发布指针移回旧提交。镜像携带提交标识及包含源码、前端产物和发布工具的校验归档；归档排除私有环境文件、数据库及依赖缓存。

保持仓库和镜像的原有私有可见性。GitHub Actions 使用其 `GITHUB_TOKEN` 发布；NAS 使用单独的 classic PAT，仅授予 `read:packages`。凭据通过终端 `docker login --password-stdin` 或交互密码提示写入专用 registry 目录，不能发送到聊天或写入 Compose。首次发布前，页面会明确显示发布源尚不可用，不会将本地重启报告成升级成功。

```bash
# 在 NAS 登录，不将令牌写入命令参数或 shell 历史。
docker --config /vol1/1000/Docker/mediaauto-updates/registry login ghcr.io -u loochenx
```

## 升级过程

AutoMedia 一键更新先拉取和冻结正式、兼容暂停镜像，核对提交标识及暂停标志，再从镜像内提取并校验发布包。保留正式 Compose 和 `.env` 的原字节，等待在途任务结束，复用 `nas_release.py` 的冷备、数据库事实检查、隔离迁移、正常及暂停启动探针，然后切换正式数据并验证就绪。更新过程中不重新入队历史交付，不批量修改 STRM。

PanSou 更新会冻结所拉取的镜像 ID，等待业务空闲，停服复制原数据到本次私有目录，保留原外部卷、私有环境及端口，再重建并等待官方健康检查通过。候选失败时恢复原镜像，保留当前卷和故障副本，不覆盖卷中的新数据。

旧版本遗留的 Agent 更新事务仍可恢复：已经切换但未验收的事务恢复原镜像组合并保留当前卷及故障材料；尚未开始的 Agent 步骤跳过，不再启动镜像升级。无法判定完成的旧步骤保留为失败并保存恢复材料。Agent 容器的显式重建仍需同步修复共享网络中继，这属于部署维护，不由日常更新触发。

控制器以独立线程每 10 秒发布一次心跳，主服务重启不影响执行。状态超过 60 秒没有心跳时，页面保留最后进度并拒绝新请求。完成的请求 ID 持久化去重，进程中断后不重新执行同一请求。恢复会先核对上次事务；已验收、仅清理未完成的操作继续清理，未完成切换的操作恢复服务。恢复失败时拒绝后续更新并保留日志，重启控制器可再次尝试恢复。

验收成功后删除本次临时备份和不再使用的已记录旧镜像。保留当前发布的正常运行镜像及必要兼容暂停镜像；清理前按已安装发布目录核对暂停镜像的角色、提交、摘要与内置停工标志。镜像缺失时只补拉冻结摘要，验证通过后才删除备份。上一个已安装版本的暂停镜像仅在归属可核实且没有容器引用时删除；其他项目和标签引用继续受到 Docker 保护。失败时保留故障现场，不进行全局镜像清理、卷清理或 `down -v`，不卸载已停用的原生 Emby 安装包。

## 状态说明

HTTP 状态投影与 v1/v2 文件协议分开。`current.json` 保持原格式；可选的 `run-details.json` 记录操作类型、阶段时间和安全错误码，并按批次 ID 关联。缺失、过期或无效的附加信息不改变更新权限。旧控制器升级期间仍可显示原有阶段，细分进度在新控制器安装后生效。

自建自动更新策略保存在控制器私有 `state.json` 的 `suiteAutomatic`，与原 `automatic`（PanSou）独立，并随实例交接保留。控制器通过可选的 `automatic-policy.json` 发布策略及对应心跳，HTTP 投影仅在它与当前 v2 状态心跳一致时提供 `suiteAutomatic`；缺失或不匹配表示执行器尚未确认支持。原检查、更新、PanSou 策略及 v1/v2 状态结构保持兼容。HTTP 策略接口的 `target` 缺省为 `pansou`，`suite` 将请求映射为三个固定服务 ID 的策略范围，不接受 Agent、单个自建组件或任意更新目标。旧执行器接管完成前，自建套件开关禁用。

备份镜像、备份数据、副本迁移、正常镜像验证、恢复镜像验证与正式切换分别报告进展。心跳只表示执行器在线，不更新阶段耗时。失败原因在恢复前记录，保留原失败阶段；命令、路径、凭据和异常原文仅进入私有日志。提交完成后的执行器收尾异常交给新控制器续办，不回滚已验收套件。

页面在浏览器本地仅保存未完成批次的阶段、组件状态和展示版本，不保存消息、错误详情或镜像地址。断线时禁止提交，重新加载后可恢复已保存进度；会话检查临时不可用时只显示本地进度，重新验证会话后恢复操作。服务器明确返回未登录时清除缓存并显示登录页。

检查或引导已拉取的不可变镜像在准备阶段只做本地复核，不重复拉取。缓存中的套件缺少任何角色时，整套更新保持禁用，重新检查并补齐后才启用。

代码和发布配置具备不代表发布源已经在线。部署记录应分别注明：本地门禁、控制器隔离测试、GitHub 发布、NAS 私有拉取、实际一键升级与失败恢复测试；没有完成的项不能标为通过。首次部署需要独立审核 Compose 的新增控制器和通信挂载，不能绕过代码发布工具的拓扑语义保护。

## 自建套件更新（协议 v2）

AutoMedia、大小中继和更新控制器按同一提交组成发布套件。选择其中一个组件会补齐整套更新；PanSou 保留独立的官方镜像自动更新策略。页面显示四个受管组件、自建套件当前及目标版本、交接进度和分项结果。Agent 在自身页面更新，不作为可选更新目标；旧批次中的 Agent 历史仍可显示。仅有可用的新版本时启用一键更新。

同一私有 GHCR 仓库增加 `relay-<提交>`、`updater-<提交>` 和 `release-<提交>`，保留正常及暂停镜像。发布目录冻结四个不可变摘要与协议要求，最后更新 `release-latest`；主服务 `latest` 指向当前正式版镜像。NAS 直接拉取已发布镜像，不在升级时构建。发布流程在一次性 GitHub runner 上执行真实 Docker 的进程终止、Docker 重启、恢复和无更新验收；不重启 NAS Docker 服务。

自建更新由当前已验证控制器派生一个临时执行器，沿用只读根文件系统、UID/GID、Docker 组、资源上限及原有四项挂载。原控制器准备好交接后只等待，不再写入公共状态。执行器持有发布锁，依次验证并更新主服务、中继、控制器。新实例以批次令牌、实际容器 ID、镜像摘要和启动时间确认就绪及取得所有者锁；不能用旧实例的共享心跳代替。提交后新控制器接续官方更新和清理。执行器工作期间可随 Docker 重启恢复，完成后取消重启策略并删除；常驻服务仍为五个。

版本检查通过 Docker daemon 按发布目录摘要预拉取并验证四个自建镜像的角色、提交、平台及暂停标志，之后才启用更新。检查不重启服务，不在 NAS 构建镜像；四个套件镜像最多两路并行下载，全部完成后按角色顺序校验，任一下载或校验失败都不接受该套件。重复拉取复用 Docker 的层缓存。控制器不再使用独立的 Registry manifest 客户端，避免它与正常镜像拉取使用不同网络路径。新实例接管已验证批次时也会清除旧的发布源失败状态。

首次启用需要先用旧发布流程部署兼容 v1/v2 的主服务，再在已发布的 updater 镜像中执行 `bootstrap_suite_updates.py`，挂载沿用现有控制器。引导只将中继和控制器别名规范为 `mediaauto-relay:current`、`mediaauto-updater:current`，其他运行配置不变。v1 状态和原配置保留至接管成功；失败恢复 v1 可读状态，业务数据库不回灌。引导完成前，管理页会禁止不完整的自建更新。

在 NAS 设置 `suite_revision` 为已通过发布验收、且已部署到主服务的完整 40 位提交后，首次引导可执行以下命令。Docker 组 GID 必须与现有控制器一致（当前 NAS 为 994），只读凭据目录沿用原配置。

```bash
docker --config /vol1/1000/Docker/mediaauto-updates/registry pull "ghcr.io/loochenx/automedia:updater-${suite_revision}"
docker run --name mediaauto-suite-bootstrap --network bridge \
  -e "MEDIAAUTO_RELEASE_CATALOG=ghcr.io/loochenx/automedia:release-${suite_revision}" \
  --user 1000:1001 --group-add 994 --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true --memory 256m --cpus 1 --pids-limit 128 \
  --tmpfs /tmp:size=32m,mode=1777 --tmpfs /data:size=1m,mode=0700 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /vol1/1000/Docker/mediaauto:/vol1/1000/Docker/mediaauto \
  -v /vol1/1000/Docker/mediaauto-updates:/vol1/1000/Docker/mediaauto-updates \
  -v /vol1/1000/Docker/mediaauto-updates/registry:/registry:ro \
  --entrypoint python "ghcr.io/loochenx/automedia:updater-${suite_revision}" \
  /controller/bootstrap_suite_updates.py
```

引导程序返回批次号后，临时执行器继续完成切换；以系统更新页该批次的最终状态为准。成功后删除已退出的 `mediaauto-suite-bootstrap`，不删除业务数据卷。已有 v2 执行器无需再次引导，后续升级直接使用系统更新页。

提交前失败恢复原中继及控制器，已经迁移的主服务使用目标兼容暂停镜像；提交后中断只接续剩余步骤，不降级健康套件。官方组件失败不会回滚已验收套件。失败现场保留，恢复失败禁止后续更新；成功即删除本批备份、探针、执行器和已记录的失效镜像引用，保留当前卷、运行镜像和当前版本的兼容暂停镜像。可从控制器私有 `installed-release.json` 核对冻结的正常、暂停、中继和控制器镜像；历史批次恢复命令在对应备份清理后不再可用。

若套件恢复失败，先修复日志指出的外部条件，再使用当前控制器中的固定恢复入口重试原批次：`docker exec mediaauto-update-controller python /controller/system_update_controller.py --resume-failed <批次UUID>`。该命令核对执行器标签和冻结镜像，只重启原恢复事务，不接受任意命令、镜像地址或数据恢复路径。官方组件单独更新也逐项持久化；某一组件失败不会阻止另一健康组件更新，恢复未完成时则停止并在执行器重启后继续恢复。

故障验收中的进程崩溃通过一次性 CI 主机对已核对身份的执行器进程发送 SIGKILL；不使用会标记人工停止、抑制重启监控的 `docker kill`。Docker 服务重启也仅发生在该一次性主机。失败产物包含执行器阶段、退出状态和重启计数，排除凭据及真实数据。NAS 不运行这项故障注入工具。

CI 和发布验收固定使用 Ubuntu 24.04；Python 环境和浏览器缓存按该系统及架构隔离，避免 `ubuntu-latest` 的系统切换混用缓存。自建批次还会冻结 Agent 身份摘要和容器 ID，主服务升级期间发生外部替换时停止中继切换并保留现场。

### 隔离验收与已有库存故障

隔离验收停用后台扫描，因此过期、尚未扫描或已拒绝绑定的库存不能要求直接返回正常媒体列表。发布探针对照停机备份中的原始数据库，只接受与原状态一致的 `inventory_not_current` 或未配置时的 `inventory_not_configured`；健康基线出现 503、其他错误码、鉴权失败和无效响应仍阻止发布。正常镜像另以全新数据库和临时目录验证新增交付、扫描及媒体库查询。探针结果保留库存降级原因，不能把更新成功当作目录已恢复。

目录标识文件、设备号和 inode 的运行时校验保持启用。NAS 重新挂载导致设备号变化时须单独核对原目录，禁止通过更新验收放宽写删边界或静默改写历史任务的冻结上下文。

一键更新复用最近 15 分钟内的版本检查结果，在执行前重新核验本地镜像及套件完整性，避免再次访问所有发布源。检查已过期或尚未检查时仍重新拉取；手动“检查更新”始终访问发布源。镜像被清理或套件不完整时拒绝执行，需重新检查补齐。

空闲检查允许尚未启动、没有租约且距离计划执行时间超过五分钟的排队作业跨更新保留；不会改变其状态、计划时间和历史。正在运行、等待重试、已经启动过、即将到期以及旧数据结构中无法确认安全的作业仍阻止切换。备份停机后及正式切换时会重复检查，避免作业在等待期间到期后被错误放行。

## 纯镜像部署

五个服务均从镜像运行。NAS 部署目录只需要固定的 `docker-compose.yml`、原 `.env`、它引用的私有环境文件、业务 `data/` 和发布/Compose 锁及恢复日志；更新目录继续保留通信通道、registry 凭据及控制器私有状态。媒体目录、Agent 和 PanSou 外部卷保持原位置。日常升级不在 NAS 构建镜像，也不依赖 NAS 上的 Git checkout、Python/Node 依赖或项目源码。

控制器及发布工具来自 updater 镜像。候选镜像中的发布包仅在私有批次内临时展开，用于校验完整运行文件摘要和隔离迁移；正常及暂停镜像仍须通过原有就绪、迁移事实和恢复验收。新批次记录 `deployment_mode=image`，备份部署配置和数据，不将源码复制回 NAS；旧批次沿用原恢复记录，不改变已开始的事务。成功后本批临时发布包、副本和工具随批次清理，失败时保留恢复材料。

第一次从旧控制器升级时，旧执行器可能仍复制一次源码。新控制器确认三组件已提交、运行镜像与冻结套件一致且当前暂停镜像可用后，再依据目标及原运行镜像的校验发布包清理旧源码。只删除清单内且内容摘要一致的文件，移除空目录；不递归删除目录。Compose 引用的环境文件和绑定挂载受保护，控制器自身的整个项目管理挂载除外。未知文件、本地修改、符号链接和发布包未收录的依赖缓存保留；源码范围内的清理结果记录在 `private/state.json` 的 `sourceCleanup`；因此有本地改动的部署目录可能仍有残留，不能直接整目录删除。根目录的 `.git`、`.venv`、`.tmp` 和其他不属于发布包的历史目录不在自动清理范围内，需单独核实归属。

已成功安装新套件后，可以通过控制器镜像中的固定入口复查残留；默认仅报告，显式 `--apply` 才删除已核实文件：

```sh
docker exec mediaauto-update-controller python /controller/image_deployment.py
docker exec mediaauto-update-controller python /controller/image_deployment.py --apply
```

入口持有 Compose 修复锁和发布锁，拒绝在未完成的更新事务中运行，并核对已安装套件与实际运行镜像。它不拉取镜像、不重启服务、不删除数据卷，也不清理其他历史备份或全局 Docker 资源。手动清理结果另存 `private/source-cleanup.json`。该入口只清理与当前镜像一致的文件；旧版本残留应优先由升级批次按其冻结的旧镜像核对。


## 请求确认

网页在发送检查、更新或策略修改前生成并保存请求 ID，通过 `X-Update-Request-ID` 提交。主服务在通信目录的 `requests/.receipts/` 保存只含操作身份的持久回执；相同 ID 和内容只返回原确认，不重复排队。回执目录属于通信与恢复材料，不随源码或升级批次清理。

提交断线后，网页通过经过管理员会话及 CSRF 校验的 `POST /api/v1/system/updates/requests/{id}/resolve` 确认结果。确认未收到的 ID 会被锁定为已取消，迟到的同 ID 请求不能再执行；网页随后允许用户重新提交新 ID，不自动重发业务操作。存在接收证据但尚不能确认终态时继续查询，不以超时猜测失败。控制器另外在只读状态通道发布最近 100 个终态批次的精简历史，供网页在错过中间状态时核对；原 v1/v2 请求信封保持兼容。
