# v7 发布、飞牛升级与恢复

| 目标 | 入口 | 结果 |
| --- | --- | --- |
| 日常开发和合并 | `make check`、PR | 测试和隔离镜像验收，无镜像推送 |
| 正式发版 | 已验证主线提交上的 `v7.x.y` 标签 | 双架构版本镜像、GitHub Release、稳定标签 |
| 预发布 | `v7.x.y-rc.N`，也支持 alpha 和 beta | 版本镜像和预发布附件，稳定标签保持原值 |
| 已安装 v7 的飞牛 | 在原项目更新 AutoMedia 镜像 | 保留原数据、挂载、网络、Agent 和 PanSou |
| 从 v6 首次迁移 | [首次切流手册](v7-cutover-runbook.md) | 单独安排备份和迁移窗口 |

## 飞牛日常更新

1. 在「系统 → 更新」核对运行版本，打开「查看镜像版本」挑选目标正式版。运行版本来自当前进程。网页不操作 Docker，也不判断仓库是否有新版。旧版客户端发起安装、检查或策略写入时，v7 返回 409 并提示在飞牛操作。
2. 在任务中心确认没有在途写入或结果不明的转存。保存当前镜像摘要、原 Compose、私有环境及挂载清单。在维护窗口完成一致性备份，覆盖两个 SQLite 库、签名密钥和配置。不要复制正在写入的单个数据库文件。
3. 在飞牛原项目 `automedia` 内拉取已验证的 `docker.io/loochenx/automedia:v7.x.y`，也可用 Release 中的 `@sha256:…` 固定摘要。仅重建主服务。保留原 bridge、端口、Agent 与 PanSou，禁止用单服务模板覆盖整个项目。
4. 核对 `/vol1/1000/Docker/automedia/data → /data`、`/vol1/1000/Media → /media` 和 115 的 `/Media`。保留原 `strm-sign.key`、播放器身份、库绑定和原有目录名。
5. 在可访问 NAS 的工作机运行以下只读检查。填入实际地址和目标版本，检查需要 Bash、curl 和 jq。

```sh
make verify-nas EXPECTED_VERSION=v7.x.y \
  AUTOMEDIA_URL=http://NAS地址:1158 \
  AUTOMEDIA_REDIRECT_URL=http://NAS地址:11580
```

命令核对 `/readyz` 的 Go 运行版本及双库就绪状态、主端口 `/healthz`、首页和重定向端口 `/healthz`。不会登录、播放、转存或改动服务。另核对订阅、库存、任务回执和三个服务状态。需要验证真实播放时使用已获授权的样本。

**失败时** 暂停后续写入，保留现场、日志及新旧摘要。先核对挂载、端口、凭据及迁移兼容性。确认旧版可读当前数据库后才在原项目切回上个已验证的镜像摘要，再执行同一组检查。兼容性未知时停止切换，保留当前数据库。禁止回灌旧库、清卷、全局 prune 或重复首次切流。

## 发布维护

- 提交或 PR 标题保留 `[release]` 标记。获得本次发布授权后，确保主线 CI 和恢复验收通过。递增版本，给目标提交创建并推送唯一标签。版本直接注入 Go 进程和 OCI 标签，本地构建默认 `dev`。
- [v7 Release](../.github/workflows/v7-release.yml) 也支持手动运行，所选引用必须与已有标签指向同一提交，并位于 `origin/main` 历史中。旧正式标签不能覆盖较新的稳定版本。用 `make check-release` 离线验证拦截规则。
- 配置仓库密钥 `DOCKERHUB_TOKEN`，允许发布任务写入 Packages 与 Releases。Go 和前端并行验证。CI 和正式发布都使用[同一镜像检查](../.github/actions/v7-image/action.yml)。导出 amd64、arm64 的服务与迁移工具，检查架构和校验和，将 amd64 附件与容器内文件逐字节比对。在隔离环境测试启动、重启与数据库复用。
- 两个仓库的版本标签都要与推送摘要吻合并包含两个架构。GitHub Release 提供四份二进制、`SHA256SUMS.txt` 及镜像摘要。仅正式版在附件发布后更新 `v7`、`v7-latest` 和 `latest`。Docker Hub、GHCR 和 GitHub 分步写入，任何环节失败都先确认实际状态，禁止当成完整发布。
- 若 Release 已生成但移动标签失败，保留已验证的版本与附件。核对两个仓库的发布摘要、最新正式标签和差异，仅修复缺少的别名。不要重打发布标签、覆盖附件或对 NAS 自动切换版本。

## 新装与本地构建

[单服务 Compose](../docker-compose.v7.yml) 只拉取镜像。新装先创建媒体目录，在私有 `.env` 中设置 `AUTOMEDIA_ADMIN_PASSWORD` 和 `AUTOMEDIA_MEDIA_ROOT`。建议用 `AUTOMEDIA_IMAGE` 指定已验证的版本或摘要，默认跟随 `v7`。缺少管理员密码时模板校验会失败。

```sh
docker compose -f docker-compose.v7.yml pull automedia
docker compose -f docker-compose.v7.yml up -d --no-deps automedia
```

本机开发用 `make docker-build` 生成 `automedia:v7-local`。在隔离目录中指定这一镜像并使用 `--pull never`，不要指向生产数据。离线审计 v6 旧库时，容器必须设置 `--entrypoint automedia-migrate` 并以只读方式挂载源库，默认保持 `--dry-run=true`。
