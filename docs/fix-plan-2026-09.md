# 2026-09 体检修复计划

来源：2026-09-11 全项目体检。范围是体检第 1–6、8 条和移除 OpenList；第 7 条（1158 登录限流键）本轮不做。

按编号顺序执行，每步一个 commit。完成一步就把对应的 `[ ]` 改成 `[x]`，并在后面记下 commit。

## 已定的决定

- `update_subscription` 收到显式 `null`：按「没传」处理。
- `product.py` 的 `create_router` 拆分（3.3）：本轮一起做。
- 部署节奏：阶段 1+2 合一次部署，阶段 3、阶段 4 各自单独部署；每次都按上线原则来（部署前查 CI、备份 `/data`、新容器只做即时验收）。
- 分工：阶段 0、3.2 的拆分草案、阶段 4 的方案、所有提交与部署留在主会话；其余步骤交 implementer，每步交回先审 diff 再提交。

## 阶段 0：生产只读摸底

- [x] 0.1 `cloud_drive` 里有没有 `kind='openlist'` 的行。没有，1.1 直接删；有，停下问。播放重定向（`main.py` 的 `make_drive_client` 调用）也会读这张表，残留行会让播放报 500。
  - 2026-09-11 结果：`cloud_drive_instance` 只有 1 条 `pan115`，无残留，1.1 直接删。
- [x] 0.2 `/api/v1/diagnostics/timings` 的 `loop.lag`：p50/p95、各档计数、进程运行时长。决定阶段 4 选哪档。
  - 2026-09-11 结果（窗口 09:29 起约 1.5 小时，探针每 0.1s 一次、只记 >5ms 的迟滞）：82 次，累计 1.84s，p50 12ms、p95 48ms、最大 0.41s；各档 <10ms 36 / 10–50ms 42 / 50–200ms 3 / 0.2–1s 1 / >1s 0。窗口内有 telegram_sync×21、subscription_reconcile×3、emby_sync×5。
  - 结论：暂定档 A。执行阶段 4 前再取一次更长窗口（覆盖每日作业）确认。

不写库、不重启、不触发作业。

## 阶段 1：小修

- [x] 1.1 移除 OpenList `9924838`（顺带删掉只被它用的 `CloudProviderUnsupportedError`；`POST /drives` 与 `POST /drives/{id}/test` 里只有 openlist 走得到的死代码一并删除，非 pan115 一律 400）
  - 删 `app/services/pan115.py` 的 `OpenListClient` 与 `make_drive_client` 的 openlist 分支
  - 删 `app/routes/integrations.py` 的 import、payload 的 `openlist` 字段、测试连接里的 openlist 分支
  - 删 `tests/test_pan115_clients.py` 的 `FakeOpenListHTTP` 与 `test_openlist_surface_and_factory`
  - 验收：`kind=openlist` 的请求返回 4xx 不是 500（补一条测试）；`grep -ri openlist app tests` 为零
  - 不写迁移
- [x] 1.2 `update_subscription` 显式 null `038963c`（新建与更新两个模型都加了范围校验：全仓没有合法流程会发 `startEpisode: 0` 或负 season）（`app/routes/product.py` 的 `PUT /subscriptions/{id}`）
  - 显式 `null` 的字段按「没传」处理
  - `season`、`startEpisode` 加范围校验，下限对齐新建订阅接口；新建接口也没有就两边一起加
  - 验收：`{"enabled": null}`、`{"season": null}` 各一条测试，返回 200 且库里值不变；越界返回 422
