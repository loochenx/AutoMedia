import fcntl
import os
import threading
from contextlib import contextmanager
import json
import logging
import tempfile
from typing import Dict, Any, List, Optional, Tuple
from pathlib import Path

# All files created by the service are owner-only by default, including SQLite
# journal files created internally by sqlite3.
os.umask(0o077)

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S"
)
logger = logging.getLogger("config")


# Bump this only when a deliberately user-visible configuration reset is
# required.  It lives in config.json rather than the database because the two
# cloud paths are configuration, not business data.
CLOUD_PATH_PICKER_RESET_VERSION = 1


# The docker0 gateway plus PanSou's published host port.  A host's own LAN
# address is not reachable from inside a bridge container on every NAS, and a
# container IP changes on restart; the gateway is stable and always routes to
# the published port.
DEFAULT_PANSOU_ADDRESS = f"http://{os.environ.get('AUTOMEDIA_BRIDGE_IP') or '172.17.0.1'}:805"


# TMDB publishes the API under two hostnames.  api.themoviedb.org is the one
# in the documentation and the one that is routinely unreachable from a
# mainland-China network; api.tmdb.org is the same service and answers
# directly.  Defaulting to the reachable name keeps metadata working without a
# proxy, and the field stays editable for anyone who needs the other host.
DEFAULT_TMDB_API_BASE_URL = "https://api.tmdb.org/3"

# The only two hostnames TMDB actually serves the API on.  The setting is a
# choice between them rather than free text: a typo here silently kills every
# metadata lookup, and there is no third valid answer.  A value already in
# config.json that is not on this list still loads and still saves — the UI
# carries it as an extra option instead of overwriting it.
TMDB_API_BASE_URL_CHOICES = (
    DEFAULT_TMDB_API_BASE_URL,
    "https://api.themoviedb.org/3",
)


# Which of two copies of the same episode to keep.  "quality" reads the
# release attributes out of the filename and only falls back to bytes once
# they tie; "size" is the plain byte comparison.  Bigger is not better on its
# own -- a 4K H.265 HDR encode is routinely smaller than the 4K H.264 SDR one
# it beats -- so the ordered comparison is the default.
ORGANIZE_DEDUPE_RULES = ("quality", "size")
DEFAULT_ORGANIZE_DEDUPE_RULE = "quality"


# 保留期一律以「天」计，0 表示永久。用 0 而不是 None：config.json 里一个缺失的
# 键和一个显式写着 null 的键读回来都是 None，分不出「没配过」和「选了永久」。
#
# 三档管的是三种不同的东西，所以默认值也不同：
#   * 作业记录是执行履历，人会回头翻，30 天是它一直以来的行为；
#   * 任务时间线（pipeline_event）此前从不清理，默认给「永久」才不会在升级那天
#     悄悄删掉谁的历史——要不要开由用户决定；
#   * 日志缓冲是内存里的环形队列，条数不是保留期，重启一律清空。
JOB_RETENTION_CHOICES = (10, 30, 90, 365, 0)
DEFAULT_JOB_RETENTION_DAYS = 30
TASK_EVENT_RETENTION_CHOICES = (30, 90, 365, 0)
DEFAULT_TASK_EVENT_RETENTION_DAYS = 0
LOG_BUFFER_SIZE_CHOICES = (500, 2000, 5000, 10000)
DEFAULT_LOG_BUFFER_SIZE = 2000


def _one_of(value: Any, choices: Tuple[int, ...], fallback: int) -> int:
    """挡住 config.json 里被手改成任意值的档位。

    校验在 SettingsApplicationService 里，进不来非法值——但磁盘上的文件是可以
    被人直接编辑的，而这三个值一个进 SQL 的 cutoff、一个进 deque 的 maxlen，
    读到一个负数或者字符串都会在离配置很远的地方炸。
    """
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed in choices else fallback


ENV_PREFIX = "AUTOMEDIA_"


def env_setting(suffix: str, default: str = "") -> str:
    """Return the ``AUTOMEDIA_<suffix>`` environment variable."""
    return os.environ.get(f"{ENV_PREFIX}{suffix}", default)


