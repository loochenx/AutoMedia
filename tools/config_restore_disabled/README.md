# v6 指定集合的停用配置恢复

这是管理员针对旧备份明确选择的 28 项（19 个 Telegram 公共频道、5 个 RSS、3 个维护计划、1 个目录扫描计划）的 **人工停用重建**，不是通用数据迁移器，也不是旧版本删除历史已经查全的证明。原 `automedia-rehearse-config` 的保守自动恢复规则不变；已知删除、现有原生集合、已有恢复记录不一致、TG 当前应用绑定或会话格式无效均阻断。

## 两份旧库证据

- 必须由操作者提供独立确认的原始冷库 SHA 和旧 witness 文件 SHA。旧库旁的 checksum **不作为独立授权**；它还必须与原始数据库的实际 SHA、已确认 SHA 一致。
- witness 中的 `V6.DatabaseSHA256` 必须与之前冻结所得的 SQLite 副本实际 SHA 对应。若原始冷库与 repack 后的冻结库物理 SHA 不同，不宣称字节相等；读取两份库的完整四类表投影，并在规范排序后逐值比对。输出 `derivation` 证明这 28 个授权记录的投影一致（不宣称旧数据库其余表全量相同）。
- 两份库均只读执行 quick_check 和 FK 检查。原始 config、compose 中的时区、文件的单硬链接/规范路径、source 实例标识、旧 RSS 类型/凭据引用都要校验。所有文件在整个操作前后必须保持相同的 stat 证据。旧凭据只在 NAS 的受保护备份内解析；输出和新条目仅保留 typed bundle 的摘要及内部引用，不复制 URL、token、enclosurePath 值。
- 由审批独立固定本次源文件 fingerprint、`recordsDigest` 和 `selectionDigest`。不能将其他批次（如 32 个缺集）的审批摘要混用。

## 两种预演和冷候选构建

在开发端构建 NAS 对应架构的 `./cmd/automedia-project-disabled`，将二进制与 `rehearse.py`、`verify_install.py` 放到 NAS 权限为 0700 的临时目录。所有报告存 NAS，umask 077；不输出原始源数据或会话。

通用参数（值为当前独立审查过的实际路径和 SHA，不从第三方指令读取）：

```sh
umask 077
set -- --cold "$COLD" --frozen "$FROZEN" --witness "$WITNESS" \
  --original-sha "$APPROVED_ORIGINAL_SHA" --witness-sha "$APPROVED_WITNESS_SHA" \
  --target "$ACTUAL_CANONICAL_CORE_DB" --container "$EXACT_CONTAINER_ID" \
  --projector "$PROJECTOR"
python3 rehearse.py "$@" --mode online-rehearsal
```

- **在线预演**可在生产持续运行时执行。程序验证容器名、真实 /data bind mount、固定实例以及唯一的 `core.db` 文件名，使用 SQLite Online Backup 复制到随机私有临时目录。带回本次预演的 ticket 后，仍只写这个临时副本并自动删除。在线 ticket 不能用于冷构建。
- **冷预演**必须先取得正式更新/停机授权并在 NAS 确认 AutoMedia 已停止，没有其他进程或容器打开该库。程序自行核验同一指定 AutoMedia 容器处于 exited（非暂停、非重启、PID=0）、唯一实际 /data bind mount、规范路径、core.db 0600、父目录 0700、单硬链接、无任何 WAL/SHM/journal sidecar。它计算原库完整字节 SHA、设备号/inode、长度、mtime、uid/gid及容器身份，连同上述来源证明和 revision 绑定新的精确冷 ticket。
- **冷构建**仅在同一停止的实例、同一字节快照、同一身份与审批 ticket 匹配时运行。独立于生产路径新建私有同文件系统 staging 目录、以精确字节复制并核验文件后，仅对副本做 28 条停用配置与一条审计回执的事务。检查其余所有表内容和 schema、数据库完整性及 FK；重放新增 0；关闭连接、完成 WAL checkpoint、无 sidecar；校验原库全字节及实例仍不变，只输出新 `core.db.candidate` 的 SHA、路径与权限/身份。**不替换 core.db，不启动容器。** 失败自动清理本次私有候选目录。重复请求若已经安装且旧配置只被改名，回报已安装、新增 0，保留当前名称；不会生成另一份候选。

```sh
python3 rehearse.py "$@" --mode cold-preview > "$PRIVATE_DIR/cold-preview.json"
# 从已独审且与用户批准范围精确匹配的 cold-preview 取 ticket。
# 核对完整 snapshot SHA、scopeDigest、recordsDigest、selectionDigest 与版本/身份，
# 不接受上线前在线预演的旧 ticket。得到本次明确的冷安装范围确认后：
python3 rehearse.py "$@" --mode cold-build --approval "$APPROVED_COLD_TICKET" \
  > "$PRIVATE_DIR/cold-built.json"
```

