# AutoMedia v7.0（Go 重构版）全系统架构与执行流程方案（最终定稿）

## 1. 架构定位与双轨 SLA 目标

本次重构采用 **Go 模块化单体（Modular Monolith）+ 升级版 React/shadcn 前端（`//go:embed` 单二进制集成）+ 冷热双 SQLite WAL**，围绕 **「三核驱动（身份中枢 / 统一获取交付管线 / 运行时与适配底座）」** 与 **「双轨 SLA 调度（极速开播快车道 + 无人值守稳态道）」** 构建。在 **100% 保留现有 28 组后端能力与 5 大前端模块** 的前提下，将 185 张表收敛至 ~45 张核心表，实现**秒级编译测试、低内存 NAS 7×24 无人值守自愈运行、手动点播 10–30 秒级出 STRM 可播**。

### 核心双轨目标（Express vs Unattended）

| 维度 | **Express 极速开播道（手动添加 / 播放器订阅 / 人工入库 / 手动洗版）** | **Unattended 无人值守道（长期追更 / 老剧补集 / 自动洗版 / 巡检）** |
| :--- | :--- | :--- |
| **核心体验目标** | **10–30 秒级生成 STRM 并触发 Emby 可播**，绝不被后台任务堵死 | **数月免人工值守**，安静自愈、零误删、零错配、绝不触发 115 风控 |
| **Worker 隔离** | 独立保留专属 Fast-Lane Goroutine 池，随时抢占执行 | 共享后台 Background Worker 池，受并发上限与退避节流 |
| **115 配额分级** | **P0（播放直链/浏览）→ P0.5（快车道转存与移动）**，可抢占后台配额 | **P1（后台合单转存）→ P2（目录巡检/扫库/GC）**，遇高优主动让路 |
| **选源与转存策略** | **秒传优先**（115 分享直转 > 秒传离线 > 常规离线），命中高信誉秒传源立刻发车，不等慢源超时 | 多源聚合评分 + **Transfer Coalescer 合单转存**，40 集老剧只调 1 次 115 |
| **整季渐进交付** | **首集先行**：新加多集剧集优先把首集/最新集（如 E01–E03）走快车道立即出 STRM 让你先看，其余集自动降级后台合单补齐 | 整季合单一次转存，按需提取缺失集后统一结算 |
| **交付流水线** | **先出 STRM + Emby 局部路径秒刷 + 前端实时进度条弹「已可播放」**；体积回填、海报预热、深度探针全部异步后置 | 完整规格核验 + 元数据刮削 + 回收站 7 天可回滚保护 |