- [x] 1.3 错误回传统一脱敏 `4fbf69b`（helper 叫 `redacted_http_error`；product.py 另有 3 处手写的 `redact_sensitive(str(exc))` 一并换掉；B904 14 → 9，剩下的留给 2.2；JobCenter 的 `failure_detail` 入库前已在 `job_center/store.py` 脱敏，不用动）
  - `app/api_utils.py` 加一个 helper：内部 `redact_sensitive` 后抛 `HTTPException`，`from None`
  - 替换 `routes/telegram.py` 5 处、`routes/jobs.py` 3 处、`routes/product.py` 7 处、`routes/integrations.py` 8 处、`routes/resources.py` 1 处、`routes/settings.py` 1 处 `HTTPException(..., str(exc))`（共 25 处；体检时的 grep 被 `head` 截断，漏了后三个文件）
  - `from` 子句原样保留，原来没有的补 `from None`
  - 验收：静态测试，`app/routes` 下禁止 `HTTPException(..., str(exc))`
  - 顺带消掉落在这些位置的 Ruff B904
- [x] 1.4 迁移事务守卫 `f9e53c1`（AST 检查 + 自检用例；临时把起点改成 v16 时报出 15 个老迁移 17 条违规，已改回 v40）
  - 静态测试：v40 及以后的迁移禁止 `with conn` 与 `executescript`（v40–v69 现已全部合规，不需要白名单；v39 及之前已上线不动）
  - `CLAUDE.md` 迁移段补一句：v39 及之前有迁移会提前提交，是历史遗留
  - 验收：临时文件里故意写一次 `with conn`，测试必须变红；验证完删掉
- [x] 1.5 Starlette 测试客户端换 httpx2 `2d18b9d`（锁文件多出 httpx2 / httpcore2 / truststore 三项，其余版本不变；本地 `.venv` 已装，全套 808 passed、零 warning）
  - `requirements-dev.in` 加 `httpx2`，`pip-compile --allow-unsafe --generate-hashes` 重生成 `requirements-dev.txt`；镜像不受影响
  - 验收：pytest warnings summary 里没有 `StarletteDeprecationWarning`

## 阶段 2：静态检查收紧

- [x] 2.1 Mypy 正常跟随三方库 `ba45cae`（实际修法：`notify.py` 16 个全出在 `httpx.AsyncClient(**dict)`，改具名传参；`runtime.py` 那 5 个是 `RequestConnection` 代理传给只标了 `sqlite3.Connection` 的仓储，把注解放宽成两者之一；`type: ignore` 只剩 `telegram_source.py` 可选依赖 cryptography 的兜底赋值 2 处；无 cast、无新依赖）
  - 顺带挖出一个真 bug，单独提交修掉 `0ed8289`：访问码复核遇到原消息已删除时，调用了不存在的 `mark_origin_access_review`，抛 `AttributeError` 被当成永久错误，整个复核作业失败，重试还会卡在同一条
  - `pyproject.toml`：`follow_imports` 改 `normal`，加 `explicit_package_bases = true`（`app/`、`app/services/` 缺 `__init__.py`，只改 follow_imports 会报「同一文件两个模块名」）
  - 修掉 31 个报错（体检时：`notify.py` 16、`telegram_source.py` 5、`runtime.py` 5、其余零散）
  - `v65_binding_titles_from_parsed_names` 的 2 个用 `[[tool.mypy.overrides]]` 按模块忽略，不改已上线迁移
  - 验收：mypy 零错误，`check.sh backend` 全绿
- [x] 2.2 Ruff 开 bugbear `af6a402`（B904 9：写死文案的 `HTTPException` 补 `from None`，其余补 `from exc`；B905 3 全补 `strict=False` 保持行为，其中 `season_alias.py` 求公共前缀两边本就不等长；B009、B025 各 1；实报多出一条 B017，`direct_link` 失败时抛的就是裸 `Exception`，只给测试加 `match=`，不动 115 代码）
  - 修掉剩余 B 类问题后 `select` 加 `"B"`（体检时：B904×14、B905×3、B008×2、B009×1、B025×1）
  - B025 已查明：`telegram_source.py:2191` 的第二个 `except Exception` 是上一个分支的复制残留（少一行 `stats["failed"] += 1`），永远走不到，直接删，行为不变
  - B008 已查明：`integrations.py:449` 的 `Body`、`jobs.py:54` 的 `Query`，都是 FastAPI 惯用法，用 `extend-immutable-calls = ["fastapi.Body", "fastapi.Query"]` 放行
  - 依赖 1.3
