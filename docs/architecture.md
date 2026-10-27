# MediaAuto 业务与技术架构

原生 Emby 播放器接口与同文件线路验证见 [单媒体版本与内外网线路](player-lines.md)。

本文描述 2026-10-21 当前工作区实现。NAS 已启用统一四容器；工作区代码是否上线，以具体发布批次的镜像、源码清单与验收结果为准。[四容器运行记录](four-container-runtime.md)保留原拓扑验收证据。用户已取消额外稳定性观察及等待自然样本的清理前提。

## 1. 系统目标与业务边界

MediaAuto 管理从“希望收集一部作品”到“可供播放器访问的媒体资产”的过程：记录订阅范围，核对已播出内容与本地库存，采集和选择资源，将视频转存到 115，整理云端文件，在 NAS 交付签名 STRM，并维护播放器所需的元数据和原视频大小。

按代码调用和部署关系，系统可以归纳为模块化单体：React 管理端、FastAPI API、任务流水线、维护作业和调度器运行在一个应用内，业务数据共用 SQLite；PanSou、115、Telegram、TMDB、Drivemby 是外部依赖。

| 业务事实 | 回答的问题 | 主要依据 |
| --- | --- | --- |
| 订阅意图 | 要收集什么、从哪一集开始、采用什么偏好？ | `subscription` |
| 库存事实 | 当前绑定的媒体目录里，哪些内容有可信证据？ | 完整扫描、`media_asset`、`asset_version` |
| 转存事实 | 115 是否接受操作，目标文件是否已确认？ | `transfer_job` 与提供方文件证据 |
| 交付事实 | 本任务是否交付了已验证、可追溯的本地资产？ | `asset_delivery_receipt` |
| 播放端识别 | Drivemby 是否识别了对应文件和播放入口？ | `presentation_observation` |
| 实际播放 | 此刻能否取得直链并读取视频？ | 当次播放请求及其响应 |

订阅成功表示意图已记录。交付成功不要求播放器已经识别；播放器已识别也不能永久保证外部视频仍可播放。

## 2. 业务总图

```mermaid
flowchart TD
    A[管理端或 Rex 创建订阅] --> B[核对已播出内容与本地库存]
    C[媒体目录扫描] --> D[可信本地库存]
    D --> B
    B --> E[为缺失内容创建媒体任务]
    F[PanSou 与 Telegram 采集] --> G[统一资源库]
    G --> E
    E --> H[选源与转存预留]
    H --> I[115 转存确认与云端整理]
    I --> J[签名 STRM 原子写入与交付凭据]
    J --> C
    J --> K[视频大小取证与发布]
    J --> L[播放端独立识别]
    K --> L
    M[人工视频入库及维护] --> C
```

扫描更新目录事实，核对比较订阅需求并创建任务。资源采集补充原料，任务选源消费已采集资源，二者分开执行。

## 3. 业务模块与职责

下表中的代码路径均相对于 `app/`。

| 模块 | 职责 | 主要输出 | 实现入口 |
| --- | --- | --- | --- |
| 媒体发现 | 从 TMDB 查找电影、剧集、季和元数据 | 可订阅的媒体身份 | `routes/discovery.py`、`services/tmdb.py` |
| 订阅管理 | 创建、恢复、暂停、归档，记录季范围、起始集和偏好 | 订阅及核对作业 | `application/subscriptions.py`、`subscription_commands.py` |
| 本地资产与库存 | 绑定目录，验证 STRM、身份与版本，发布扫描代次 | 当前库存、问题项、版本历史 | `services/filesystem_catalog/`、`library_inventory.py` |
| 缺集核对 | 将 TMDB 已播出集合与可信库存比较 | 缺集任务、本地收编记录 | `PipelineEngine.reconcile_subscription`、`inventory_reconciliation.py` |
| 资源中心 | 采集、去重、结构化、关联作品、判断覆盖和链接健康 | 可参与选源的资源 | `resource_catalog.py`、资源相关 services/jobs |
| 媒体流水线 | 推进选源、转存、整理与交付 | 任务、事件、交付凭据 | `services/pipeline*.py`、`pipeline_store.py` |
| 人工视频入库 | 识别人工入库目录，规划移动与同集处理 | 导入结果、STRM、待处理组 | `services/temp_import*.py`、`job_center/temp_import_jobs.py` |
| 维护与调度 | 扫描、补建 STRM、刮削、临时目录整理、预热等 | 可追踪的后台作业 | `job_center/`、`routes/operations.py` |
| 原视频大小 | 取证、续期、合并证据和发布代次 | 大小证据、中继清单与确认 | `services/video_size_*`、`strm_video_sizes.py` |
| 播放端接入 | Rex 协议、Drivemby 观察、Agent 原生入口与签名解析 | 订阅列表、识别结果、直链跳转 | `routes/moviepilot.py`、`presentation_observation.py`、`services/agent_playback*.py`、`main.py` |
| 运维与通知 | 配置、账号、风控、状态、日志、通知和发布恢复 | 可诊断状态与恢复手段 | `runtime.py`、`security.py`、`notify.py`、项目根目录 `tools/` |