### 十条架构与工程铁律
1. **TMDB 与身份中枢居于系统心脏**：外部帖子标题、种子清单、115 隔离目录真实文件名、存量文件四端**共用同一套纯函数确定性 Resolver**（手动选链也不得绕过身份校验）。
2. **有限编号分段替代线性 Offset**：只基于观测到的**有限编号分段（Finite Numbering Segments）**与审定映射解析集数；TMDB 观测缓存（CAS Snapshot）与生效身份解耦，更新快照绝不静默篡改已审批绑定。
3. **统一外部锚点（主 TMDB + 别名 TMDB + 豆瓣 + Bangumi）**：以 `primary_tmdb_id` 为唯一交付坐标系，将 `tmdb_alias`、`douban`（按需缓存，补齐国漫/国产剧中文别名、季级边界与首播日）、`bangumi`（精准分集 API）纳入同一套锚点表，保留 `tmdb_sibling` 防误绑黑名单。
4. **115 临时目录必须保留且任务级隔离**：所有转存与离线一律先落 `/MediaTemp/_am_job_<transfer_id>/`，经二次身份校验与规格核验后，按需 `move` + `rename` 入正式目录，杜绝正式目录混乱。
5. **预写意图（Write-Ahead Intent）防断电重提**：所有外部副作用（115 转存/离线/移动/删除）必须先落库 `state='submitting'` + `idempotency_key` 再发 HTTP；重启发现残留 `submitting` 一律进 `UNKNOWN_REMOTE` 对账；进程内事件总线仅作加速提示，权威状态全在 SQLite。
6. **冷热双 SQLite 分库 + 自动快照备份**：`core.db` 存高价值低频数据（每日自动在线备份保留 7 份），`runtime.db` 存高频可再生缓存与日志（按 TTL 清理 `VACUUM`，损坏重建零丢失核心数据）；强制短读事务与定时 `wal_checkpoint(TRUNCATE)`。
7. **统一路径虚拟化（`PathResolver`）+ 改路径防误删预检**：全局唯一组件负责 115 云端 / 容器本地 / Emby 三端路径互转；修改核心路径强制 Dry-Run 预检受影响资产数，切换期间暂停自动孤儿清理。
8. **声明式终态对账 + 115 风控全局熔断 + 优雅排空**：Reconciler 定期自愈；单源失效写死链负缓存并无感换源；115 触发风控毫秒级熔断 P1/P2 队列并告警；`LifecycleManager` 统一编排停机/热更新原子排空。
9. **OpenAPI Contract-First + 非空切片铁律**：Go 端自动生成 `contracts/api.openapi.json` 并锁死 `make contracts` 门禁；所有 DTO 列表字段强制初始化为非空切片（`[]T{}`），根治 `null.map()` 页面白屏。
10. **四条零容忍验收红线**：**0 错配集数、0 重复外部提交、0 误删文件、0 错误授权**。

---

## 2. 三核 + 双轨总体架构与 Go 工程骨架

```mermaid
flowchart TB
    subgraph UI["表现层 (//go:embed 单二进制)"]
        WEB["WebFrontend (React + shadcn/ui + SSE + ⌘K + Live Activity)"]
        BOT["Telegram Bot & MoviePilot / Player 订阅 API"]
    end

    subgraph API["接口、契约与代理层 (internal/api & internal/proxy)"]
        HTTP["HTTP REST API (chi + OpenAPI Contract-First + 非空切片 DTO)"]
        SSE["SSE Event Hub (快车道开播进度 / 日志 / 待办实时推送)"]
        PROXY["Playback Proxy (Go 高并发 302 / 流媒体代理)"]
    end

    subgraph CORE1["核心一：TMDB 与身份中枢 (internal/identity · 零外部 I/O)"]
        OBS["CAS 观测快照 (TMDB 主号 / 剧集组 / 豆瓣 / Bangumi)"]
        ANC["统一外部锚点 (tmdb_alias / douban / bangumi) + tmdb_sibling"]
        RES["确定性 Resolver (有限编号分段 + 可撤回 episode_redirect)"]
        PROJ["统一资产投影 + Dry-Run 推演 + 单剧诊断包导出"]
        OBS --> RES
        ANC --> RES
        RES --> PROJ
    end

    subgraph CORE2["核心二：统一获取、合单与交付内核 (internal/pipeline)"]
        REC["声明式对账器 Reconciler (期望终态 vs 真实资产自愈)"]
        ORD["AcquisitionOrder (Express 快车道 / Unattended 稳态道)"]
        CO["Transfer Coalescer (同链多集合单器) + Write-Ahead Intent & Permit"]
        H1["Search & Select (秒传优先 / 死链负缓存 / 源信誉权重)"]
        H2["Transfer (115 隔离临时目录 / UNKNOWN_REMOTE 人工对账)"]
        H3["Organize (二次身份核验 + 洗版规格核验 + 按需 move)"]
        H4["Deliver (PathResolver + 原子 STRM + Emby 秒刷 + 异步增强)"]
        REC --> ORD --> H1 --> CO --> H2 --> H3 --> H4
    end

    subgraph CORE3["核心三：运行时、双库与可扩展底座 (internal/runtime & storage & adapter)"]
        LIFE["LifecycleManager (优雅排空 Drain Barrier + 在线热更新)"]
        JC["双轨 JobCenter (Fast-Lane 专属池 + Background 节流池)"]
        DB["双 SQLite WAL：core.db (每日备份) + runtime.db (TTL 自清理)"]
        PM["PathResolver (115 / 容器 / Emby 统一路径虚拟化 + 变更预检)"]
        CB["115 全局风控熔断器 + P0 / P0.5 / P1 / P2 优先级队列"]
        IF["通用抽象接口 (StorageProvider / Acquirer) -> Pan115 实现"]
    end

    UI --> API
    API --> CORE1
    API --> CORE2
    CORE2 <-->|"四端统一解析 / 授权 / 投影"| CORE1
    CORE2 --> JC
    CORE2 --> PM
    CORE1 --> DB
    CORE2 --> DB
    JC --> DB
    LIFE --> JC
    LIFE --> DB
    CORE2 --> CB --> IF
    PROXY -->|"P0 最高优先级"| CB
```

