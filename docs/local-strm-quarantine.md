# 单个未登记 STRM 的本地隔离与撤销

“计划与维护 → STRM 孤儿清单”始终可读。**未登记不等于应删除**。旧的 paths-only 删除接口仍不执行。新功能没有永久删除、批量确认、自动过期清理、云端调用或播放器探测。

## 允许范围

- 默认不开放移入。只有部署方独立确认**同一挂载始终只有这一专用服务账号写入**，才可以显式配置进程环境 `AUTOMEDIA_STRM_DEDICATED_WRITER=v1:<数字 UID>:<st_dev>:<st_ino>:<绝对规范媒体根>`。此项不是网页业务配置；验证不应通过放宽权限来“通过”。非 root 专用账号、唯一根绑定、根 0700、普通单链接文件、受控父目录必须成立。应用不会改 owner/ACL/权限或创建共享。
- **SMB 共享可写、其他服务或容器用同一 UID、旧版生产者未停、另一条可写挂载别名、专属条件不明时，不能设置此声明。** 文件模式、flock 和数据库锁均不能单独证明不存在其他写者。Linux 支持本地 ext4/Btrfs/XFS/tmpfs 并拒绝扩展访问/默认 ACL；macOS 仅本机 APFS 且无扩展 ACL。容器 overlay、远程卷及无法辨认的文件系统保留只读。若非特权环境不允许探测元数据，失败关闭。不以本机测试推断 NAS 卷能力。
- 仅处理新鲜完整扫描中出现、具备扫描 inode 记录且当前一致的独立普通 STRM；需被当前登录人逐项选定。票据锁定 scanId、绑定版本、根/父链/文件 dev+inode、路径、长度、mtime、SHA-256；读入最多 16 KiB 的单行 HTTP(S) 指针做本地检查，URL 不写回执。历史空绑定等不明确情况拒绝。旧扫描需重新盘点才有文件身份记录。
- 全部状态的资产、永久交付回执及其别名/共享 inode 均保护。未定位的历史集数保护不按文件名猜；仅在**另一条**仍存在且唯一的有效交付资产（账号、订单、转存、作品/集数相符）字节完全相同、独立 inode、作品不含受保护历史时，准许隔离未登记副本；正式指针不动。无未定位历史时，真正独立未登记文件不必具备其他副本。相关未决/在途任务不能用当前收纳行为绕过。
- 本地正常交付和清理在相同根 inode 上分别持有共享和排他租约；还需前后复核证据、数据库 CAS 与路径预约。POSIX 没有“仅当源名仍是某 inode 时移走”的通用原语，**不声称 no-replace 或 lstat 能取代源目录排他**。

## 操作、结果、意外中断

1. 选一个文件 → 预览 → **确认移入隔离区**。已过期或文件、挂载、受保护记录变化时不能套用旧确认。
2. 仅移动到同卷私有 `.automedia-strm-hold/<操作ID>`，不沿用媒体扩展名，盘点跳过隔离区。隔离文件无自动真删。成功需要同卷原子 no-replace、原位空、目标字节和 inode 匹配、目录 fsync 和本地回执。
3. 隔离记录 → **恢复原位** → 确认。再次核验根和隔离文件、查证原位空闲，另发绑定登录会话的一次性票据；原位被占用时两者都保留。确认和同一回执重复查询都不重复移动文件。
4. 宕机或 I/O 不确定时显示「结果待核对」而非成功。**核对本地结果**只查原、隔离位置并同步目录：不重放 rename。双有、双无、换根、证据不同、落盘失败仍待核实；只有确认前后真实事实才更新回执。未知操作期间不删除备份，不为通过验收重建目录。审计记录只含本地对象身份、摘要和状态，不保存播放 URL，未调用远端。

单文件真实 filesystem + SQLite + HTTP 测试见 `internal/api/strm_quarantine*_test.go`；UI 测试见 `WebFrontend/src/test/strm-quarantine.test.tsx`。验证使用合成文件，不等于 NAS 已开放。

### Console credential changes and recovery

Quarantine records belong to the existing single console account slot, not its
editable login name. Account/password changes still invalidate all prior login
cookies and CSRF tokens. A held or uncertain operation remains discoverable after
the same administrator signs in again; restoring it requires a new restore
preview and one-time ticket tied to that new session. An unconfirmed isolation
preview from an older session is never reusable, and an already-admitted rename
can only be reconciled by its observed two filesystem entries.

The additive database migration preserves original actor names and receipts,
and binds structurally intact legacy operation records to the existing singleton
console authority. A malformed or missing original authorization binding is not
claimed. New state transitions separately record the authenticated actor that
admitted or reconciled that transition, without rewriting earlier audit facts.
Player credentials and development authentication bypasses have no such owner.