## 4. 核心对象与身份关系

### 4.1 作品、订阅、媒体任务

作品身份由媒体类型和 TMDB ID 共同确定，剧集再加季号、集号。标题、别名、年份帮助检索和命名，不能替代规范身份。

订阅表达电影、整剧或指定季的需求，并带有起始集、分类、分辨率和画质偏好。整剧与指定季是不同范围；不同订阅可能覆盖同一个媒体身份，因此转存预留需要在订阅之外处理竞争。

电影任务在流水线内使用季集 `(0, 0)`；电影资产身份不使用剧集季集。剧集任务按目标季集推进。一个订阅可以有多个历史任务，当前有效任务受去重约束保护。

### 4.2 资源、来源与候选

`resource_item` 表示归一化后的资源，`resource_origin` 保留来源、消息或检索结果及覆盖证据。同一链接可以有多个来源，一个分享也可能覆盖多个作品或多集。

`resource_candidate` 是某个媒体任务的一次选源集合，具有自己的生命周期；统一资源库数量与某个任务的候选数量不能直接等同。

### 4.3 资产、版本与凭据

资产以媒体根目录和相对路径定位，`asset_version` 保存语义版本与验证信息。扫描记录观察到什么，交付凭据记录某个任务具体交付了哪个版本。同一作品可以有多个文件版本；业务统计按媒体身份计算，资产诊断保留文件粒度。

| 关联 | 业务含义 |
| --- | --- |
| 订阅 → 多个任务 | 一个需求逐集兑现 |
| 多个任务 → 转存与预留 | 包和来源可被多个任务复用，提交由明确所有者控制 |
| 根目录 → 多个扫描代次 | 每次观察有独立结果，通过校验才能发布 |
| 根目录 + 相对路径 → 资产 → 多个版本 | 文件变化可以追溯 |
| 写入意图 → 多个任务声明 → 交付凭据 | 一次已验证写入可满足多个匹配任务 |
| 资产版本 → 大小意图与识别观察 | 后续维护绑定具体版本，不能沿用被替换文件的结论 |

## 5. 自动订阅的完整流程

### 5.1 创建订阅

管理端或 Rex 请求先经过身份、范围与偏好校验。订阅写入与首次核对作业入队在同一个事务中完成，避免保存成功后遗漏执行。

恢复已归档订阅时复用订阅身份。播放器外部 ID 具有稳定映射，取消后恢复不会变成另一条外部订阅。

### 5.2 核对已播出需求

开始前必须确认本地库存当前可用。电影判断是否存在；剧集从 TMDB 获取剧和季信息，只对订阅范围内的已播出集计算需求，季集缓存通常在超过 6 小时后重新获取。

缺集由“已播出且属于订阅范围的集合 − 当前可信库存”计算，起始集过滤在此生效。调用 TMDB 后再次校验库存，防止外部请求期间库存已失效。

完结且收齐的订阅可跳过重复工作，但结论依赖有效库存、没有未结任务及足够新的已播出缓存；手动重新开始可强制核对。

### 5.3 创建任务与冻结交付上下文

为缺失内容创建任务前，必须准备好 `assetDelivery` 的全范围配置。新任务统一采用 `asset_delivery_v1`。

任务冻结根目录绑定、115 账号及凭证摘要、云端临时和正式目录、本地路径、签名密钥摘要、播放入口、命名信息和媒体身份。后续阶段重新校验边界，变化时保存暂停原因，保留原状态供恢复使用。

这保证重启和重试仍然处理原来的目标；修改配置不能把运行中的任务悄悄导向另一个账号或目录。

### 5.4 从统一资源库选源

`SearchStage` 只查询已采集并结构化的本地资源库，按作品、季集和质量偏好等排序，过滤已知不可用链接。

- 没有候选：进入 `waiting_resource`，等待资源到达或预热结果。
- 候选全部需要人工判断：进入 `awaiting_selection`。
- 有可用候选：选择后进入待转存。

联网检索由独立资源作业负责。创建或恢复订阅后的条件预热、手动预热和周期资源刷新，先把结果收入资源库，再供任务使用。自动预热受范围配置、缓存和查询预算控制。

### 5.5 转存与确认

转存阶段重新验证上下文，检查链接和季集证据。推测季号需要通过实际文件核对，不能仅凭资源标题交付。

调用 115 写操作前申请交付预留，确定当前任务能否创建转存、是否等待其他所有者、是否复用已确认结果，或必须先核对不确定操作。