### Go 技术栈与目录结构

| 层级 | 推荐选型 | 选择理由 |
| :--- | :--- | :--- |
| **语言与路由** | Go 1.23+ / `go-chi/chi` + `huma`（或 `oapi-codegen`） | 增量编译 1 秒级，原生 Contract-First 导出 OpenAPI 3.1 锁死前后端类型 |
| **SQLite 引擎** | `modernc.org/sqlite` + `sqlc` | 纯 Go 无 CGO 方便 Mac 交叉编译 Linux NAS 镜像；SQL 编译期强类型检查 |
| **实时推送** | 原生 SSE (`text/event-stream`) | 穿透 NAS 内网 HTTP 与反代稳定，实时推送快车道开播进度、日志与待办红点 |
| **前端嵌入** | `//go:embed web/dist` | 单二进制交付，Docker 镜像 ~35 MB，常驻内存 ~40–60 MB |
| **Telegram** | Bot API + `gotd/td`（含 QR 扫码与 2FA） | 完整保留账号扫码登录、2FA、频道预览与增量同步 |

```text
cmd/automedia/main.go          # 入口：配置、双库迁移、LifecycleManager 协调启动与优雅排空
internal/
  identity/                    # 【核心一】纯确定性身份中枢（零外部 I/O，全 Golden Fixture 单测）
    work.go                    # 主作品 primary_tmdb_id 与统一外部锚点（tmdb_alias / douban / bangumi）
    sibling.go                 # 同族兄弟条目（blocked 防误绑 / date_ref 日期对撞）
    segments.go                # 有限编号分段（Finite Numbering Segments）与 season_guard
    redirect.go                # 可撤回集数坐标重定向 episode_redirect（带防环检测）
    resolver.go                # 四端统一解析器（帖子标题 / 种子清单 / 115 真实文件 / 存量扫描）
    projection.go              # 物理资产向媒体库与多订阅命名空间的统一投影
    diagnostic.go              # 单剧脱敏诊断包导出与全链路内存 Dry-Run 推演
  pipeline/                    # 【核心二】统一获取、合单与交付内核
    reconciler.go              # 声明式终态对账器（自愈缺集、清理孤儿、智能播出频控）
    order.go                   # AcquisitionOrder（lane: express/unattended）+ 正交状态机 + 互斥锁
    coalescer.go               # 同链接多集合单转存器（40 集老剧合并 1 次转存）
    intent.go                  # Write-Ahead Intent 预写意图 + One-shot SubmitPermit 冻结凭证
    reputation.go              # 全局死链负缓存 + 发布源/字幕组信誉评分权重
    stage_search.go            # 检索、秒传优先策略、自动换源降级（Failover Cascade）
    stage_transfer.go          # 115 隔离临时目录转存、离线轮询与 UNKNOWN_REMOTE 对账
    stage_organize.go          # 二次身份校验、洗版头信息核验、按需 move 入正式目录
    stage_deliver.go           # 原子 STRM、Emby 局部秒刷、洗版旧版回收、非阻塞异步增强
  app/                         # 业务用例编排（订阅 / 洗版 / 人工入库 / 消息补集 / 待办 / 回收站 / 维护）
  runtime/                     # 【核心三】LifecycleManager、双轨 JobCenter、事件加速总线、定时自检
  storage/
    coredb/                    # core.db（配置/订阅/身份/资产）+ 每日 Online Backup 滚动 7 天
    runtimedb/                 # runtime.db（资源缓存/作业日志/Trace/负缓存）+ TTL 清理与 VACUUM
    pathmap/                   # PathResolver（115 / 容器 / Emby 路径虚拟化 + 变更影响预检）
  adapter/
    storage/                   # 通用 StorageProvider & Acquirer 接口定义
    pan115/                    # 全局风控熔断器 + P0/P0.5/P1/P2 优先级限流 + protocol + storage 实现
    tmdb/ douban/ bangumi/     # 元数据与按需 CAS 缓存适配器
    resource/                  # PanSou / Telegram / RSS / Torznab 统一索引
    emby/ strm/ notify/        # Emby 局部刷新、原子 STRM/NFO、通知推送
  proxy/                       # Go 高并发 302 / 流媒体播放代理
  api/                         # Contract-First REST API、MoviePilot/Player 兼容接口、SSE Hub
web/                           # 复用并体验升级后的 WebFrontend（构建产物嵌入二进制）
```

