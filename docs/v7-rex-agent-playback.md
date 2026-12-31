# Rex 局域网播放恢复（已有 Drivemby Agent）

适用：Rex 能浏览 Drivemby 的 NAS 文件目录，但打开已有的受管 STRM 时，Rex 的系统连接记录显示访问 NAS 8097 被拒绝。管理页和 11580 健康不等于 8097 可播放。

在原安装的 AutoMedia 服务上增量启用；不得用单服务模板覆盖原项目，也不改变用户已保存的播放器服务器、STRM 文件或现有 Agent 身份。

1. 核实 Agent 正在运行，只绑定桥侧地址和私有端口。留存当前镜像、Compose 以及回滚点。确认 NAS 的 LAN 地址和 8097 端口没有被另一个应用占用。
2. 仅在 AutoMedia 服务增加原 NAS **LAN IP** 的端口映射，例如 `192.168.0.4:8097:8098`。**不要**将 8097 发布到所有接口，也不要把 Agent 的私有端口/管理页直接开放。确认公网转发、Knock 及路由器没有将这个局域网绑定发布到互联网；Host 校验本身不是网络访问控制。这个改动需要重建 AutoMedia 容器，网页热更新不会增加端口。
3. 在该服务中使用四个部署参数，例如：

   ```yaml
   environment:
     AUTOMEDIA_REX_LAN_PLAYBACK_ENABLED: "true"
     AUTOMEDIA_AGENT_LAN_AUTHORITY: "192.168.0.4:8097"
     AUTOMEDIA_AGENT_UPSTREAM_URL: "http://172.17.0.1:18097"
     AUTOMEDIA_AGENT_MANAGED_REDIRECT_ORIGINS: "http://172.17.0.1:11580,http://192.168.0.4:11580"
   ```

   示例必须与当前 NAS 的实际绑定和已签名 STRM 来源一致。仅支持已经绑定的原 115 账号。不开此开关时，没有额外监听端口；不会开启任何扫描或播放请求。
4. 经批准后，用原 Rex 的同一条已授权在库样本验证：可见画面、播放时间持续前进。仅 8097 连通或 302 都不是完整播放证明。日志的 playback 类别显示 Agent 拒绝、未知来源、账号不符或受管重定向状态码，不记录路径、签名、播放地址或凭据。遇到限流/验证码立即停，不能用批量播放排查。
5. 若失败，恢复旧 Compose/镜像；不回灌数据库或修改 STRM。

仅实现局域网的已签名 `/f/…/*.strm` 文件播放。Agent 每次验证原文件令牌，只有跳到白名单 origin 的签名 /redirect 时才交回 AutoMedia，校验签名与原绑定账号后按播放器 UA 解析直链。管理 API、`/emby/`、其他文件、跨网播放、无 UA 字节中继不是此修复范围。