115 接受请求后还要确认目标目录、提供方状态和实际文件，区分分享转存与 magnet/ed2k 离线下载。HTTP 请求成功不等于目标文件可用。文件与目标集对不上时，可人工确认文件。

### 5.6 整理云端文件

整理器按分类、作品、年份、TMDB ID 和季集规则生成目标路径，按配置比较同集文件的画质或大小。

移动、替换等副作用先记录整理意图；执行前后复核源、目标和上下文，结果必须与意图一致。保留现有文件时保存证据；替换时清理被替换的本地 STRM/相关文件，并使库存等待重新扫描。

### 5.7 交付本地资产

生成签名 `/redirect` URL，准备写入意图，原子发布 STRM，再回读校验内容、路径、签名和来源。校验后在数据库事务中一起写入资产版本、交付凭据、任务完成状态以及大小和识别的后续意图。

任务完成依据是已验证资产及交付凭据。元数据刮削、原视频大小和播放端识别在交付后继续推进，各有自己的作业、错误与重试记录。

### 5.8 收编本地已有内容

任务仍在搜索或等待阶段、尚无转存和交付副作用时，如果目标通过其他途径进入可信库存，可重新读取并验证文件，将任务记为 `adopted`。

收编生成 `local_adoption_receipt`，保存根目录、扫描、资产版本与哈希，表达本地已具备所需内容，不伪造新的转存或交付。

## 6. 资源中心与人工入口

### 6.1 统一资源库

PanSou 结果、Telegram 消息和人工链接，先归一化、去重、提取标题与覆盖结构，再关联规范作品身份。

资源结构可表达多作品、多季、多集和推测季号。覆盖证据必须保持作品归属，不能把同一消息内另一作品的集号混入目标剧。季别名、集号偏移与 TMDB 关联解决发布方编号与 TMDB 编号不一致的问题。

链接健康有独立缓存、到期和复检逻辑。暂时失败、过期判定与永久无效是不同事实，选源和转存分别在自己的边界处理。

### 6.2 消息补集与整包选择

管理端消息入口和启用后的 Telegram Bot 接收链接，先展示可匹配的作品、季集、覆盖和冲突，再提交确认范围。整包扫描也有独立作业与选择步骤，最终仍需满足任务和来源校验。

发送通知与接收消息是独立配置，开启通知不等于开启 Bot 入库入口。

### 6.3 人工视频入库

人工入库处理 115 临时目录下的 `人工入库` 子目录。启动后分批扫描、按作品分组，查询身份并预演整理方案，完整规划后检查跨组重复。

识别明确、没有重复和替换风险的组自动排队导入；身份不清、季集不明确、重复版本或可能回收已有文件的组保留待处理状态，需要人工补充或确认。执行前再次校验源与竞争文件指纹。

它保存导入目录、组、文件和作业结果，写入本地 STRM 并安排扫描。它不以订阅任务的交付凭据作为自身完成模型；后续订阅核对可根据新库存收编任务。

### 6.4 临时目录整理与全库维护

临时目录整理、STRM 补建/重建、元数据刮削和孤儿清理独立运行。预演与实际写入分开；本地实际修改通过统一写入边界使库存失效，并安排恢复扫描。无实际删除的路径不会让库存失效。

孤儿删除使用预览保存的指纹，只删除执行时仍符合预期的文件，避免删除预览后替换的新文件。

## 7. 本地库存的可信规则

库存以已登记根目录为边界，登记记录目录标记、设备和 inode 等绑定信息。扫描前后检查绑定，防止未挂载的空目录、换盘或路径替换被当作正常库存。

扫描主要检查 STRM 和 NFO，不下载视频。STRM 验证内容、目标与签名；媒体身份结合目录约定、NFO、交付凭据等证据，并要求相互一致。外部或未验证 STRM 可记录用于诊断，但不自动成为可信库存。

一次扫描经过租约、读取、保存观察、校验和发布。期间发生本地写入时通过 `change_seq` 阻止旧结果覆盖新事实，并安排重扫。失败扫描保留诊断和上次发布指针，不发布半份结果。

| 库存状态 | 含义 | 缺集核对 |
| --- | --- | --- |
| `initializing` | 尚无完整发布扫描 | 不推断缺集 |
| `current` 且根目录健康 | 已发布、绑定有效、足够新 | 可以使用 |
| `stale` | 最近完整扫描超过 30 分钟 | 需重新扫描 |
| `unknown` | 存在问题项、隔离、疑似丢失或目录异常等 | 停止据此推断缺集 |

业务读模型使用配置选定的根目录和绑定版本。原始诊断响应中的 `automation_enabled: false` / `can_assert_missing: false` 表示该诊断结果自身不能授权缺集动作，不表示整个订阅系统关闭。

