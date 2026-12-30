# 飞牛升级：把业务配置留在 /data

这是 v7.1 的部署核对单，不是让已有用户重建 Compose。配置中心保存到已经挂载的 `/data/core.db` 的 `app_config` 表；导出的 JSON 用于人工阅读和选择性导入，不是第二份配置、更不是完整备份。

## 什么留在哪儿

| 位置 | 内容 | 重建容器前要确认 |
|---|---|---|
| NAS 部署文件（Compose / 私有部署环境） | 精确镜像、端口映射、容器监听、时区、宿主数据与媒体卷、容器内路径、签名密钥位置、认证和影子模式开关、必要的网络绕行设置 | 不改变现有用户、域名、端口、身份、目录、网络及其他服务。保留原签名密钥和 Cookie 的 HTTPS 策略。 |
| NAS 持久应用数据库 | 云盘业务目录、STRM/Emby 路径映射、TMDB、PanSou、应用代理、日志缓冲区和其他已识别业务设置 | 登录后看字段“来源、是否已设置、是否需重启”，不读出令牌或 Cookie。保存版本不等于本次进程采用的版本。 |
| 原有专用存储 | 管理员账号/登录会话、TG 登录会话、频道、订阅、计划、运行与媒体记录 | 不从可读 JSON 重建，不合并到设置表，不因“导入成功”就宣布这些状态已恢复。 |

可读配置导出不含密码、令牌、完整账号绑定、内部服务地址或会话。115 的账号凭据并非通用配置中心的可编辑项。更换同一个逻辑盘名下的 Cookie 也不代表远端仍是原账号。

## 最小 Compose 形状（通过验收后）

以下片段展示**主服务的字段归属**，不是现有三服务项目的覆盖文件。保留原 Agent、PanSou、网络、健康检查、资源限制和原绑定地址；不把旧 `.env` 整份用作容器的 `env_file`。若为 Compose 加多份覆盖文件，必须核对最终是否仍继承旧 `env_file`；不要打印包含凭据的渲染结果。占位符均不是生产配置。

```yaml
services:
  automedia:
    image: "${AUTOMEDIA_IMAGE:?set verified image digest}"
    restart: unless-stopped
    stop_grace_period: 30s
    ports:
      - "${BIND_IP:?set existing bind address}:${WEB_PORT:?set existing port}:1158"
      - "${BIND_IP:?set existing bind address}:${REDIRECT_PORT:?set existing port}:11580"
    environment:
      TZ: "${TZ:-Asia/Shanghai}"
      AUTOMEDIA_ADDR: ":1158"
      AUTOMEDIA_REDIRECT_ADDR: ":11580"
      AUTOMEDIA_DATA_DIR: /data
      AUTOMEDIA_STRM_KEY_PATH: /data/strm-sign.key
      AUTOMEDIA_ADMIN_USERNAME: "${AUTOMEDIA_ADMIN_USERNAME:?keep existing bootstrap user}"
      AUTOMEDIA_ADMIN_PASSWORD: "${AUTOMEDIA_ADMIN_PASSWORD:?keep existing private credential}"
      AUTOMEDIA_AUTH_DISABLED: "false"
      AUTOMEDIA_COOKIE_SECURE: "${AUTOMEDIA_COOKIE_SECURE:?keep current TLS policy}"
      AUTOMEDIA_SHADOW_MODE: "${AUTOMEDIA_SHADOW_MODE:?keep current guard explicit}"
    volumes:
      - type: bind
        source: "${DATA_HOST:?existing persistent data directory}"
        target: /data
        bind: {create_host_path: false}
      - type: bind
        source: "${MEDIA_HOST:?existing media directory}"
        target: /media
        bind: {create_host_path: false}
```

对应的部署 `.env` 键名示意（不填实际私密值、不进 Git）。镜像提供静态文件路径和版本标识；如现网非默认挂载、另有只读密钥卷、局域网网段、独立端口绑定、NO_PROXY 或保守开关，保留原值。不要复制一份新空库、也不要把根路径改为示例的 `/media`。

