# Rex 局域网播放恢复（已有 Drivemby Agent）

适用：Rex 能浏览 Drivemby 的 NAS 文件目录，但打开已有的受管 STRM 时，Rex 的系统连接记录显示访问 NAS 8097 被拒绝。管理页和 11580 健康不等于 8097 可播放。TCP 尚未建立时无法获得实际 HTTP 路径与 UA，下面先只观察，不猜测播放入口。

在原安装的 AutoMedia 服务上增量启用；不得用单服务模板覆盖原项目，也不改变用户已保存的播放器服务器、STRM 文件或现有 Agent 身份。

1. 核实 Agent 正在运行，只绑定桥侧地址和私有端口。留存当前镜像、Compose 以及回滚点。确认 NAS 的 LAN 地址和 8097 端口没有被另一个应用占用。
2. 仅在 AutoMedia 服务增加原 NAS **LAN IP** 的端口映射，例如 192.168.0.4:8097:8098。不要将 8097 发布到所有接口，也不要把 Agent 的私有端口/管理页直接开放。确认公网转发、Knock 及路由器没有将这个局域网绑定发布到互联网；Host 校验本身不是网络访问控制。这个改动需要重建 AutoMedia 容器，网页热更新不会增加端口。
3. **先只观察再启用**。在该服务中设置下列环境参数（示例必须与当前 NAS 实际绑定一致）：

   - AUTOMEDIA_REX_LAN_PLAYBACK_MODE=observe
   - AUTOMEDIA_AGENT_LAN_AUTHORITY=192.168.0.4:8097
   - AUTOMEDIA_AGENT_UPSTREAM_URL=http://172.17.0.1:18097
   - AUTOMEDIA_AGENT_MANAGED_REDIRECT_ORIGINS=http://172.17.0.1:11580,http://192.168.0.4:11580

   不设置模式时，无额外监听端口。observe 仅依赖入口 authority，返回不可播放的 503，不访问 Agent 或 115、不下发播放直链。普通业务调度与本入口分类独立。
4. 一次原 Rex 授权样本打开操作即可检查 playback 日志，observe 阶段不能实际播放。只有 route=file ua=present stage=observe_eligible 才说明请求类型、单一可用 UA 和路径格式符合 managed 支持范围；仍未证明 Agent 文件令牌、签名、账号或 CDN/播放器网络路径。emby、other、observe_blocked_* 不得通过扩大代理来猜测修复；需另行确认。分类日志不记录 URI、路径、IP、签名、UA 原文、播放地址或凭据，每种事件每分钟最多一次。observe 不能作为播放验收。
5. 经独立审查并批准，才把 MODE 设为 managed，使用同一条已授权在库样本做一次真实测试。可见画面且播放时间持续前进才算验收通过，仅 8097 连通或 302 不是成功证据。遇到限流/验证码立即停，不能批量播放排查。不同 UA 独立缓存。相同文件和 UA 的 HEAD/GET 共享一次未完成的解析；不同文件未命中缓存且已有未完成解析时立即返回暂不可用，不追加并发解析。首个请求取消使该次共享结果失败，等待者取消只退出等待；取消后的迟到结果不缓存，失败后账户直链解析冷却 30 秒，系统不自动重试。所有 115 实际 HTTP 调用在同一账号协调器内串行，受配置的请求间隔与熔断保护；冷缓存播放可能等待已有网络请求完成，缓存命中无需外部 API。401、405、429、明确验证码或挑战、115 JSON API 任意重定向停止该账户调用，需人工恢复。空或不可用 UA 的两个播放重定向入口均返回错误，不进行默认 UA 解析或字节中继。
6. 若失败，恢复旧 Compose/镜像；不回灌数据库或修改 STRM。

仅实现已签名 /f/…/*.strm 文件播放及白名单静态媒体附件透传。Agent 每次验证原文件令牌：STRM 只有跳到白名单 origin 的签名 /redirect 时才交回 AutoMedia，校验签名与原绑定账号后按播放器 UA 解析直链；附件仅限字幕（.ass/.ssa/.srt/.vtt/.sub/.sup）与图片（.jpg/.jpeg/.png/.webp/.gif），单文件上限 64 MiB，禁止跟随重定向，不转发 Cookie/Authorization，也不访问 115。管理 API、/emby/、其他文件（含 .nfo 与非白名单后缀）、无 UA 字节中继不在范围内。

## 可选公网 HTTPS 线路（飞牛 Knock）

默认未配置 `AUTOMEDIA_AGENT_PUBLIC_HOST` 且仅映射 `192.168.0.4:8097:8098` 时，入口保持纯局域网隔离。如需恢复经飞牛 Knock 转发的公网 HTTPS 线路（对照 [docs/operations.md](operations.md#agent-外网访问)），需在确认公网暴露风险与 Knock 转发目标（`http://172.17.0.1:8097/`）后，在 AutoMedia 服务中同时配置：

- 端口映射新增桥侧地址：`172.17.0.1:8097:8098`（不绑定 `0.0.0.0` 或 `127.0.0.1`）。
- 环境变量新增：`AUTOMEDIA_AGENT_PUBLIC_HOST=drivemby.fn.250410.xyz`（仅填写主机名，可选 `:443`，不带协议与路径）。

启用后，`/readyz` 与 `/api/v1/system/status` 中的 `components.agentPlayback` 会如实反映 `enabled`、`mode` 和 `publicEnabled`。未配置 `AUTOMEDIA_AGENT_PUBLIC_HOST` 时，公网 Host 请求继续返回 `421`。