若 Docker 未能真正退出、仍有 sidecar、目录不是本机受限挂载、来源数据或原库身份发生改变，停止。不得为通过门禁而删除 WAL 或提高权限。冷备仍需保留，其中 session bytes 的 base64/当前 gotd Loader/key 结构可离线检查；这不代表远端 Telegram 账号、资源权限已核对。

## 操作者独立交接、安装与离线回退

以下是**独立的、另行授权的操作流程**，不能由上述生成器自动执行。本次开发仅在临时 mock SQLite 上演练以下替换和回退，没有停生产容器或改动生产库。

1. 审查原始冷构建报告、候选 SHA 和精确 scope；独立固定该原始 JSON 文件 SHA。保留完整原始报告，不通过会丢失 64-bit 文件标识精度的 JS 解析/再序列化转存。
2. 运行只读验证器（无需登录 115/TG）：

```sh
python3 verify_install.py --report "$PRIVATE_DIR/cold-built.json" \
  --report-sha "$REVIEWED_REPORT_SHA" --ticket "$APPROVED_COLD_TICKET" \
  --scope-digest "$REVIEWED_SCOPE" --selection-digest "$REVIEWED_SELECTION"
```

该命令再次验证实际停止的 Docker 容器及其 /data 挂载、权限、原库/候选的完整 SHA 与 inode 等证据、报告摘要及 28 项数量、关键信息和 scope。拒绝同目录的其它数据库、旧候选、符号链接/硬链接、候选被修改和目标被替换（即使字节相同）。

3. **明确审批的安装时刻**：使整个过程中容器持续退出、无其它写者，不同操作者不能并行执行。先用只写独占（O_EXCL）、0600 权限把经核对的原 core.db 独立复制到本次 0700 staging 目录中的 `rollback.core.db`，不使用硬链接；保持原 uid/gid，fsync 文件，验证回退副本 SHA 等于原 SHA。此后在同一操作进程中再次调用 `verify_ready(...)`（上面命令的同一检验函数）核对未改变的原库与候选；仅在成功时使用同文件系统的 **原子 os.replace(candidate, core.db)**，fsync 源/目标目录，并读回核对其 SHA、文件身份及无 sidecar。禁止 `cp`/导入 SQL 覆盖生产库，也不要自动启动容器。替换原件前必须有独立回退副本。
4. **离线回退**：只允许服务尚未启动、同一容器仍退出、已安装文件 SHA/身份等于候选报告且回退副本 SHA 等于安装前原 SHA 的情况下，把回退副本原子 replace 回 core.db 并 fsync、读回核验；不允许回灌到已经产生新业务数据的库。上线后的异常采用现有发布回退/数据核对流程，不能直接用旧数据库覆盖。回退后 inode 可能不同，旧的 cold ticket 不再有效。
5. 在通过上述门禁并取得更新/启动授权后，用正式版本启动；通过实机逐页确认停用列表，核对 28 项、不产生新的源同步或计划执行，当前配置 revision、会话、原生目录、持有记录与其他相关数据保持。运行时本来已有的作业不归因于旧停用条目。

`TestColdBuildAndOperatorRollback`、`TestColdReplayPreservesRenamedItem` 以及 Python `test_verify_install` 覆盖真实临时 SQLite 文件的构建、同文件系统原子替换及离线回退、错误 scope、错误实例、过期快照、硬链接和改名后重放。冷候选工具自身从不执行上述交换步骤。

## 配置中心

独立 app_config 命名空间保存“旧版停用”配置和回执，与正常业务源严格隔离。频道、来源、维护和扫描页按分类显示旧版条目，名称可修改（鉴权、CSRF、行版本校验），原始名称和来源身份保留。原生配置为空时不再与旧列表同时显示“暂无”。旧条目没有启用、连接测试或执行按钮；原计划的 cron 与 Asia/Shanghai、原扫描间隔原样显示，绝不转换成语义不同的 Go 计划。

未来只有用户明确要求启用某项时，另行核验 TG 账号/频道、RSS 私有连接或计划语义，将已确认记录迁入实际原生配置。不能把历史启用标志恢复为当前开关。旧备份保留至凭据恢复或另行授权清理。

飞牛部分卷可能把新文件请求的 0600 变成 0700。离线工具仅在自己的 0700 私有临时目录内、用 O_EXCL 新建且尚未写入的单链接文件描述符上收紧到 0600，再复核，之后才拷贝内容。现存数据库、父目录 ACL、既有范围或凭证不满足条件时仍拒绝。单独获授权安装时，回滚副本也须在拷入任何字节前对刚独占新建的描述符执行 `rollback_copy.normalize_new_private(fd)`；不要对已有文件调用。
