# v6 配置恢复演练（新建离线副本，不上线）

`automedia-rehearse-config` **没有生产写入入口**。只读冻结的 v6 和 v7 库，验证清单后在新分配的私有临时目录生成 v7 副本。预览或失败即丢弃本次目录；显式批准后仅保留新的 `core.rehearsal.db`，不会替换项目或飞牛的数据库、Compose、镜像、正式配置或会话。

### 必需证据

- 将两个已 checkpoint 的独立冷备登记为 `*.frozen.db`；拒绝「core.db」等在线库名、符号链接、多硬链接（与另一路径共享 inode）、非普通文件和附带 -wal、-shm、-journal 的文件。**重命名不等于冻结或备份证明**。准备者必须先离线冻结并核实截止时间与实例，不能把活库或来自同一活库的副本当冷备。工具在已打开的目录与文件上复核单链接、身份、变更时间、大小及 SQLite 伴随文件，逐字节校验独立固定的 SHA-256；这些本地检查不能替代冷备来源证明。单个库上限 8 GiB，演练前留足两份冷库加副本写事务所需空间。
- `config.json` 是旧普通设置。`credential-presence.json` 只含允许的凭据名称和布尔存在性，不得使用 secrets.json。Manifest 的 `CredentialIndexFileSHA256` 是该文件精确字节的哈希；`V6.CredentialIndexSHA256` 是同一布尔索引经 Go encoding/json 对键排序、无空白编码的摘要。导入器不取回秘密值。
- 清单格式 `automedia-v68-recovery-copy/1`：`V6` 含源实例指纹、Cutoff、ConfigSHA256、DatabaseSHA256、CredentialIndexSHA256；`V7Instance`、`V7DatabaseSHA256`、`V7Revision` 绑定具体注册表与 v7 冷库；旧/新时区分别是 `V6Zone` / `V7Zone`。实例指纹是从可信独立清点得到的外部断言，不是靠文件名或 v6/v7 登录信息推出来的。操作者须从独立可信渠道核对清单 SHA 和目标实例指纹；摘要是完整性检查，不是签名。
- `VerifiedCollections` 为每个命名空间的完整性证明（含删除历史）；`Tombstones` 记录已删除 ID；`VerifiedRoots` 记录确已对应的目录 ID。无法证明删除历史时**不要标 true**；只恢复已核实标量，集合保留待核查。程序还会在副本事务中重读现有频道、源、计划、归属记录和已有草稿。单纯在 v7 看到“0 个”不是删除历史证明。

### 命令

先单独审核备份、实例与清单，再使用同一组冻结输入：

```sh
automedia-rehearse-config --manifest manifest.json --manifest-sha256 <清单SHA> \
  --v6-db old.frozen.db --v7-db current.frozen.db --config config.json \
  --credential-index credential-presence.json --target-instance <目标指纹>
```

预览输出不含地址和凭据。只有 `can_restore` 和 `disabled_draft` 可选。第二次执行时保留相同参数，**额外指定** `--approve-plan <planId> --expected-revision <版本> --select <选中的key>`；多项分别传 `--select`。没有“全部自动批准”、自选现有写入路径或在线执行模式。普通的 `automedia-config-preview` 输入来自合成 JSON，不能拿它的票据授权此命令。

### 事务与回执

- 正常库 `app_config` 的标量走 `settings.ApplyTx(..., SourceV6)`：只补未设置、经过注册表验证的键，不清空、不导入凭据。缩短留存、启用 TG 等在无实现或需要另外授权时都不会假装生效。
- 候选草稿在独立的 `v6_recovery_disabled_drafts` 名称空间，不进入正在运行的频道/RSS/维护计划。仅存获选稳定标识、必要的非运行参数和备份来源指针，没有地址、token、owner、access hash、游标或能启动流程的 enabled/next_run。不会主动写正式云盘、TG、播放器和 32 条缺集 hold。
- v6.8 的三种已知默认 cron 与 v7 不等价。只在来源时区已证实时以禁用草稿保留原 cron/时区，标记需要人工复核，不改写成 v7 默认值；未知计划/表达式或未证实时区不能选入。合成样本中 19+5+3+1=28 个禁用草稿不是生产恢复数量。
- 回执和以上更改在同一事务内；出错整批回滚。同一次副本演练内，重复请求须与本次已提交回执的完整字段、原始计数及版本一致，并核对当前注册表版本、选中标量与禁用草稿后才返回原回执，改变选择会被拒绝。再次运行 CLI 则会从相同冻结输入创建**另一份**独立副本，不是原地应用或重复生产操作。
- 副本可能含备份内已有的私密运行数据。输出目录 0700、数据库 0600，仅留在本机，不得上传或将它作为可读配置分享。此文件**不适合作为生产整库替换**。正式恢复还需先备份、核实线上身份/删除证据、独立准许选定项目、停写或事务内重核、可逆回滚和实机验收。

### 在配置中心查看报告

只将上一步**预览命令的标准输出**保存为 JSON；在「系统 → 配置 → 配置导入与导出 → 旧版配置迁移报告」选择该报告。浏览器在本机核对格式并按设置、待停用恢复的频道/来源/计划及需处理原因统计，不上传、不变更配置。报告不是恢复凭据，不证明当前飞牛上已有这些草稿。不要在此选择数据库、源配置、凭据文件或批准后的副本。普通设置的「选择配置文件」是另一条操作，不能导入迁移报告。
