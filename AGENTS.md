# 项目协作

- GitHub `main` 是共享基线。每台设备使用独立的 `codex/` 功能分支，通过 PR 合并；提交前拉取，禁止强推共享分支。
- 两台设备通过草稿 PR 交接，记录改动范围、本地验证结果和待查项。GitHub Actions 会按改动范围检查草稿和普通 PR。开发期间也可在工作区运行 `make check-backend`、`make check-frontend` 或相关浏览器用例，跨端改动运行 `make check`。
- 开始工作先检查 Git 状态。已有修改须提交到远端分支保全，不能覆盖、重置或混入无关改动。
- 验证完成后提交并推送当前工作分支。源码、配置模板、锁文件和开发规范通过 Git 同步；密钥、数据库、依赖、缓存不提交。
- 开发工作区和临时材料放在项目内。额外工作区使用 `.worktrees/`，临时材料使用 `.tmp/`，任务完成后清理。

## 开发

- Python、Node 版本分别以 `.python-version`、`.nvmrc` 为准。依赖由 `requirements-dev.txt` 和 `WebFrontend/package-lock.json` 重建，不复制其他设备的虚拟环境。
- `make setup` 初始化；`make check` 执行现有完整门禁；`make e2e` 执行浏览器回归。具体命令见 README。
- 页面和后端用户提示遵循 `WebFrontend/AGENTS.md`，状态名称与 `src/uiLabels.ts` 对齐。

## 业务边界

- 保留单 Pipeline worker、唯一 RuntimeScheduler 和 JobCenter 现有并发限制。调度器只判断到期并入队。
- 所有 115 请求经过 `Pan115RequestCoordinator`；模糊响应不能当作失败无副作用，不得重复提交未确认的外部操作。
- 请求、作业和文件线程各自拥有数据库连接；跨仓储原子事实使用同一连接、同一事务。已应用迁移不能修改。
- STRM/NFO 写删通过 `LocalMediaWrites` 和本地修改协调层。保留目录绑定、冻结上下文、签名、播放器 ID、交付凭据和历史。
- API 契约变化后运行 `make contracts`，保持缺省与 null 的区别。契约导出不能启动服务或读取生产凭据。

## 发布

- 日常推送只做 CI。正式发版递增版本，并在提交或 PR 标题中包含 `[release]`；兼容 `Release v...` 提交。
- 正式版走 GitHub Actions。Beta 使用专用发布机运行 `tools/publish_beta.sh`，本地通过检查及整套恢复验收后更新私有包 `ghcr.io/loochenx/automedia` 的 `release-beta`。
- 发布必须通过 CI、镜像和恢复门禁。NAS 镜像由飞牛升级，兼容应用代码默认由用户在网页手动升级，未经本次任务授权不操作生产。
- 三个常驻服务、现有 bridge 和数据卷保持既有边界。禁止全局 prune、卷清理、`down -v` 或旧数据库回灌。

架构见 `docs/architecture.md`，运维见 `docs/operations.md`，更新与恢复见 `docs/system-updates.md`、`docs/nas-release-recovery.md`。