---

## 3. 核心一详解：TMDB 与身份中枢（双 TMDB + 豆瓣 + Bangumi）

```mermaid
erDiagram
    media_work ||--o{ work_external_anchor : "binds tmdb_alias / douban / bangumi"
    media_work ||--o{ tmdb_sibling : "tracks blocked / date_ref siblings"
    media_work ||--o{ media_episode : "owns canonical SxxExx episodes"
    media_episode ||--o{ episode_redirect : "receives redirected alias coords"
    media_work ||--o{ numbering_segment_rule : "stores reviewed finite segments"
    media_episode ||--o{ media_asset : "projects verified physical files"
```

- **统一外部锚点表（`work_external_anchor`）**：一表通吃 `tmdb_alias`（双/多 TMDB 号）、`douban`（解决《逆天邪神》等单 TMDB 号 + 豆瓣拆季/年番场景的中文别名与首播日锚定）、`bangumi`（国漫/日漫精准分集 API）和 `imdb`。唯一约束 `UNIQUE(provider, external_id) WHERE state='active'`，支持安全 `withdraw` 撤回并触发受影响订单 `rematch`。
- **豆瓣反爬保护**：严格限定为**「按需触发 + 永久本地 CAS 快照缓存 + 支持手工填豆瓣 ID/链接直接绑定」**，绝不进入高频轮询，风控受限时静默降级；只做作品/季级锚点，交付命名一律落回 `primary_tmdb_id` 的 `SxxExx`。
- **同族兄弟名单（`tmdb_sibling`）**：`blocked` 拦截「合集篇 / 重剪版」防误绑；`date_ref` 在剧集组残缺时辅助播出日期对撞建立有限分段。
- **单剧脱敏诊断包 + 内存 Dry-Run**：任意匹配异常一键导出脱敏 JSON 诊断包（TMDB/豆瓣快照 + 候选标题 + 隔离目录文件名），10 秒内转成 Go Golden Fixture 单测永久防回归；所有新规则、双号关联、人工入库、路径修改均支持先 Dry-Run 预览再执行。

---

## 4. 长期无人值守 & 极速开播系统化策略