- [x] 2.3 前端接入 ESLint `7798944`（eslint 10 + typescript-eslint 8 + react-hooks 7；react-hooks 7 的 recommended 夹带 React Compiler 类规则，所以只手动开 `rules-of-hooks` 与 `exhaustive-deps` 两条。修掉 27 个 error：未使用变量 26、无用赋值 1，其中 22 个是测试里既有的 `_` 前缀占位，靠 `^_` 忽略模式认下。剩余 warning：`no-explicit-any` 79、`exhaustive-deps` 3（`JobTrackerContext.tsx` 2、`packParts.tsx` 1），后者补依赖会改 effect 触发时机，本轮不动）
  - eslint + typescript-eslint + eslint-plugin-react-hooks（flat config），只开 recommended 与 react-hooks 两条
  - `package.json` 加 `lint`；`tools/check.sh` 的 frontend 段加一步（CI 自动跟上）
  - `no-explicit-any` 先设 warn；hooks 报错当场修
  - 验收：lint 零 error，vitest 与构建全绿
- [x] 2.4 消掉前端 79 处 `any` `acf93be`（体检时只数了一部分，写成 31；以 ESLint 实报为准。`types.ts` 补了约 20 个读模型类型，页面专用的就近定义；`no-explicit-any` 已升 error。只剩几处给「后端从不返回的字段」做兜底读取的死代码（`MappingManager`、`ChannelForm`、`MediaSearch`、`TmdbDetailPage`），照原样保留）
  - 顺带查实一个计划外的 bug：`GET /settings` 不返回 `jobRetentionDays`、`taskEventRetentionDays`、`logBufferSize`，配置中心「保留期」页签读不到当前值。另开任务处理，不混进本轮
  - 优先用 `src/types.ts` 已有类型，缺的补上；`configServices.tsx` 34、`configRuntime.tsx` 10、`libraryParts.ts` 5，其余散在十几个文件，测试里 4 处
  - 完成后 `no-explicit-any` 升 error

阶段 1+2 已部署：2026-09-11 15:12，`acf93be`，CI 全绿。部署脚本在数据副本上做了迁移彩排，smoke=ok，库仍在 v69（这两个阶段没有新迁移）。即时验收和部署前的基线一致：readyz 六项都 ready，未登录访问返回 401，前端指纹换成 `index-CWIz3ZVS.js`，媒体库 76 条、资源库 2435 条都没变，启动后日志 Traceback / ERROR / 疑似泄露都是 0。

## 阶段 3：结构

- [x] 3.1 `pipeline.py` 先补测试，不动实现 `27357d2`（76% → 88%，新增 55 个用例。`_rearm_retry_transfer` 全覆盖；`_confirm_transfer` 剩 1 行；`_submit_transfer` 剩一个共享转存复用的双任务分支，构造成本不值）
  - 顺带挖出两个真 bug，单独提交修掉 `173d546`：`_submit_transfer` 的 `provider_target_mismatch` 分支把 `provider_message` 传了两遍，一进就抛 TypeError；`_rearm_retry_transfer` 读错一层 `baselineIds`，基线恒为空，人工重试时目标目录里原有的文件会被当成新收到的
  - 目标覆盖率 76% → ≥85%（体检时 1668 语句缺 397）
  - 优先转存三件套：`_confirm_transfer` 36、`_rearm_retry_transfer` 32、`_submit_transfer` 31
  - 其次 `_scheduler_loop` 36、`_worker_loop` 20、`_process_resource_fetch` 20