class AppPaths:
    ROOT = Path(env_setting("DATA_DIR", "/data")).resolve()
    DB = ROOT / "automedia.sqlite"
    CONFIG = ROOT / "config.json"
    SECRETS = ROOT / "secrets.json"
    SESSION_KEY = ROOT / "session.key"
    # Kept apart from SESSION_KEY on purpose: rotating admin sessions must
    # not invalidate every .strm file already written to the NAS.
    STRM_KEY = ROOT / "strm-sign.key"
    TELEGRAM_SESSION_KEY = ROOT / "telegram-session.key"
    TELEGRAM_SESSION = ROOT / "telegram-session.enc"
    LOGS = ROOT / "logs"
    CACHE = ROOT / "cache"
    STRM = ROOT / "strm"
    BACKUP = ROOT / "backups"

    @classmethod
    def check_legacy_database(cls) -> None:
        """Refuse to silently initialize an empty database when a legacy file exists."""
        if cls.DB.name != "automedia.sqlite" or cls.DB.exists():
            return
        legacy = cls.DB.with_name("mediaauto.sqlite")
        if legacy.exists():
            raise RuntimeError(
                f"检测到旧数据库文件 {legacy}，但目标数据库 {cls.DB} 不存在；"
                "请先离线备份并确认迁移后再启动，已拒绝自动创建空数据库"
            )

    @classmethod
    def ensure(cls):
        for path in [cls.ROOT, cls.LOGS, cls.CACHE, cls.STRM, cls.BACKUP]:
            path.mkdir(parents=True, exist_ok=True)
            try:
                path.chmod(0o700)
            except OSError:
                pass

_settings_lock = threading.local()