### 4.1 极速开播快车道（Express Lane：手动添加 → 10–30 秒可播）
1. **入口自动打标 `lane=express`**：Web 手动添加订阅/单集、播放器（MoviePilot / Player）发起订阅、粘贴消息补集、人工入库、手动洗版自动进 Express 快车道。
2. **首集先行 + 渐进拆单**：手动添加多集老剧（如 40 集）时，前 1–3 集（或指定起始集/最新集）走 `express` 立刻发车，剩余集自动降级 `unattended` 走后台合单慢补——先看上第 1 集，后台悄悄补齐整季。
3. **秒传优先竞速检索**：快车道开启 3–5 秒软超时；一旦本地索引或 PanSou 返回高信誉 **115 分享直转源**，不等慢速源全部返回，立刻发车。
4. **先出 STRM + 局部秒刷，后异步增强**：115 `move` 入正式目录后立刻原子写 `.strm` 并调 Emby 局部路径刷新，同时经 SSE 推「已可播放」通知；体积回填、海报预热、深度音轨探针全扔异步低优队列。

### 4.2 长期无人值守自愈体系（Unattended Lane：数月免人工干预）
1. **自动换源降级 + 全局死链负缓存**：首选分享失效、缺提取码、或离线超时无进度时，自动写入死链负缓存（7 天/永久屏蔽）并无感切换第 2/3 个候选源；全部耗尽才静默等新资源事件秒级唤醒。
2. **智能播出节律调度**：连载剧仅在 TMDB 预计更新日 ±24h 活跃关注；完结且全集齐的剧自动切为静默，不再空转检索。
3. **115 全局风控熔断器 + 断点续跑**：任意请求命中风控码或掉登录，毫秒级熔断 P1/P2 队列并经 Telegram Bot / SSE 推送高优告警；你扫码解封后所有暂停队列自动续跑。
4. **冷热双库自维护 + 声明式凌晨自检**：每天低峰自动给 `core.db` 做滚动快照备份、对 `runtime.db` 按 TTL 清理 `VACUUM`、清理超 24h 失败隔离目录 `_am_job_*`、巡检 STRM 孤儿、自动回收超 7 天 `/MediaRecycle` 旧洗版文件。

---

## 5. 全功能盘点与精简决策矩阵（100% 覆盖现有 28 组能力）

| 业务域 | 现有功能（对应原路由） | 7.0 处置 | 架构与交互优化 |
| :--- | :--- | :--- | :--- |
| **媒体库与资产** | 海报墙、媒体详情、刮削、预热、多目录扫描、视频体积回填（`library` / `assets`） | **全量保留** | 海报改 `<Link>` 支持新标签多开；资产行操作区右对齐；扫描失败标为「未验证」 |
| **洗版中心** | `/library/:mediaId/wash` + `/library/upgrades` 双入口、洗版规则与预算 | **合并精简** | 媒体详情页 2 步原位发起手动洗版（走 Express）；`/library/upgrades` 专注自动规则与记录 |
| **订阅与身份治理** | TMDB 搜索与预览、订阅增删改归档、缺集管理、双 TMDB 关联、同族探测、编号审定（`discovery` / `subscriptions` / `episode_associations` / `episode_gaps`） | **全量保留并强化** | 统一外部锚点（双 TMDB + 豆瓣 + Bangumi）+ 诊断包导出；缺集 6 项筛选改横向滚动 Tab；批量补集改原位弹窗 |
| **资源、网盘与回收站** | 资源检索、链接健康检查、绑定媒体、提取码查看、云盘浏览、转存记录、回收站（`resources` / `resource_management` / `episode_resources`） | **全量保留并优化** | 5 项筛选改多行 Chip；死链负缓存与发布源信誉分；LAN HTTP 复制直弹已全选手动框；回收站 7 天可回滚 |
| **消息补集与人工入库** | 消息批量预览提交（`message`）、`/MediaTemp` 散落文件扫描认领（`temp_import`） | **保留并收口** | 默认走 Express 快车道；支持 Dry-Run 预览；统一过 `identity.Resolver` + `OrganizeHandler` |
| **任务与待办收件箱** | 4 个子 Tab（总览/待办/队列/跟进）+ 详情与决策（`jobs` / `tasks`） | **精简为 2 视图** | 收敛为**「待我处理（严格降噪）」**与**「执行记录（含 Express 标签 + 单集 Trace）」**；单动作不折叠 |
| **外部源与生态联动** | PanSou、RSS/Atom/Torznab 测试、Telegram 扫码/2FA/频道同步、MoviePilot API、播放器订阅与会话、播放代理（`external_sources` / `telegram` / `moviepilot`） | **全量保留** | 播放器订阅自动走 Express；Go `playback_proxy` 独占 P0 配额；新资源入库事务内秒级唤醒缺集 |
| **系统、安全与维护** | 控制台账号登录/会话、115 风控与能力探测、配置中心、维护计划、STRM 重建与孤儿清理、实时日志、性能诊断、在线热更新与排空（`management` / `integrations` / `settings` / `operations` / `system` / `system_updates` / `diagnostics` / `notifications`） | **全量保留** | 改路径强制 Dry-Run 预检；SSE 实时日志/状态/通知；`core.db` 7 天自动备份；`LifecycleManager` 优雅排空 |

