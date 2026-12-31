# 配置中心读写约定

`GET /api/v1/settings` 的 `revision` 是保存版本；`effectiveRevision` 是当前进程启动时传给执行器的版本。二者不同时，先看 `restartRequiredKeys`，不要以版本不相等笼统提示所有设置失效。字段中的 `restartRequired` 是该字段的生效方式；`supported:false` 表示没有运行端消费者，历史值只读，返回 editable:false；写入或清除该键均拒绝整笔请求，不返回“已启用”。`fields[key].state` 区分未设置、已保存、已清除。私密项只给配置状态，不返回原文或可回传的掩码。请求不能在失败或字段缺省后套用默认值并顺手保存。

保存使用 `PATCH /api/v1/settings`，只提交改过的键；示例：`{"expectedRevision":2,"changes":{"tempDir":"/MediaTemp2"}}`。显式清除传 JSON null；未填写密码不传这个键。旧前端无版本写入返回 428，刷新页面后用新版编辑；冲突返回 409，不能自动覆盖。保存不会重连第三方、发送通知、扫描或调整历史文件。未获支持的检查不返回“成功”。

## 导出和导入

- `GET /api/v1/settings/export`：返回 `{"format":"automedia.settings.v1","settings":{...}}`；以当前 GET 的 `portableKeys` 为准，只导出确实保存的可迁移非敏感标量。支持的目录、缓冲区容量、TMDB 代理开关可迁移。地址仅允许内置公开 TMDB 基址与相对播放路径；自托管地址一律留在本机。可选 omissions 只列未导出字段的名称、配置状态和原因，不含值。凭据、私有端点、账号绑定、频道、计划、清除标记和默认值均不随文件迁移。这不是账号或全库备份。
- 预览 `POST /api/v1/settings/import/preview`。发送 `expectedRevision` 和原始 `manifestText`（保留重复键检测），或已经安全构造的 `manifest` 对象。可传 `selectedKeys` 精确选取键；文件缺少的字段不会重置。非法、不受支持或私密内容拒绝整份文件，即使未选中该键。成功返回变更前后值、短时预览 ID 及过期时间。自托管旧地址等不可迁移值以 before:null、beforeRedacted:true 标记已隐藏，不代表未设置。预览不写数据库。
- 确认 `POST /api/v1/settings/import/apply`，只接受 `{"previewId":"…","confirm":true}`。限定同一登录会话及准确目标版本；字段更新与成功回执同一事务提交，相同预览重复点击不会重复写。尚未使用的预览在服务重启或十分钟后失效（410），重新预览即可。期间被其他人改过返回 409。此接口不读取老数据库、不启动计划、不将 Telegram 或网盘会话迁到新账户。

Telegram 应用凭据与 Telegram 登录会话是两件事。存在旧会话时，改动 API ID/Hash 返回 409，须用户主动退出旧会话；保存配置不注销。凭据已保存但尚未重启时不能按旧凭据开始新登录；即使旧进程的回调迟到，也不能写入不匹配的会话。机器人连通性测试未实现，接口返回 501，而不是“测试成功”。

115 账号由部署管理。账号标识、Cookie、客户端标识及登录方式在通用配置接口中只读（editable:false）。即使同时提供新账号和新 Cookie，也不能据此确认账号归属或改变既有任务使用的身份。