小范围未解释消失先记 `missing_candidate`，后续至少间隔 30 分钟再次确认才能成为 `missing_confirmed`。一次消失超过有效存量的 10% 或超过 100 个文件会拒绝发布，要求检查。系统自己确认完成的删除单独记录，不按未知丢失处理。

周期扫描需显式启用，间隔 15 分钟。本地变更补扫独立于周期计划、大小采集和播放端观察：比较根目录 `change_seq` 与已发布扫描的基准序号，持久化去重和重试退避保证关闭这些计划后仍可恢复库存。扫描本身不创建缺集任务。

维护 STRM/NFO 写删先保存 `local_mutation_intent`，固定根目录身份和绑定版本。准备事务增加变更序号，文件操作在事务外进行并同步父目录，收尾事务提交修改事实；扫描发布同时拒绝未完成本地修改和交付写入。恢复只核对实际文件，不重放写入或删除；目录不可用保留待恢复，绑定或内容冲突保留诊断。启动恢复先于开放写入和 worker，活动集合与租约保护仍在运行的操作。

## 8. 副作用、幂等与恢复

数据库、NAS 文件系统和 115 无法参加同一个事务，实现采用“持久化意图 → 执行副作用 → 验证 → 提交事实”。

| 边界 | 机制 | 主要防止的问题 |
| --- | --- | --- |
| 创建订阅 | 订阅、来源和首次作业同事务 | 保存后遗漏执行 |
| 多任务竞争 | 按目录、绑定、账号、媒体身份和版本意图预留 | 同目标重复转存 |
| 115 提交 | 明确所有者、一次授权、回调去重 | 超时后盲目重提 |
| 云端整理 | 整理意图与源/目标证据 | 恢复时移动或删除错误文件 |
| STRM 发布 | 指纹、原子写入、回读和版本冲突检查 | 覆盖变化文件、误认成功 |
| 交付提交 | 资产、凭据、任务和后续意图同事务 | 有完成状态却无资产证据 |
| 本地维护 | 持久化意图、前后指纹、目录身份、活动操作保护 | 写入后崩溃遗漏补扫、误删替换文件 |
| 全量扫描 | 租约、目录绑定、基础变更序号与准备中操作屏障 | 部分或过时结果覆盖现状 |
| 大小发布 | 不可变代次、活动指针、校验和与中继确认 | 读取不同清单 |

预留主要阶段为 `reserved → bound → submitted → completed`；结果不确定时为 `reconcile_required`，失败或没有有效声明也有独立处理。优先核对已有远端结果，无法证明时要求人工处理。

这些机制提供可追踪、保守恢复的副作用边界，不承诺外部系统具有全局事务或“恰好一次”语义。

## 9. 状态体系与完成条件

### 9.1 媒体任务

| 阶段 | 内部状态 | 继续执行的前提 |
| --- | --- | --- |
| 选源 | `pending_search`、`searching` | 上下文有效 |
| 等待资源 | `waiting_resource` | 资源或检索条件到达 |
| 人工选源 | `awaiting_selection` | 指定候选 |
| 转存 | `pending_transfer`、`transferring` | 预留授权与远端确认 |
| 整理 | `pending_organize`、`organizing` | 文件和意图一致 |
| STRM 与交付 | `pending_strm`、`generating_strm`、`pending_delivery`、`awaiting_delivery` | 文件验证与交付提交 |
| 自主交付完成 | `completed` | 当前策略关联真实交付凭据 |
| 收编完成 | `adopted` | 关联本地收编证据 |
| 异常或停止 | `failed`、`cancelled` | 按阶段重试或保持终止 |

新策略的 STRM 写入、验证和交付由同一服务衔接，部分中间状态在一次调用或事务中快速推进，不表示每个状态都有独立 Worker。

`failed` 表示任务当前需要处理、尚未兑现目标；`completed`、`adopted`、`cancelled` 是已结任务。交付暂停原因保存在状态之外，保留恢复边界，并在界面呈现需要处理。

### 9.2 作业和任务中心

`job_run` 使用 `queued`、`running`、`waiting_user`、`waiting_resource`、`waiting_retry`、`succeeded`、`failed`、`cancelled`，表达作业执行，不能直接代替媒体任务状态。

任务中心将媒体任务、维护作业及资源/Telegram 子执行等投影为统一读模型，保留来源和关联。一次扫描成功、一轮资源刷新成功和一集交付成功，完成的是不同目标。

### 9.3 识别、大小与媒体库

播放端观察使用 `pending`、`indexed`、`reauth_required`、`binding_changed`、`manual_review`、`not_configured`；尚无记录时，新交付任务公开状态可为 `unknown`。

大小维护界面使用 `not_configured`、`pending`、`publishing`、`valid`、`expiring`、`expired`、`failed`；底层发布使用 `verified` 或 `prepared → switched → confirmed`，以及 `failed`、`superseded`。