---

## 6. 115 临时隔离目录 + 预写意图 + 合单交付时序

```mermaid
sequenceDiagram
    participant ID as "核心一：Identity Resolver"
    participant CO as "Transfer Coalescer (合单器)"
    participant DB as "SQLite (Write-Ahead Intent)"
    participant P115 as "Pan115 (熔断器 + P0.5/P1)"
    participant Cloud as "115 (/MediaTemp)"
    participant OH as "Organize & Deliver"

    CO->>ID: "合并同链多集 -> 冻结 One-shot SubmitPermit"
    CO->>DB: "事务预写 state='submitting' + idempotency_key (防断电重提)"
    CO->>P115: "mkdir(/MediaTemp/_am_job_{transfer_id}) + receive_share / add_offline"
    P115->>Cloud: "文件落入专属隔离目录"

    alt "进程崩溃 / 超时不确定远端结果"
        DB-->>CO: "重启扫到残留 submitting -> 自动进 UNKNOWN_REMOTE 人工二选一对账"
    else "风控触发 / 死链"
        P115-->>CO: "风控 -> 熔断 P1/P2 并推告警；死链 -> 写负缓存无感换源"
    else "隔离目录文件就绪"
        CO->>OH: "推进至 organize / queued (100% 归属本批次)"
        OH->>ID: "真实文件名二次解析 + 过滤仅缺失/待洗版集 + 洗版头信息核验"
        OH->>P115: "PathResolver 映射目标路径 -> move & rename 入正式目录 -> 清理隔离目录"
        OH->>OH: "原子写 STRM + Emby 局部秒刷 + SSE 推「已可播放」 + 旧版入 /MediaRecycle"
    end
```

---

## 7. 前端体验全面升级方案（交互设计师级收口）

配合 Go 后端的 SSE 实时流、Express 快车道、Dry-Run 预演和契约强校验，将前端从「能用」升级到「顺手、跟手、零割裂」：

### 7.1 即时反馈与实时交互（消灭「盲等与手动刷新」）
- **Express 极速开播浮条（Live Activity Pill）**：手动添加订阅、粘贴消息补集、手动洗版或人工入库触发后，页面底部出现轻巧的非阻塞实时进度胶囊，经 SSE 实时流式跳动 `搜源中 → 秒传转存 → 移动入库 → STRM 已生成`；就绪瞬间高亮**「已可播放」**并提供直达媒体详情 / Emby 入口，用户再也不用点完添加后切去任务页不停刷新。
- **全局 `⌘K / Ctrl+K` 快捷命令面板**：键盘党零路径跳转——一键搜片添加订阅、直达任意在追剧集详情、唤起「从消息批量补集」、或切到待办收件箱。
- **全站状态 SSE 无感同步**：115 风控熔断条、离线下载百分比、待办红点数字、实时日志流全部走统一 SSE 连接自动更新，断线重连后自动补齐差量状态。

