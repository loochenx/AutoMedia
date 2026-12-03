# 发布与恢复

三容器版本使用飞牛管理镜像，日常切换流程见[系统更新](system-updates.md)。后端代码更新失败时，启动程序恢复先前的应用版本，并在同一数据库上验证业务进程和网页。

镜像切换后需要暂停业务时，在原飞牛项目中设置 `AUTOMEDIA_RUNTIME_IMAGE` 为本批 `hold` 摘要。使用已展平的项目时，将 AutoMedia 的镜像指定为**本次目标提交**的 `ghcr.io/loochenx/automedia:hold-<完整提交>`，保留项目中的原始数据、媒体目录、更新状态和启动命令，仅重建 AutoMedia。暂停镜像继承目标的数据库迁移，内置关闭 worker、暂停资产交付及播放器订阅写入的标志。核对 `/readyz`、最新交付凭据和播放器 ID，再使用经过验收的兼容正常镜像恢复。保留故障现场和当前数据库；备份用于隔离分析。

若迁移之前检测到旧控制器未完成的事务，在原五服务部署中使用原版本恢复。五容器批次的命令和控制文件格式见[对应的恢复说明](https://github.com/loochenx/AutoMedia/blob/111a27df625f93cebb099b180ff524e62ab97f8d/docs/nas-release-recovery.md)。

## 离线诊断

正常候选切换前可对 verify 生成的冷备执行固定工作量对照：

```sh
python3 tools/nas_refactor_cold.py --release-backup /vol1/1000/Docker/backups/automedia-本批次 \
  --old-image 当前基线镜像摘要 --candidate-image 本批正常候选镜像摘要 --media-root /vol1/1000/Media
```

工具按旧→新、新→旧顺序，从同一冷备创建四份独立数据副本并各自冷启动；每次以禁网、只读根文件系统、媒体只读和关闭 worker 的方式运行，只修改自己的私有数据副本。首轮保存应用首次请求，第二轮保存预热后工作量的 p95、CPU 和进程 RSS；不清理宿主页缓存，不声称冷磁盘；该测试关闭 worker，不能单独证明后台负载下的事件循环已改善。默认统计私有主服务与配置的伴随服务（Agent、中继、PanSou），只读取伴随服务进程计数；`--companion-services ''` 可仅测主服务。

证据保存在本批备份的 `cold-performance-*`，保留各副本、日志、源快照摘要和完整结果。工具只删除带本次所有权标签的测试容器，不使用或重写生产数据库，不删除卷。计数/密钥变化、协议错误、计数失效、重启或同一指标连续两对回退超过 5% 都不能通过。