媒体库另有 `not_in_library`、`partial`、`complete`、`current_complete`、`ended`、`in_library`。播出是否完结、库存是否存在、是否核对收齐、是否有任务运行，各自依赖不同证据。没有订阅或已播出依据时，不能凭“有文件”断言全剧收齐。

## 10. 原视频大小、识别与播放

### 10.1 大小取证和发布

STRM 是短文本，字节数与原视频不同。大小维护解析签名指针，从 115 原文件元数据确认路径、pickcode 与真实大小，生成绑定本地 STRM 哈希的证据。

证据默认有效期 30 天，在到期前 7 天进入续期范围；计划启用后每 15 分钟检查。增量续期保留未变化条目的原取证时间，不通过重写报告为旧证据续命。

发布先生成不可变代次，再切换 `active.json`，等待大小中继校验并确认同一代次。关闭自动发布时可只保存验证结果。中继在 Agent 上报元数据时按证据替换对应大小字段，不读取视频内容。

发布 `confirmed` 依据中继加载和验证确认；播放器目录是否体现正确大小，由后续独立观察核对，具有独立状态。

### 10.2 播放端独立观察

观察器从交付凭据取得预期资产，核对本地哈希、来源绑定、远端目录的媒体身份与相对路径、原视频大小、播放入口及原始 STRM，检查前后确认文件与大小证据未变化。

当前 `entryMode=agent-direct` 使用桥侧 `http://172.17.0.1:18097` 私有 Agent，HEAD 禁止跟随重定向，直接验证 Agent 返回的原始 STRM 与大小证据，不调用 115 或视频 CDN。目录中的局域网文件入口仍为 `192.168.0.4:8097`；同一媒体存在多个入口时按身份和大小核对候选，选择受信任的局域网入口。失败不会撤销交付凭据，认证、映射、暂未同步和证据冲突分别处理，可单独恢复或重试。观察结果明确保留 `public_playback_verified=false`，实际播放另行验收。

### 10.3 实际播放

```mermaid
flowchart LR
    R[Rex 等播放器] --> D[Drivemby 媒体目录]
    D --> M[MediaAuto 原生播放入口 8098]
    M --> A[私有 Agent 校验文件令牌]
    A --> S[MediaAuto 验证 STRM 签名]
    S --> P[115 直链]
    P --> V[视频数据]
```

MediaAuto 的独立 Starlette/Uvicorn 监听承接 `/f`，把原始路径、查询、请求方法与必要头交给固定私有 Agent。真实 Agent 先验证其文件令牌，只有来自已登记重定向来源的签名 STRM 才进入现有签名与 115 解析。有 User-Agent 时直接返回最终视频直链，客户端继续读取视频；无 User-Agent 时保留受控中转，HEAD 和实际流读取分别处理。该入口使用有界 HTTP 连接池，断开请求及时关闭上游流；不记录包含文件令牌的访问 URI。

首页、登录、配置、同步、图片、字幕和必要文件传输按明确路由转给 Agent，保留 Agent 会话与传输语义。MediaAuto 管理 API 不从播放监听开放；Agent 内置二进制自动更新入口被禁用；官方 Docker 镜像由专用更新控制器更新。播放监听的存活、Agent 可达性纳入主服务就绪检查，主管理监听继续负责进程信号。

### 10.4 四容器运行边界

所有服务归属一个 `mediaauto` Compose 项目，沿用现有 Docker `bridge`。MediaAuto 保留管理 `1158` 与兼容签名重定向 `11580`，新增容器 `8098`，映射 NAS `192.168.0.4:8097` 和 `172.17.0.1:8097`。Agent 的容器 `8097` 仅发布桥侧 `172.17.0.1:18097`。Knock 将 `drivemby.fn.250410.xyz` 转发到 `http://172.17.0.1:8097/`。

大小中继与 Agent 共享网络空间，监听 `127.0.0.1:8099`；保留原证据、ACK、签名密钥和 Agent 身份。PanSou 使用原外部卷并在 NAS `805` 发布其容器 `80`，镜像内置监控负责后端退出和健康失败后的重启。运行结构不包含独立地址 Nginx 或 Autoheal；PanSou 镜像内部仍包含其前端 Nginx。

Agent 直接运行官方镜像，从启动起仅有 `DAC_OVERRIDE`。自定义初始化放在大小中继中，初始权限为 `NET_ADMIN`、`SETPCAP`、`DAC_OVERRIDE`；在共享的 Agent 网络命名空间安装精确的 LAN `8097` 到桥侧 `8097` 回连规则后，执行中继前撤销前两项权限。两者最终仅保留 fnOS 媒体读取所需 `DAC_OVERRIDE`（cap2），媒体为只读，`NoNewPrivs=1`。宿主网络配置保持不变。暂时管理容器与运行服务分离，仅有维护卷和配置所有权所需的 `DAC_OVERRIDE`、`CHOWN`，无网络管理能力。