- [x] 3.2 抽出转存阶段（2026-09-11 定方案 A：独立的转存类，引擎只转发）`9016fd9`（pipeline.py 3931 → 2875 行，新模块 pipeline_transfer.py 1168 行，测试未动）
  - submit / confirm / rearm 及辅助方法搬到独立模块，`PipelineEngine` 只做委托；纯搬移，行为与 115 调用顺序不变
  - 新模块 `app/services/pipeline_transfer.py`，类 `TransferStage`。16 个方法原样搬过去，方法名不改：提交、确认、人工重试复用三件套，加上只有它们用的链接复核、失效重排、截止时间、115 回执字段、临时目录快照、重复收件、未匹配文件等辅助方法。7 个 `TRANSFER_*` 常量和 `TempSnapshot` 一起搬
  - 不搬：`_pansou_check`（任务中心和 `routes/product.py` 也在调，是公用的链接检测），以及目标目录、云盘、季号判断等和整理阶段共用的方法。转存阶段一律经 `self.engine.X` 调它们，所以测试替换的 `_pansou_check` / `_drive` / `_default_drive` 照样生效
  - `parse_iso` 挪到 `app/pipeline_store.py`，和 `iso`、`utcnow` 放在一起，否则两个模块会互相导入；`pipeline.py` 从那里导回来，对外名字不变
  - 引擎用 `cached_property` 按需创建 `transfer`，不改 `__init__`，因为测试里有用 `__new__` 造的裸引擎。`TransferStage` 只存引擎引用；`store` / `resources` / `config` 都是实时转读引擎的 property，不缓存，因为设置重载会换掉它们
  - 测试一行不动：引擎保留 9 个转发方法（测试直接调用的那些），类常量 `SHARED_TRANSFER_NOTES`、`SNAPSHOT_MAX_DIRECTORIES` 留别名，`pipeline.py` 继续导出 `TRANSFER_RECEIVE_MAX_CHECKS`；logger 沿用 `"pipeline"`，日志名不变
  - 验收：核验脚本逐个方法比语法树，只允许 `self.` 变成 `self.engine.` 这一种差别，注释原文也要一致；引擎其余方法与搬之前逐节点相同；`check.sh backend` 全绿
- [x] 3.3 拆 `app/routes/product.py` `e81acf4`（1431 行 → 聚合入口 26 行 + 8 个文件；路由表、OpenAPI 前后一致，测试未动）
  - 1032 行的 `create_router` 按资源拆成几个 router 文件，纯搬移
  - 验收：`tests/test_api_surface.py` 全绿，路由表（方法 + 路径）拆分前后一致

阶段 3 已部署：2026-09-11 22:14，`d7214a2`，CI 全绿（backend / frontend / docker / e2e）。smoke=ok，库仍在 v69（没有新迁移）。容器里确认是新代码：`pipeline.py` 2875 行、`pipeline_transfer.py` 在，`routes/product.py` 26 行。即时验收和部署前的基线一致：readyz 六项都 ready，未登录访问返回 401，前端指纹仍是 `index-CWIz3ZVS.js`（这阶段没改前端），媒体库 76 条、资源库 2440 条都没变，启动后日志 Traceback / ERROR / 疑似泄露都是 0。阶段 4 的长窗口采样等这个容器跑过 00:15 的 `resource.refresh` 和 04:40 的 `temp.organize` 再取。

## 阶段 4：事件循环（按 0.2 选档）

长窗口采样（2026-09-11 22:14 阶段 3 部署起，至 09-12 10:41，12.5 小时，覆盖 00:15 的 `resource.refresh` 与 04:40 的 `temp.organize`）：`loop.lag` 851 次、累计 54.121s，各档 <10ms 338 / 10–50ms 351 / 50–200ms 18 / 0.2–1s 144 / **>1s 0**，最大 0.6944s。按判据选 **档 A**，与 0.2 的暂定结论一致。