### 7.2 零断层高频工作流（原位操作 + 一眼决策）
- **高频弹窗全部原位化**：把「从消息批量补集」「手动洗版」「单剧外部锚点（双 TMDB/豆瓣/Bangumi）与编号分段」「改路径 / 人工入库 Dry-Run 预演」全部做成当前页原位 Drawer / Dialog，关闭后严格保持原筛选条件与滚动位置，消灭跨模块跳转丢失上下文。
- **待办收件箱「一眼决策卡片」**：降噪后的每条待办直接内置完整上下文与单集 Trace 时间线，操作零多余跳转：
  - `缺提取码`：卡片内直接内联提取码输入框 + 一键续跑。
  - `UNKNOWN_REMOTE 对账`：并排展示已查到的隔离目录证据 + 两个清晰审计按钮（`确认未收到并解锁重提` / `绑定已有文件`）。
  - `编号分段歧义`：可视化展示来源集数区间与主 TMDB 集数对照预览，点一次确认即沉淀为永久 `numbering_segment_rule`。
- **全站海报与列表语义 `<Link>` 化**：媒体库、订阅列表、TMDB 搜索结果全部改用 `<Link to={...}>`，原生支持桌面端中键 / `⌘+Click` 并发多开对比、右键复制地址和悬停预览。
- **严格执行「单动作不折叠」**：任务详情页等处仅 1 个次要动作时直接平铺为 `outline` 按钮；多动作一律使用浮层 `DropdownMenu`，`<details>` 仅用于纯只读信息展开。

### 7.3 移动端人体工学（面向 NAS 手机端高频巡检与点播）
- **修复底栏几何对齐与角标**：移除 `layout.css` 残留的 `padding-right: 72px` 与图标隐藏规则；5 个底栏 Tab 严格等宽居中，「任务」角标回归图标右上角紧凑徽标，绝不遮挡或裁切文字。
- **多选项筛选器响应式重构**：硬规定 `SegmentedFilter` **仅限 ≤ 4 项**（桌面端 `w-fit` 不拉伸，移动端等宽单行不换行）；**≥ 5 项**（缺集管理 6 项、资源筛选 5 项）统一改用**横向平滑滚动带数字徽标 Tab 栏**或**可换行 Chip 组**，彻底消除两行胶囊与高度参差。
- **拇指友好型抽屉（Bottom Sheet）**：移动端点击洗版、批量补集、筛选面板与待办决策时，从底部拉出圆角 Sheet，主确认按钮固定在底部安全区，单手可轻松点按。

### 7.4 设计系统与容错质感收口（`shadcn/ui` + Tailwind v4）
- **补齐 `@layer base` 最小可控 Reset**：显式接管 `a`（消灭 `#0000EE` 默认蓝字下划线）、`fieldset` / `legend`（消灭洗版中心纯白直角边框）、`input[type="radio"|"checkbox"]`（锁定 `width: auto`，根治洗版单选圆点居中漂移）。
- **统一表面层级与禁用态**：全站严格收敛为 3 档暗色表面层级（页面底色 → 卡片面 → 嵌套子面板/浮层），消灭单张卡片内混用 3 种折叠边框；校准暗色主题 Primary 按钮禁用态对比度；清理 `layout.css` / `components.css` 遗留冲突；补齐中英文/数字混排空格（如 `选择 115 临时目录`）。
- **防误触与内网友好细节**：
  - 通知栏「清空」改为 `destructive` 样式并配二级确认，与「全部已读」和关闭按钮清晰隔离。
  - LAN HTTP（`!window.isSecureContext`）点击「复制链接」直接弹出已自动全选文本的手动复制框，去掉背后多余的「剪贴板不可用」红字报错。
  - 将配置中心的「有尚未保存的修改」拦截抽象为全局 `useUnsavedGuard` Hook，复用到洗版规则与订阅编辑页。
  - 115 风控熔断时在顶部展示可折叠的醒目状态条，一键直达扫码/验证解封入口。