镜像升级与拓扑迁移共用发布锁，固定镜像并分阶段执行。代码发布比较仓库 YAML 与线上私有 JSON 的完整 Compose 运行配置，匹配后冻结线上原始字节，不把密钥写入仓库。恢复沿用当前数据库和原卷，保留切换后新增凭据，禁止回灌冷备数据或清理卷。

## 11. Rex 订阅协议

项目实现 Rex 使用的 MoviePilot 兼容接口子集，统一前缀为 `/api/v1`。

| 操作 | 接口 | 行为 |
| --- | --- | --- |
| 登录 | `POST /login/access-token` | 管理员密码换取限权播放器令牌 |
| 列表 | `GET /subscribe/user/{username}` | 全部启用且未归档的订阅，包括管理端订阅 |
| 创建 | `POST /subscribe/` | 创建或关联订阅范围，复用稳定外部 ID |
| 查询 | `GET /subscribe/media/tmdb:{id}` | 按媒体与可选季范围定位 |
| 取消 | `DELETE /subscribe/media/tmdb:{id}` | 允许取消且处于安全边界时停止并归档 |

账号当前固定为 `luochen`，令牌有效期 30 天，可撤销；关闭接口或管理员凭证变化使相关会话失效。播放器令牌不能访问管理接口。

取消检查运行中的核对作业、任务租约、转存预留和交付副作用，不安全时返回冲突，待到达安全边界再处理。成功后停止可取消的未执行任务并归档订阅，保留已交付文件与历史凭据。

整剧和分季范围不明确时要求指定范围或回管理端处理。管理端暂停、归档的订阅受来源规则保护，播放器不能任意覆盖管理员意图。

## 12. 前端页面与业务对应

管理端采用 React 19、TypeScript、React Router 和 TanStack Query。路由定义页面，查询缓存管理服务端读模型，统一 API 包装处理会话、CSRF、错误和异步跟踪。

| 页面 | 地址 | 主要业务 |
| --- | --- | --- |
| 首页 | `/dashboard` | 运行情况、待处理事项、整体状态 |
| 订阅与发现 | `/subscriptions`、`/subscriptions/tmdb/:mediaType/:tmdbId` | 找作品、订阅、查看范围与缺集 |
| 订阅详情 | `/subscriptions/:subscriptionId` | 逐集任务、选源、预热、补集、映射、核对与恢复 |
| 媒体库 | `/library`、`/library/:mediaId` | 本地库存与完整度 |
| 资源检索 | `/resources`、`/resources/:resourceId` | 原料、来源、健康与作品关联 |
| 任务中心 | `/jobs`、`/jobs/:jobId` | 执行关联、原因、重试、取消与日志 |
| 计划与维护 | `/maintenance` | 配置计划并运行整理、STRM、刮削等 |
| 本地资产 | `/maintenance/assets` | 登记、扫描、问题和版本、大小维护 |
| 人工视频入库 | `/maintenance/temp-import` 及历史详情 | 扫描、识别、处理冲突、导入和重试 |
| 配置中心 | `/config` | 账号和服务连接、目录及运行规则 |

页面不持有业务真相，离开后作业仍执行。“我触发的”浮窗只跟踪本浏览器触发的有限作业，任务中心提供完整视图。`localStorage` 保存偏好和跟踪 ID，不保存权威任务状态。

## 13. 后端分层与执行模型

| 层 | 代码（相对于 `app/`） | 边界 |
| --- | --- | --- |
| 启动装配 | `main.py`、`runtime.py` | 生命周期、鉴权、实例与连接归属 |
| HTTP 接口 | `routes/` | 校验、协议适配、调用用例和返回 |
| 应用用例 | `application/` | 订阅事务、库存核对、上下文、预留、交付与观察 |
| 状态契约 | `domain.py`、`contracts/` | 合法流转、稳定输入输出和公开状态 |
| 持久化 | `db.py`、`repositories.py`、各 Store | Schema、迁移、事务、查询与证据 |
| 能力服务 | `services/` | 解析、库存、阶段逻辑、整理、外部客户端和播放 |
| 作业执行 | `job_center/` | 入队去重、租约、重试、检查点、关联和读模型 |

订阅修改统一进入 `SubscriptionCommands`，管理端与 Rex 保留不同入口策略。Pipeline 编排阶段执行，订阅核对、资源供给、人工补集与消息接入由独立服务承担；Runtime 持有唯一调度器，JobCenter 处理器接收类型化能力对象，不持有整个 Engine 或 Center 的弱引用。持久化按任务生命周期、事件、候选、转存以及资源采集、来源、覆盖、查询和验证拆分，组合门面共享调用方的同一连接，不在跨域事实之间另行提交。

执行单元为：

