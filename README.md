# MediaAuto

自托管媒体订阅与资产交付服务。FastAPI、SQLite WAL、React 19、Docker 单实例运行。

TMDB 订阅 → 本地库存核对 → PanSou / Telegram 资源 → 115 转存预留与确认 → 文件整理 → STRM 原子交付 → 视频大小维护与播放端独立识别。o

媒体目录和已签名资产是库存依据；交付凭据是任务完成依据。播放端识别单独重试。

## 部署

当前 NAS 使用一个 `mediaauto` Compose 项目，包含 MediaAuto、Drivemby Agent、大小中继和 PanSou，沿用现有 `bridge`。需要支持 `env_file.format: raw` 的 Docker Compose v2。根目录 `docker-compose.yml` 是不含密钥的运行模板，与 `deploy/mediaauto-runtime.compose.yml` 保持一致。

运行前需具备原外部卷、媒体目录、已验收的固定镜像和私有 `.env`；输入示例见 [runtime.env.example](deploy/runtime.env.example)。已有 NAS 的普通代码发布使用：

```sh
NAS_RECOVERY_IMAGE=sha256:经验证的兼容暂停镜像 ./tools/deploy-nas.sh
```

管理入口 `http://192.168.0.4:1158`，Agent/播放入口 `http://192.168.0.4:8097`，外网入口 `https://drivemby.fn.250410.xyz`；保留 `11580/redirect` 兼容签名 STRM。
媒体挂载为 `/vol1/1000/Media:/media`，主数据位于 `/vol1/1000/Docker/mediaauto/data`；MediaAuto 用户为 `1000:1001`。
HTTPS 代理部署请设置 `MEDIAAUTO_COOKIE_SECURE=true`。

在配置中心连接 115、TMDB、PanSou 和需要的 Telegram 服务，选择云端临时目录与媒体目录。进入「本地资产」登记并扫描已挂载的媒体目录，再按[运行配置](docs/operations.md)启用库存和全范围交付。

MediaAuto 原生播放监听接管 `8097`，由私有 Agent 校验文件令牌后验证 STRM 签名并解析直链。Agent 只读访问媒体，大小中继保留真实视频大小和 ACK；Agent 使用官方镜像，自定义网络适配放在大小中继中。配置与权限边界见[运行配置](docs/operations.md)，本批验收与恢复入口见[原拓扑迁移记录](docs/four-container-runtime.md)。

## 系统更新

管理 → 系统更新可一键更新 MediaAuto、大小中继、更新控制器的兼容套件，并检查全部五个组件版本。Agent 和 PanSou 使用官方 latest 并默认每天自动更新；新增的独立更新控制器负责跨主服务重启完成验证，常驻服务中只有该控制器持有 Docker 权限；自身更新由同权限的临时执行器完成，结束后删除。原有四个业务服务及 bridge 保持不变，详情见[系统更新](docs/system-updates.md)。

## Rex 订阅

Rex 自建订阅服务填写 MediaAuto 管理地址，例如 `http://192.168.0.4:1158`，用户名 `luochen`，密码为管理员密码。配置中心「播放器订阅」可启用接口及取消权限。

播放器显示所有启用且未归档的订阅。允许取消后，Rex 的取消同步停止订阅和未执行任务；已交付文件和历史凭据保留。订阅外部 ID 在恢复订阅后保持稳定。

## 开发与检查

Python 3.12、Node.js 22。安装后端和前端依赖：

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
npm --prefix WebFrontend ci
./tools/check.sh
npm --prefix WebFrontend run test:e2e
```

`check.sh` 包含 Shell、Ruff、Mypy、Pytest、API 契约、Vitest、构建和 Compose 校验；支持 `backend`、`frontend`、`compose` 分段。

修改任务、作业、订阅或库存响应后更新规范模型并重新生成：

```sh
.venv/bin/python tools/export_api_contracts.py
npm --prefix WebFrontend run contracts:generate
```

导出仅装配路由，不启动服务、不读取生产数据或凭据。前端使用生成类型，继续复用统一请求、查询缓存和作业跟踪。

[业务与技术架构](docs/architecture.md) · [运行与配置](docs/operations.md) · [发布与恢复](docs/nas-release-recovery.md)