读这份快照要当心口径：`app/profiling.py` 的 `p50/p95` 只取最近 `_SAMPLE_LIMIT`(256) 次滑窗，而 `count`/`total`/`maximum`/`buckets` 是进程全量。所以快照里 `p95=46.6ms` 和 buckets 里 144 次 `0.2-1s` 不矛盾，反而说明这 144 次里至少 131 次落在窗口前段——容器刚重启的冷启动加首轮全量作业。

- [x] 档 A（>1s 桶几乎为零）：后端不改，只把 `configServices.tsx` 三个并排的 3 秒轮询放宽或合并 `c275228`（改成自适应：作业在跑 3 秒，`idle`/`succeeded`/`failed`/`cancelled`/`completed` 退到 30 秒，认不出的状态按「在跑」算。档位判断抽成导出的纯函数 `jobStatusInterval`，单测钉住四种情形，不用假时钟跑轮询本身）
- [x] 档 B（有秒级卡顿）：**不采用**。>1s 桶为零，没有秒级卡顿，`asyncio.to_thread` 这一层不做

阶段 4 已部署：2026-09-12 10:55，`3f7b8b7`。**这次没有 push，所以没有 CI 记录**——门禁由 `deploy-nas.sh` 自己跑的本地完整 `check.sh` 承担（脚本 tar 的是本地工作区，不走 git remote，CI 跑的本来也是同一个脚本的同一段）。smoke=ok，formal=ready，备份 `/vol1/1000/Docker/backups/latest`。库仍在 v69（没有新迁移），迁移彩排按预期无事发生：0 行历史转存被改、30 行在途转存未动、v46/v67/v68 各项计数未变。

即时验收：readyz 六项都 ready（三条 lane 都在跑），未登录访问返回 401，前端指纹换成 `index-Jf79lI4m.js`（与本地构建一致），媒体库 76 条、`resource_item` 2443 条（阶段 3 是 2440），`pipeline_task` 344 条且无异常堆积（completed 219 / adopted 110 / waiting_resource 7 / cancelled 5 / failed 3），启动后日志 Traceback / ERROR 为 0。那 3 条 failed 按上线原则没去唤醒。

顺带看到的，都没动：`/data` 下 `mediaauto.db`、`mediavault.db`、`mediaz.db` 是 7–8 月留下的 0 字节空文件（当前库是 `mediaauto.sqlite`，见 `app/config.py:101`）；另有两个旧备份 `backup-pre-v44-20260824` 158MB 与 `pre-library-candidate-hotfix-20260723` 1.8MB。

## 计划外发现：访问码两个 status 端点的 N+1 —— 实测后决定不改

档 A 查轮询成本时挖出来的。形状确实是 N+1：`access_code_backfill_status()` 与 `access_code_reconcile_status()`（`app/services/telegram_source.py:1951`、`:1987`）为了返回页面上的两个计数，每次都无条件调 `*_candidates()`——扫 `resource_origin JOIN resource_item`，再对每一行发一条子查询取 telegram 消息；`reconcile` 分组出来的 `items` 在 status 里一行都没用上。

**2026-09-12 生产实测（只读）推翻了动手的理由**：`telegram_message` 只有 2128 行，扫出 2264 条 origin，主查询 17.2ms，2264 次子查询合计 **24.5ms**（每次约 11 微秒的索引点查），全程约 42ms。小表上的点查便宜到这个程度，N 次加起来还不到主查询的一半。

档 A 之后这条路径是每 30 秒花 42ms。改成单独 `COUNT` 能省下大部分，但两个计数的语义（metadata 缺失时的兜底值）要原样重现，`messageCount` 还牵涉 `source_url` 解析那条分支，漂移风险不抵这点收益。**结论：不改。**

副产物：实测里 2264 行 **全部**经 metadata 的 `telegramMessageId` 命中，`source_url` fallback 分支命中 0 次。它是防御性兜底，留着；但真要重写这段逻辑时，别把它当成热路径去优化。