@contextmanager
def _settings_access():
    # AppConfig.load may migrate a credential through CredentialStore.
    if getattr(_settings_lock, "held", False):
        yield
        return
    try:
        fd = os.open(AppPaths.ROOT, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        AppPaths.ROOT.mkdir(parents=True, exist_ok=True)
        fd = os.open(AppPaths.ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _settings_lock.held = True
        _recover_settings()
        yield
    finally:
        _settings_lock.held = False
        os.close(fd)


class CredentialStore:
    """Replaces KeychainHelper by storing credentials in a local secrets.json file."""

    @classmethod
    @_settings_access()
    def load(cls) -> Dict[str, str]:
        if not AppPaths.SECRETS.exists():
            return {}
        try:
            _restrict_file_permissions(AppPaths.SECRETS)
            with open(AppPaths.SECRETS, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in data.items()
            ):
                raise ValueError("secrets.json 必须是字符串键值对象")
            return data
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            logger.error("Failed to load secrets: %s", e)
            raise RuntimeError("secrets.json 损坏或不可读取，请从备份恢复") from e

    @classmethod
    @_settings_access()
    def save(cls, data: Dict[str, str]):
        try:
            AppPaths.ensure()
            _atomic_json_write(AppPaths.SECRETS, data)
        except Exception as e:
            logger.error(f"Failed to save secrets: {e}")
            raise

    @classmethod
    def get(cls, key: str) -> Optional[str]:
        return cls.load().get(key)

    @classmethod
    @_settings_access()
    def set(cls, key: str, value: str):
        data = cls.load()
        data[key] = value
        cls.save(data)

    @classmethod
    @_settings_access()
    def delete(cls, key: str):
        data = cls.load()
        if key in data:
            del data[key]
            cls.save(data)


class AppConfig:
    def __init__(self,
                 redirectBaseURL: str = "",
                 tmdbAPIKey: Optional[str] = None,
                 tmdbAPIBaseURL: str = DEFAULT_TMDB_API_BASE_URL,
                 tmdbUseProxy: bool = True,
                 strReplaceRules: Optional[List[Dict[str, Any]]] = None,
                 pansouAPIAddress: Optional[str] = DEFAULT_PANSOU_ADDRESS,
                 monitoredTgChannels: Optional[str] = None,
                 httpProxy: Optional[str] = None,
                 tempDir: str = "",
                 targetDir: str = "",
                 localMediaRoot: str = "/media",
                 enableTgNotify: bool = True,
                 enableTgIntake: bool = False,
                 resourcePrewarmScope: str = "subscriptions",
                 organizeDedupeRule: str = DEFAULT_ORGANIZE_DEDUPE_RULE,
                 jobRetentionDays: int = DEFAULT_JOB_RETENTION_DAYS,
                 taskEventRetentionDays: int = DEFAULT_TASK_EVENT_RETENTION_DAYS,
                 logBufferSize: int = DEFAULT_LOG_BUFFER_SIZE,
                 cloudPathPickerResetVersion: int = CLOUD_PATH_PICKER_RESET_VERSION,
                 assetDelivery: Optional[Dict[str, Any]] = None,
                 inventory: Optional[Dict[str, Any]] = None,
                 drivembyObservation: Optional[Dict[str, Any]] = None):
        self.redirectBaseURL = redirectBaseURL
        self.tmdbAPIKey = tmdbAPIKey
        self.tmdbAPIBaseURL = tmdbAPIBaseURL or DEFAULT_TMDB_API_BASE_URL
        self.tmdbUseProxy = tmdbUseProxy
        self.strReplaceRules = strReplaceRules or []
        self.pansouAPIAddress = pansouAPIAddress
        self.monitoredTgChannels = monitoredTgChannels
        self.httpProxy = httpProxy
        self.tempDir = tempDir
        self.targetDir = targetDir
        self.localMediaRoot = localMediaRoot
        self.enableTgNotify = enableTgNotify
        # 收消息和发通知是两件事。发通知只写到你自己的聊天里；收消息意味着
        # 有一条从聊天窗口通到 115 转存的路，所以它自己一道开关，默认关。
        self.enableTgIntake = enableTgIntake
        self.resourcePrewarmScope = resourcePrewarmScope
        self.organizeDedupeRule = (
            organizeDedupeRule
            if organizeDedupeRule in ORGANIZE_DEDUPE_RULES
            else DEFAULT_ORGANIZE_DEDUPE_RULE
        )
        self.jobRetentionDays = _one_of(
            jobRetentionDays, JOB_RETENTION_CHOICES, DEFAULT_JOB_RETENTION_DAYS
        )
        self.taskEventRetentionDays = _one_of(
            taskEventRetentionDays,
            TASK_EVENT_RETENTION_CHOICES,
            DEFAULT_TASK_EVENT_RETENTION_DAYS,
        )
        self.logBufferSize = _one_of(
            logBufferSize, LOG_BUFFER_SIZE_CHOICES, DEFAULT_LOG_BUFFER_SIZE
        )
        self.cloudPathPickerResetVersion = cloudPathPickerResetVersion
        self.assetDelivery = dict(assetDelivery) if assetDelivery is not None else {"enabled": False}
        self.inventory = dict(inventory) if inventory is not None else {"source": "filesystem"}
        self.drivembyObservation = dict(drivembyObservation) if drivembyObservation is not None else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "redirectBaseURL": self.redirectBaseURL,
            "tmdbAPIBaseURL": self.tmdbAPIBaseURL,
            "tmdbUseProxy": self.tmdbUseProxy,
            "strReplaceRules": self.strReplaceRules,
            "pansouAPIAddress": self.pansouAPIAddress,
            "monitoredTgChannels": self.monitoredTgChannels,
            "httpProxy": self.httpProxy,
            "tempDir": self.tempDir,
            "targetDir": self.targetDir,
            "localMediaRoot": self.localMediaRoot,
            "enableTgNotify": self.enableTgNotify,
            "enableTgIntake": self.enableTgIntake,
            "resourcePrewarmScope": self.resourcePrewarmScope,
            "organizeDedupeRule": self.organizeDedupeRule,
            "jobRetentionDays": self.jobRetentionDays,
            "taskEventRetentionDays": self.taskEventRetentionDays,
            "logBufferSize": self.logBufferSize,
            "cloudPathPickerResetVersion": self.cloudPathPickerResetVersion,
            "assetDelivery": self.assetDelivery,
            "inventory": self.inventory,
            "drivembyObservation": self.drivembyObservation,
        }

    @classmethod
    @_settings_access()
    def load(cls) -> "AppConfig":
        if not AppPaths.CONFIG.exists():
            return cls(tmdbAPIKey=CredentialStore.get("tmdb.api_key"))
        try:
            _restrict_file_permissions(AppPaths.CONFIG)
            with open(AppPaths.CONFIG, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("config.json 必须是对象")
            inventory_retired = data.get("inventory") == {"source":"emby"}
            if inventory_retired:
                data["inventory"] = {"source":"filesystem"}
            retired_keys = {"embyEnabled", "embyBaseURL", "drivembyPilot", "scrapeMode"}
            changed = inventory_retired or bool(retired_keys.intersection(data))
            for name in retired_keys:
                data.pop(name, None)
            legacy_tmdb_key = data.get("tmdbAPIKey")
            if legacy_tmdb_key and not CredentialStore.get("tmdb.api_key"):
                CredentialStore.set("tmdb.api_key", legacy_tmdb_key)
            if legacy_tmdb_key is not None:
                # Only remove the legacy copy after a secure copy exists (or the
                # legacy value was explicitly empty).
                if legacy_tmdb_key and not CredentialStore.get("tmdb.api_key"):
                    raise RuntimeError("TMDB key migration did not persist")
                data.pop("tmdbAPIKey", None)
                changed = True

            # The old editable defaults can silently point at a wrong account
            # or an unintended folder.  Reset them once, atomically, while
            # retaining all other configuration and business data.
            try:
                reset_version = int(data.get("cloudPathPickerResetVersion", 0))
            except (TypeError, ValueError):
                reset_version = 0
            if reset_version < CLOUD_PATH_PICKER_RESET_VERSION:
                data["tempDir"] = ""
                data["targetDir"] = ""
                data["cloudPathPickerResetVersion"] = CLOUD_PATH_PICKER_RESET_VERSION
                changed = True
            if changed:
                _atomic_json_write(AppPaths.CONFIG, data)
            return cls(
                redirectBaseURL=data.get("redirectBaseURL", ""),
                tmdbAPIKey=CredentialStore.get("tmdb.api_key"),
                tmdbAPIBaseURL=data.get(
                    "tmdbAPIBaseURL", DEFAULT_TMDB_API_BASE_URL
                ),
                # Existing installs reached TMDB through the proxy whenever one
                # was configured, so that stays the default.
                tmdbUseProxy=bool(data.get("tmdbUseProxy", True)),
                strReplaceRules=data.get("strReplaceRules", []),
                pansouAPIAddress=data.get("pansouAPIAddress", DEFAULT_PANSOU_ADDRESS),
                monitoredTgChannels=data.get("monitoredTgChannels"),
                httpProxy=data.get("httpProxy"),
                tempDir=data.get("tempDir", ""),
                targetDir=data.get("targetDir", ""),
                localMediaRoot=data.get("localMediaRoot", "/media"),
                enableTgNotify=data.get("enableTgNotify", True),
                enableTgIntake=bool(data.get("enableTgIntake", False)),
                resourcePrewarmScope=data.get("resourcePrewarmScope", "subscriptions"),
                organizeDedupeRule=data.get(
                    "organizeDedupeRule", DEFAULT_ORGANIZE_DEDUPE_RULE
                ),
                jobRetentionDays=data.get(
                    "jobRetentionDays", DEFAULT_JOB_RETENTION_DAYS
                ),
                taskEventRetentionDays=data.get(
                    "taskEventRetentionDays", DEFAULT_TASK_EVENT_RETENTION_DAYS
                ),
                logBufferSize=data.get("logBufferSize", DEFAULT_LOG_BUFFER_SIZE),
                assetDelivery=data.get("assetDelivery"),
                inventory=data.get("inventory"),
                drivembyObservation=data.get("drivembyObservation"),
                cloudPathPickerResetVersion=max(
                    reset_version, CLOUD_PATH_PICKER_RESET_VERSION
                ),
            )
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            logger.error("Failed to load config: %s", e)
            raise RuntimeError("config.json 损坏或不可读取，请从备份恢复") from e

    @_settings_access()
    def save(self):
        try:
            AppPaths.ensure()
            _atomic_json_write(AppPaths.CONFIG, self.to_dict())
        except Exception as e:
            logger.error(f"Failed to save config: {e}")
            raise


def _restrict_file_permissions(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _atomic_json_write(path: Path, data: Dict[str, Any]) -> None:
    """Write JSON atomically with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        path.chmod(0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _settings_replace(path: Path, data: bytes) -> None:
    # A fixed staging name allows crash recovery to remove sensitive leftovers.
    stage = path.with_name(f".{path.name}.settings.pending")
    stage.unlink(missing_ok=True)
    try:
        with stage.open("xb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def _recover_settings() -> None:
    journal = AppPaths.ROOT / ".settings-transaction.json"
    if not journal.exists():
        # A writer may have stopped before publishing the undo journal.
        pending = journal.with_name(f".{journal.name}.settings.pending")
        if pending.exists():
            pending.unlink()
        return
    originals = json.loads(journal.read_bytes())
    for path in (AppPaths.CONFIG, AppPaths.SECRETS):
        original = originals[path.name]
        path.with_name(f".{path.name}.settings.pending").unlink(missing_ok=True)
        if original is None:
            path.unlink(missing_ok=True)
        else:
            data = bytes.fromhex(original)
            if not path.exists() or path.read_bytes() != data:
                _settings_replace(path, data)
    _finish_settings_transaction(journal)


def _finish_settings_transaction(journal: Path) -> None:
    _fsync_directory(journal.parent)
    journal.unlink()
    _fsync_directory(journal.parent)


@_settings_access()
def save_config_and_secrets(config: AppConfig, secrets: Dict[str, str]) -> None:
    AppPaths.ensure()
    documents = ((AppPaths.CONFIG, config.to_dict()), (AppPaths.SECRETS, secrets))
    originals = {path.name: path.read_bytes().hex() if path.exists() else None for path, _ in documents}
    journal = AppPaths.ROOT / ".settings-transaction.json"
    _settings_replace(journal, json.dumps(originals).encode())
    _fsync_directory(journal.parent)
    try:
        for path, document in documents:
            _settings_replace(path, json.dumps(document, ensure_ascii=False, indent=2).encode())
            path.chmod(0o600)
        _finish_settings_transaction(journal)
    except Exception:
        _recover_settings()
        raise


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