- 一个 Pipeline Worker：获取媒体任务租约，按阶段推进，启动恢复过期租约。
- 一个 RuntimeScheduler：独立连接，每 30 秒只判断到期和入队。网络健康检查、缓存清理和通知进入运行维护作业，不在调度循环直接执行。
- JobCenter 三条 lane：`system` 1 槽、`resources` 1 槽、`sync` 2 槽。扫描和本地维护属于 `system`，资源采集/检查属于 `resources`，Telegram 和识别属于 `sync`。
- Telegram Bot 自己的轮询与交互生命周期。
- 每个 115 账号共享请求协调器，统一排队、缓存、限速与熔断，影响使用该账号的转存、维护和播放解析。

API 使用请求级 SQLite 连接，包含入队、人工导入、展示重试及配置失效操作。API、Pipeline 和调度器各自的入队门面沿用所属连接；只有实际 JobCenter 启动作业 worker，门面不启动新的会话或执行者。入队保存点保留调用方事务，任务、作业及事件可一起回滚。Pipeline、JobCenter、Telegram 来源和 Bot 各有自己的连接。扫描和阻塞的本地维护在线程中执行并独占线程连接；遍历有条目上限和取消检查，取消后等待文件线程退出。所有连接访问同一个 WAL 数据库，独立连接不等于多实例能力。

部署和租约设计面向单应用实例。增加 API 实例或 Worker 进程需要重新审视共享配置、账号协调器与副作用所有权。

## 14. 数据与文件归属

| 数据域 | 主要持久化对象 |
| --- | --- |
| 订阅与播放器 | `subscription`、`subscription_source`、`player_subscription_id`、`player_session`、`player_subscription_settings` |
| 媒体执行 | `pipeline_task`、`pipeline_event`、`resource_candidate`、`transfer_job`、`transfer_job_task` |
| 资源中心 | `resource_item`、`resource_origin`、查询/结果/采集作业表、健康和覆盖关联 |
| 库存 | `asset_root`、`asset_scan`、`asset_scan_observation`、`asset_scan_issue`、`media_asset`、`asset_version`、`asset_refresh_retry` |
| 副作用与交付 | `delivery_reservation*`、`delivery_transfer_submit_guard`、`artifact_write_intent`、`artifact_write_claim`、`local_mutation_intent`、`asset_delivery_receipt`、`local_adoption_receipt` |
| 大小与识别 | `video_size_collection_intent`、`video_size_schedule`、`video_size_publication`、`presentation_observation` |
| 作业与运行 | `job_run`、`job_relation`、`job_event`、`automation_schedule`、扫描计划、提供方运行状态 |
| 人工导入 | `temp_import_directory`、`temp_import_group`、`temp_import_file` 与作业元数据 |
| 元数据和消息 | TMDB 缓存，Telegram 账号/频道/消息/同步记录，通知相关记录 |

`*` 和概括名称表示一组表，具体 Schema 以迁移为准。默认数据目录为 `/data`：

- `mediaauto.sqlite`：业务和迁移记录；115 账号配置及 Cookie 目前也在云盘配置表中。
- `config.json`：路径、运行规则和服务配置。
- `secrets.json`：CredentialStore 管理的 API Key、令牌等；并非全部敏感数据只在此文件。
- `session.key`、`strm-sign.key`：管理会话与媒体签名使用独立密钥，轮换会话不应使媒体链接失效。
- `telegram-session.enc` 及独立密钥：Telegram 会话。
- 大小证据目录：不可变代次、活动指针和发布锁；确认有独立可写目录。
- `logs/`、`cache/`、`backups/`：诊断与辅助数据。

媒体目录默认在容器内挂载 `/media`。MediaAuto 写 STRM、NFO 和海报，原视频主体位于 115。Agent 和大小中继只读媒体目录。

已退出的远端库存表由 v86 删除；历史任务、事件和原始策略作为历史事实保留，不改写为新交付。迁移编号和必要升级代码保留，以便旧安装顺序升级。

## 15. 安全、配置与运维

管理 API 在 `/api/v1` 下按订阅、资源、任务/作业、资产、媒体库、导入、计划、集成和设置分组。管理端使用会话，写请求校验 CSRF；播放器使用独立可撤销令牌；公开播放入口校验签名并限流。

日志和错误统一脱敏。数据库与备份也包含敏感数据，不能仅排除 `secrets.json` 就把它们视为可公开材料。

首次运行需要管理员密码、115 账号和目录、TMDB、本地目录登记与扫描，并选择库存根目录/绑定版本和全范围交付配置。PanSou、Telegram、Drivemby 按需连接：缺资源源影响候选供给，缺 Drivemby 连接不改变已提交交付。

首次建库前生成 STRM 密钥；既有安装丢失密钥时阻止相关扫描与任务继续，不自动换密钥使旧资产失效。

