# 旧版配置：只读恢复预览

基线为 v6.8.0（82a8d2f0）的 app/config.py、services/settings.py、services/external_sources.py、services/external_feed.py、telegram_channel / external_source / automation_schedule / asset_scan_schedule 的旧结构，对照 v7.0.8（23555614）和新的 settings 注册表。不恢复旧 Python 程序、整库或生产凭据。本模块没有写入、启用、外部查询、调度或网络调用。

## 谁掌管数据

- 当前 DB 明确保存或清空的值优先（含 false、0）。已验证的部署值由注册表一次性导入，同样受保护。注册表跳过且仍未设置的项目按“无法判定”处理。虚拟默认值不是用户保存值。
- 同值跳过、冲突保留当前、未支持标记不兼容。两个端点地址相同不能证明认证凭据相同。旧字段缺失 / null / 空字符串不等于请求清空。启用通知和消息接入不跟着迁移执行。
- 仅承认双方都有明确定义的枚举。作业保留期 v6 支持 10/30/90/365/0 天、事件保留期支持 30/90/365/0 天；0 是永久。没有活跃消费者时不标成“可恢复”。不将 enabled 或 replace_higher 当成已知等价设置，不按旧值触发清理。
- 只看凭据是否存在，不读取凭据。v6 设置服务实际使用 pansou.api_token，而一次性切流脚本读取 pansou.token；两者都只是存在性证据。TG 频道信任分是 0–100，不等于获取／调度优先级。

## 只读调用

1. 上游先确认同一实例、同一离线冷备的数据文件和时间截点。对 checkpoint 后的 SQLite 主文件校验摘要；存在活动 WAL/journal、摘要不匹配或证据不完整均不可使用。禁止把正在写入的生产目录当作 immutable 打开。
2. ReadSource 接受调用者已验证摘要的只读 SQLite 事务、旧 config.json 字节、提取后的凭据存在性索引和三项摘要。它验证配置与索引摘要，数据库文件摘要由打开事务的上游负责。旧表缺失即失败，不会默认为空库。未知配置字段只记数量；不会选择 TG 运行状态、RSS 私有引用内容或 secret 读值。
3. 注册表已引导后，RegistryPreview(source, snapshot, witness) 是可信预览入口。witness 必须来自当前实例的已核对集合、删除痕迹、已存在 peer 和路径绑定；不能用浏览器表单代替。无法证明集合完整时应报错或标为待核查，不可把未取到的数据视为“未配置”。当前代码不猜测不存在的历史删除证据。返回的 Plan 仅含固定 key、只读决策、原启用状态、计数以及绑定摘要，没有原始地址、频道名或凭据。
4. ResolveRegistry 只在重新读取的源、目标、版本与选项仍匹配时返回内存中的 settings.Change 和 **不可运行的草稿**。同时检查单项以及整批选中值的约束。该函数不修改任何数据。后续写入功能应先备份，在事务内重新核对集合/删除痕迹与源不可变性，用 settings.ApplyTx(..., settings.SourceV6) 对注册表做 CAS；单独建草稿，不把它们塞给实时任务；不得对同一个预览重复执行。另行授权才能导入或启动任务。
5. CLI 仅为离线开发验证，读取归一化合成数据而非备份或实际账户。其票据与可信注册表预览不通用；不支持 --apply。示例：

```sh
go run ./cmd/automedia-config-preview < cmd/automedia-config-preview/testdata/synthetic-envelope.json
go test -race ./internal/configmigration ./cmd/automedia-config-preview
```

## 不自动启用的四类条目

| 旧记录 | 支持保留的内容 | 必须另行处理 |
| --- | --- | --- |
| Telegram 频道 | 旧 UUID、peer、标题、用户名、类型、分类、信任分 | 与当前账号重新绑定；不复制 owner、access hash、游标、登录会话和运行状态 |
| RSS/Torznab | 旧 UUID、名称、类型 | v6 库里展示地址只有 scheme + host，私有引用指向完整 URL/token/enclosurePath 组合，不是 token；不把展示地址用作源地址。不能排除同源已有另一条记录则待核查 |
| 维护计划 | 已知操作、精确兼容的 cron 和相同时区，仅草稿 | 有旧 next_run_at 也不导入；不能证明行为等价时保留待核查 |
| 本地目录扫描 | 经核实的同一 root ID、兼容 900 秒间隔，仅草稿 | 原目录未绑定先核对；不扫描，不导入旧 next_scan_at |

测试中的 19 个频道、5 个源、3 个计划、1 个扫描为合成输入，不是这次读取了 28 条生产记录的证明。
