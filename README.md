# AutoMedia

自托管媒体订阅与资产交付服务：FastAPI、SQLite WAL、React、Docker。

TMDB 订阅 → 库存核对 → 资源匹配 → 115 转存 → 整理与 STRM 交付 → 播放器识别。

## 开发

安装 Python 3.12、Node.js 22、Git 和 Make；Windows 使用 WSL。版本分别记录在 `.python-version`、`.nvmrc`。

```sh
git clone https://github.com/loochenx/AutoMedia.git
cd AutoMedia
make setup
```

私有仓库需先配置 GitHub 登录。`make setup` 按锁文件重建本机依赖，并为当前仓库设置快进拉取。请勿复制其他设备的 `.venv` 或 `node_modules`。

分别在两个终端启动：

```sh
export AUTOMEDIA_ADMIN_USERNAME='automedia'
export AUTOMEDIA_ADMIN_PASSWORD='替换为至少十二个字符的本机开发密码'
make backend
```

```sh
make frontend
```

本地后端使用 `data/dev`，默认关闭后台 worker；需要执行本机作业时显式设置 `AUTOMEDIA_DISABLE_WORKER=false`。

```sh
make check       # 后端、前端、契约和 Compose
make browsers    # 首次运行浏览器测试时安装
make e2e         # 浏览器回归
make contracts   # 修改响应模型后更新类型
make clean       # 清理缓存与构建产物，保留依赖和数据
```

## 多设备协作

每台设备独立 clone，同一时间使用不同功能分支。开始工作先同步：

```sh
git switch main
git pull --ff-only
git switch -c codex/设备名-任务名
```

完成修改并验证后：

```sh
git add <本次修改的文件>
git commit -m '描述变更'
git push -u origin HEAD
```

通过 PR 合入 `main`。切换设备前先提交并推送，另一台设备 `git fetch` 后检出对应分支；不要通过网盘同步整个工作目录，也不要强推共享分支。

GitHub 同步源码、文档、配置模板、依赖锁文件和开发规范。数据库、密钥、账号会话、依赖目录和缓存由各设备独立维护。

未完成的剧集身份执行保存在 `codex/episode-identity-execution`；归档分支保留历史工作区，不作为开发基线。

## 发布与部署

草稿 PR 就绪后才运行 CI。普通 PR 和 main 推送按改动选择检查。后端改动检查 Python 与镜像，前端源码改动保留跨端契约检查。只修改浏览器用例时按文件运行所有适用浏览器，修改共享夹具时运行整套浏览器测试。 CI 使用本次构建的主镜像验证进程恢复与中继镜像。

同仓库 PR 合入 main 后，CI 核对成功运行的测试合并提交。基线、PR 提交和文件树均一致时复用通过记录，可在运行摘要查看原始结果。工作流变更和正式发布会重新验证。可在 Actions 的 CI 页面手动运行完整检查。

正式发版先统一递增 `app/version.py`、`pyproject.toml`、前端包及锁文件中的版本，再更新契约；提交或 PR 标题包含 `[release]`，也兼容 `Release v...` 提交。完整 CI 与镜像恢复验收通过后才更新发布指针。

私有镜像包为 `ghcr.io/loochenx/automedia`。正式版使用 GitHub Actions 发布，Beta 在独立发布机本地验收并推送，默认订阅正式版。发布与首次切换步骤见[系统更新](docs/system-updates.md#正式版与-beta)。

NAS 常驻 AutoMedia、Drivemby Agent、大小中继和 PanSou。沿用原 bridge、端口和数据卷。飞牛负责镜像更新；管理页可热更新网页，或等待作业完成后重启单个业务进程。五容器安装先升级到 v4.0.41，再按[切换步骤](docs/system-updates.md#从五容器切换)迁移。

[架构](docs/architecture.md) · [运维](docs/operations.md) · [更新](docs/system-updates.md) · [恢复](docs/nas-release-recovery.md) · [剧集身份计划](docs/episode-identity-implementation.md)