```dotenv
AUTOMEDIA_IMAGE=
BIND_IP=
WEB_PORT=
REDIRECT_PORT=
DATA_HOST=
MEDIA_HOST=
AUTOMEDIA_ADMIN_USERNAME=
AUTOMEDIA_ADMIN_PASSWORD=
AUTOMEDIA_COOKIE_SECURE=
AUTOMEDIA_SHADOW_MODE=
```

尚未在控制台主动改过账号时，原部署用户名和密码仍是登录凭据；换掉它们可能让原有“记住登录”会话失效。不要清空管理员密码、改为公共示例值、启动临时无认证控制台，或删除原会话来验证本次迁移。

单服务模板 `docker-compose.v7.yml` **不再将整份 .env 注入进程**；.env 仅作已声明的部署参数插值。镜像不再预设业务目录。全新数据卷即使展示默认目录，也不把它们登记为用户配置。

已有部署先保留原项目、原私有环境文件和完整卷，**不要直接用新模板取代原部署**。若隔离副本需复现明确的旧环境，在第一次启动**前**设置 `AUTOMEDIA_LEGACY_ENV_FILE` 指向经核对的最小私有文件，使用 `-f docker-compose.v7.yml -f docker-compose.v7.legacy-env.yml` 两个文件组合；不要将账户凭据复制到仓库。经确认原有用户名、Cookie 安全策略、网络绕行及手工保护开关仍有效后，再按下面门禁移除该覆盖文件。未提供的旧变量不会在日后自动补读。已完成首次引导的库不能通过第二次挂载 .env 改写，需在配置中心处理。

## 移除业务环境变量前的门禁

1. **先比挂载，不改目录。** 核对原容器 `/data`、媒体根、签名密钥的准确宿主机绑定；保持容器内媒体路径和 Emby 看到的映射。不接受不存在的宿主目录由 Docker 自动创建。云端的临时/正式/回收根互不重叠，并非三个 NAS 挂载要求。
2. **做可还原备份。** 保留原镜像摘要、Compose、受保护的私有部署环境，按一致性备份流程保存数据、密钥、会话和运行状态；不要在写入时只复制 `core.db`、忽略 WAL。进隔离副本实测恢复，原 DB 不与新旧两个实例同时写。数据卷、密钥、备份及 `.env` 仅限服务账号和获授权管理员；另核已有数据库、WAL/SHM、NAS ACL 与快照，建了新文件 0600 不会追溯旧目录。
3. **区分历史来源。** 在隔离副本先预演旧版配置恢复，列“已存在、可安全补入、冲突、不支持、需重新授权”的字段和数量。原部署 `.env`、Compose 显式值与镜像自带的 ENV 不是一回事；v7.0.x 旧模板和旧镜像自带 `/Media`、`/MediaTemp`、`/MediaRecycle`、`/media`。若旧 Python 记录是其他值而镜像默认值已经补成“已保存”，不要自动覆盖或假报恢复，先裁定差异。不凭共用账号名或目录名转移私密数据。
4. **第一次启动保留原部署输入。** 引导时仅补真正缺项。已有 DB 值、false、0 或“已清除”的字段不被环境覆盖；代理/目录别名冲突要处理，不删表或清空标记绕过。核对保存版本、启动生效版本、功能支持状态，检测项目**不**主动访问供应商、不播放、不扫描/转存、不改任何 STRM。
5. **在副本里把普通业务环境拿掉并冷启动。** 核对同一镜像、同一 `/data` 副本、同一容器路径；验证准备好的测试登录会话、目标目录/映射、STRM 和签名材料字节不变，已清除代理不复活，配置保存项不丢，前台/后台采用相同服务端点。比较脱敏状态与已有记录，不复制生产 Cookie 到不同来源。生产接受前保留旧私有输入并禁止新外部任务；恢复验证成功、按审批切换后才从**主服务**退掉冗余环境键，不删除其他服务需要的配置或可回退副本。
6. **停止条件与回退。** 空库、默认路径代替已确认旧路径、挂载改变、已记住登录失效、配置不能回读、115/TG 身份不明、STRM 变化，任一出现即停止，勿自动开启订阅/同步/转存。必要时按已演练步骤恢复一致的镜像、私有部署文件和数据快照；不能把旧程序直接连到被新版本改写过的数据库验证回退。

具体导入/导出字段和并发约束见 [配置接口约定](settings-api-v71.md)。