| 现象 | 优先检查 |
| --- | --- |
| 缺集核对不可用 | 库存配置、完整扫描新鲜度、绑定和问题项 |
| 长期等待资源 | 覆盖、预热范围、PanSou/Telegram、季集映射 |
| 转存待核对 | 预留所有权、提交结果、目录和实际文件 |
| 交付已暂停 | 冻结目录、账号、密钥、命名配置及维护暂停标志 |
| 已交付但未识别 | 大小发布、认证、映射、观察与文件入口 |
| 大小发布中 | 活动代次、中继确认是否匹配且有效 |
| 播放失败 | 当次签名、风控、远端文件、User-Agent 和网络 |

`/healthz` 说明接口存活；`/readyz` 检查数据库、流水线、作业槽、调度器和重定向等组件。组件就绪不代表某部作品完成验收。

发布固定源码与镜像，备份数据、配置、密钥和会话，在隔离副本验证迁移后切换。恢复使用与当前 Schema 兼容的暂停版本及当前数据库，避免覆盖发布后的任务和交付事实。详见[发布与恢复](nas-release-recovery.md)、[运行与配置](operations.md)。

## 16. 契约、追溯与保留约束

任务、作业、订阅和库存的公开响应由 `contracts/api_responses.py` 定义，真实路由使用同一模型；缺省字段继续省略，显式 null、数值布尔及历史附加列保持原有传输语义。任务状态复用领域枚举，作业状态单独定义，交付和播放端状态不合并。

`tools/export_api_contracts.py` 仅装配路由并离线导出 `contracts/api.openapi.json`，不导入应用启动模块、不创建运行服务、不读取生产数据或凭据。锁定版本的 openapi-typescript 生成前端类型。后端门禁检查 schema，前端门禁检查生成文件；页面仍使用原 API 包装、React Query 与 JobTracker。

本地资产根详情增加 `localChanges`，包含待恢复数量和最多 20 条最近冲突。人工核对继续使用原扫描动作，不新增轮询。本地修改数量与最近冲突由同一条索引查询读取，不扫描已完成修改历史。资产及版本的来源投影按页批量读取真实交付凭据、带实际文件摘要和绑定的人工导入记录、已发布扫描证据；交付登记不标成完整扫描，不为人工导入补造订阅完成历史。

本轮收敛保留 SQLite WAL、单实例、一个 Pipeline worker、一个 RuntimeScheduler、三条作业 lane、账号协调器和四容器。拆分不改变冻结上下文、来源保护、稳定播放器 ID 或交付事务。进一步增加进程或服务需另行设计所有权和配置一致性，不属于本轮默认方向。

## 17. 对照代码阅读

建议按“装配 → 订阅 → 库存 → 流水线 → 交付 → 后续维护 → 界面”阅读：

1. [装配](../app/runtime.py)、[HTTP 与播放](../app/main.py)。
2. [订阅事务](../app/application/subscription_commands.py)、[订阅规则](../app/application/subscriptions.py)、[播放器协议](../app/routes/moviepilot.py)。
3. [库存读模型](../app/services/library_inventory.py)、[扫描编排](../app/application/asset_inventory.py)、[扫描发布](../app/services/filesystem_catalog/store.py)。
4. [流水线](../app/services/pipeline.py)、[选源](../app/services/pipeline_search.py)、[转存](../app/services/pipeline_transfer.py)、[整理](../app/services/pipeline_organize.py)。
5. [冻结上下文](../app/application/pipeline_delivery_context.py)、[预留](../app/application/delivery_reservation.py)、[交付事务](../app/application/asset_delivery.py)。
6. [交付后大小意图](../app/job_center/delivery_size_intents.py)、[大小发布](../app/job_center/video_size_maintenance.py)、[识别](../app/application/presentation_observation.py)。
7. [人工入库](../app/services/temp_import_run.py)、[作业中心](../app/job_center/center.py)、[维护操作](../app/job_center/operations.py)。
8. [前端路由](../WebFrontend/src/App.tsx)、[统一请求](../WebFrontend/src/api.ts)、[作业跟踪](../WebFrontend/src/contexts/JobTrackerContext.tsx)。

关键行为可对照 `tests/test_subscription_commands.py`、`test_filesystem_inventory.py`、`test_delivery_reservation.py`、`test_asset_delivery.py`、`test_presentation_observation.py`、`test_video_size_maintenance_jobs.py` 和 `test_review_inventory_lifecycle.py`，新增契约、来源与架构边界测试覆盖本轮收敛；具体门禁结果保存于本批实施记录。

## 系统更新边界

主服务通过有限的文件协议提交更新请求。独立更新控制器持有 Docker 权限，负责定时更新 PanSou，以及跨主服务重启执行版本更新、隔离检查和恢复。部署与权限详见 [系统更新](system-updates.md)。
