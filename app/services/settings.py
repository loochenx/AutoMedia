from pathlib import PurePosixPath
from typing import Any, Dict, Optional, Tuple

from app.config import (
    JOB_RETENTION_CHOICES,
    LOG_BUFFER_SIZE_CHOICES,
    ORGANIZE_DEDUPE_RULES,
    TASK_EVENT_RETENTION_CHOICES,
    AppConfig,
    CredentialStore,
    save_config_and_secrets,
)
from app.services.strm import is_loopback_base_url
from app.services.notify import valid_bot_token
from app.services.tmdb import TMDBClient
from app.application.pipeline_delivery_context import prepare_delivery_config
from app.application.inventory_policy import prepare_inventory_policy


CONFIG_FIELDS = {
    "redirectBaseURL",
    "tmdbAPIBaseURL",
    "tmdbUseProxy",
    "pansouAPIAddress",
    "monitoredTgChannels",
    "strReplaceRules",
    "httpProxy",
    "tempDir",
    "targetDir",
    "localMediaRoot",
    "enableTgNotify",
    "enableTgIntake",
    "resourcePrewarmScope",
    "organizeDedupeRule",
    "jobRetentionDays",
    "taskEventRetentionDays",
    "logBufferSize",
}


class SettingsApplicationService:
    """Validate and publish a complete settings snapshot transactionally."""

    def __init__(self, runtime: Any):
        self.runtime = runtime

    async def update(
        self, values: Dict[str, Any]
    ) -> Tuple[AppConfig, Optional[str]]:
        target, _ = self._prepare(values)
        warning = None
        new_tmdb = str(values.get("tmdbAPIKey") or "").strip()
        tmdb_proxy = target.httpProxy if target.tmdbUseProxy else None
        if new_tmdb and not await TMDBClient(new_tmdb, tmdb_proxy, target.tmdbAPIBaseURL).ping():
            warning = "TMDB 连接验证失败，配置已保存，请检查 Key 或代理"

        # Network validation may yield to another settings or credential writer.
        # Rebase this PATCH on the latest state; no await separates this final
        # merge, validation, atomic publication and runtime reload.
        target, secrets = self._prepare(values)
        save_config_and_secrets(target, secrets)
        self.runtime.reload_config()
        return target, warning

    def _prepare(self, values: Dict[str, Any]) -> Tuple[AppConfig, Dict[str, str]]:
        if values.get("tgBotToken") and not valid_bot_token(values["tgBotToken"]):
            raise ValueError("Bot Token 格式无效")
        current = self.runtime.config
        config_values = current.to_dict()
        delivery = prepare_delivery_config(values.get("assetDelivery", getattr(current, "assetDelivery", None)))
        for field in CONFIG_FIELDS:
            if field in values:
                config_values[field] = values[field]
        for field in ("tempDir", "targetDir"):
            config_values[field] = self._normalize_cloud_path(
                config_values.get(field), field
            )
        self._validate_config(config_values)
        inventory = prepare_inventory_policy(getattr(self.runtime, "db_conn", None),
            values.get("inventory", current.inventory), config_values["localMediaRoot"])

        secrets = CredentialStore.load()
        self._merge_secret(
            secrets,
            "tmdb.api_key",
            values.get("tmdbAPIKey") if "tmdbAPIKey" in values else None,
            bool(values.get("clearTMDBAPIKey")),
        )
        self._merge_secret(
            secrets,
            "telegram.bot.token",
            values.get("tgBotToken") if "tgBotToken" in values else None,
            bool(values.get("clearTgBotToken")),
        )
        self._merge_secret(
            secrets,
            "pansou.api_token",
            values.get("pansouToken") if "pansouToken" in values else None,
            bool(values.get("clearPansouToken")),
        )

        if "tgChatId" in values:
            chat_id = str(values.get("tgChatId") or "").strip()
            if chat_id:
                secrets["telegram.bot.chat.default"] = chat_id
            else:
                secrets.pop("telegram.bot.chat.default", None)

        if values.get("clearTelegramAPICredentials"):
            secrets.pop("telegram.user.api_id", None)
            secrets.pop("telegram.user.api_hash", None)
        else:
            api_id = str(values.get("telegramAPIId") or "").strip()
            api_hash = str(values.get("telegramAPIHash") or "").strip()
            if api_id or api_hash:
                if not api_id.isdigit() or len(api_hash) < 20:
                    raise ValueError("Telegram API ID 或 API Hash 格式无效")
                secrets["telegram.user.api_id"] = api_id
                secrets["telegram.user.api_hash"] = api_hash

        target = AppConfig(
            redirectBaseURL=config_values["redirectBaseURL"],
            tmdbAPIBaseURL=config_values["tmdbAPIBaseURL"],
            tmdbUseProxy=bool(config_values["tmdbUseProxy"]),
            strReplaceRules=config_values["strReplaceRules"],
            pansouAPIAddress=config_values["pansouAPIAddress"],
            monitoredTgChannels=config_values["monitoredTgChannels"],
            httpProxy=config_values["httpProxy"],
            tempDir=config_values["tempDir"],
            targetDir=config_values["targetDir"],
            localMediaRoot=config_values["localMediaRoot"],
            enableTgNotify=config_values["enableTgNotify"],
            enableTgIntake=bool(config_values["enableTgIntake"]),
            resourcePrewarmScope=config_values["resourcePrewarmScope"],
            organizeDedupeRule=config_values["organizeDedupeRule"],
            jobRetentionDays=config_values["jobRetentionDays"],
            taskEventRetentionDays=config_values["taskEventRetentionDays"],
            logBufferSize=config_values["logBufferSize"],
            cloudPathPickerResetVersion=config_values.get(
                "cloudPathPickerResetVersion", 1
            ),
            assetDelivery=delivery,
            inventory=inventory,
        )

        return target, secrets

    @staticmethod
    def _merge_secret(
        secrets: Dict[str, str],
        key: str,
        value: Optional[Any],
        clear: bool,
    ) -> None:
        candidate = str(value or "").strip()
        if candidate:
            secrets[key] = candidate
        elif clear:
            secrets.pop(key, None)

    @staticmethod
    def _normalize_cloud_path(value: Optional[Any], field: str) -> str:
        path = str(value or "").strip()
        if not path:
            return ""
        if (
            "\\" in path
            or "\x00" in path
            or not path.startswith("/")
            or path.startswith("//")
        ):
            raise ValueError(f"{field} 必须是有效的 115 文件夹")
        pure_path = PurePosixPath(path)
        if path == "/" or any(part in {".", ".."} for part in pure_path.parts):
            raise ValueError(f"{field} 必须选择非根目录的 115 文件夹")
        normalized = "/" + "/".join(part for part in pure_path.parts if part != "/")
        if normalized == "/":
            raise ValueError(f"{field} 必须选择非根目录的 115 文件夹")
        return normalized

    @staticmethod
    def _validate_config(values: Dict[str, Any]) -> None:
        redirect_url = str(values.get("redirectBaseURL") or "").strip()
        # Blank means "not configured yet"; STRM generation refuses to run
        # without it, so an unrelated settings change must not be blocked here.
        if redirect_url:
            if not redirect_url.startswith(("http://", "https://")):
                raise ValueError("重定向地址必须使用 http:// 或 https://")
            # A player is rarely the machine running this service, so a loopback
            # address produces .strm files nothing else on the network can open.
            if is_loopback_base_url(redirect_url):
                raise ValueError("重定向地址不能使用本机回环地址，播放器通常不在 NAS 上运行")
        tmdb_url = str(values.get("tmdbAPIBaseURL") or "").strip()
        # Unlike the two above, this one has a working default and no "not
        # configured yet" state: an empty value would silently disable every
        # metadata lookup.
        if not tmdb_url:
            raise ValueError("TMDB 接口地址不能为空")
        if not tmdb_url.startswith(("http://", "https://")):
            raise ValueError("TMDB 接口地址必须使用 http:// 或 https://")
        if values.get("resourcePrewarmScope") not in {
            "subscriptions",
            "missing",
            "disabled",
        }:
            raise ValueError("不支持的资源预热范围")
        if values.get("organizeDedupeRule") not in ORGANIZE_DEDUPE_RULES:
            raise ValueError("不支持的整理去重规则")
        for field, choices, name in (
            ("jobRetentionDays", JOB_RETENTION_CHOICES, "作业记录保留期"),
            ("taskEventRetentionDays", TASK_EVENT_RETENTION_CHOICES, "任务时间线保留期"),
            ("logBufferSize", LOG_BUFFER_SIZE_CHOICES, "运行日志缓冲条数"),
        ):
            # 档位是一份固定清单而不是一个区间：写进 SQL cutoff 和 deque maxlen
            # 的值必须是我们测过的那几个，「保留 100000 天」和「缓冲 200 万条」
            # 都能存下来，然后在离这里很远的地方出问题。
            raw = values.get(field)
            try:
                parsed = int(raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                raise ValueError(f"不支持的{name}") from None
            if parsed not in choices:
                raise ValueError(f"不支持的{name}")
            values[field] = parsed
        for field in ("tempDir", "targetDir"):
            path = str(values.get(field) or "")
            if path and not path.startswith("/"):
                raise ValueError(f"{field} 必须是有效的 115 文件夹")
        if not str(values.get("localMediaRoot") or "").startswith("/"):
            raise ValueError("localMediaRoot 必须是绝对路径")