---

## 8. 分阶段具体执行方案（并行分支，零停机切换）

在 `codex/v7-go` 独立分支（配 `git worktree`）推进，`main` 分支 Python v6.8 继续稳定服务线上 NAS，按 5 阶段交付：

| 阶段 | 周期估算 | 核心交付物 | 验收门禁（Gate） |
| :--- | :--- | :--- | :--- |
| **Phase 0：环境与双轨底座** | 3–4 天 | Mac 安装 Go；建 `codex/v7-go`；搭建 `chi` + OpenAPI Contract-First + `modernc.org/sqlite` + `sqlc` + 冷热双库（`core.db` 每日备份 / `runtime.db`）+ `LifecycleManager` + `PathResolver` + 双轨 `JobCenter` + `//go:embed` 前端托管；修复前端 P0 样式 Bug | `go test ./...` 与 `make contracts` 全绿；单二进制启动并打开全部前端页面，桌面+移动零样式破损 |
| **Phase 1：身份中枢 + 极速开播闭环** | 2 周 | 落地 `internal/identity`（CAS 快照、统一外部锚点 `tmdb_alias/douban/bangumi`、`tmdb_sibling`、有限编号分段、`episode_redirect`、四端统一 Resolver、Dry-Run & 诊断包）；抽象 `StorageProvider/Acquirer` 并移植 `pan115`（全局风控熔断 + P0/P0.5/P1/P2 队列）；打通 Express 快车道（首集先行 + 秒传优先 + Write-Ahead Intent + 隔离临时目录 + `move` 入正式目录 + 原子 STRM + Emby 局部秒刷 + 前端 Live Activity 浮条） | Golden Fixtures 全绿（含《逆天邪神》单 TMDB+双豆瓣季、《斩神》双 TMDB、合集篇拦截）；手动点播 30 秒内出 STRM；0 错配、0 断电重提 |
| **Phase 2：无人值守自愈 + 洗版 + 前端体验升级** | 2 周 | 落地声明式 Reconciler、Transfer Coalescer 合单器、全局死链负缓存、自动换源降级与发布源信誉分、统一自动/手动洗版（先验后换 + 回收站 7 天回滚）、人工入库、消息批量补集、降噪待办（含 `UNKNOWN_REMOTE` 一眼决策卡与单集 Trace）、SSE 实时流、Go `playback_proxy`；完成前端 P1/P2 体验升级（`⌘K` 命令面板、原位弹窗、移动端 Bottom Sheet、海报 `<Link>`、筛选器重构） | 40 集老剧合单仅调 1 次 115；并发 5 路零串台；模拟 115 风控毫秒级熔断后台且零误删；桌面+移动 Playwright E2E 全绿 |
| **Phase 3：生态补齐与 v6 数据迁移器** | 1.5 周 | 接入 Telegram 扫码/2FA/频道同步（`gotd/td`）与 Bot、MoviePilot 与播放器订阅 API（自动走 Express 通道）、资产多目录扫描/体积维护/STRM 孤儿清理、改路径 Dry-Run 预检、在线热更新与排空；编写 `automedia migrate-v6` 无损导入工具 | 导入真实 NAS v6.8 数据库副本零报错；主/别名 TMDB ID、豆瓣锚点、订阅、配置、资产 100% 映射 |
| **Phase 4：NAS 灰度验证与发布 v7.0** | 3–5 天 | 多架构 Docker 镜像（`amd64/arm64`）在 NAS 独立端口挂载副本试跑 48 小时，核验 4 条零容忍红线、后台无人值守稳定性与手动快车道开播速度后切换 `loochenx/automedia:latest` | 48 小时零异常、0 误删、0 错配、0 重提；正式发布 `v7.0.0` |
