import os
import json
import logging
import tempfile
from typing import Dict, Any, List, Optional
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


# The project was renamed from MediaVault to MediaAuto.  Deployments carry the
# old variable names in their .env, so read those as a fallback rather than
# failing to start on an otherwise valid configuration.
LEGACY_ENV_PREFIX = "MEDIAVAULT_"
ENV_PREFIX = "MEDIAAUTO_"


def env_setting(suffix: str, default: str = "") -> str:
    """Return ``MEDIAAUTO_<suffix>``, falling back to the legacy prefix."""
    value = os.environ.get(f"{ENV_PREFIX}{suffix}")
    if value is not None:
        return value
    legacy = os.environ.get(f"{LEGACY_ENV_PREFIX}{suffix}")
    if legacy is not None:
        logger.warning(
            "%s%s is deprecated, rename it to %s%s",
            LEGACY_ENV_PREFIX, suffix, ENV_PREFIX, suffix,
        )
        return legacy
    return default


class AppPaths:
    ROOT = Path(env_setting("DATA_DIR", "/data")).resolve()
    DB = ROOT / "mediaauto.sqlite"
    LEGACY_DB = ROOT / "mediavault.sqlite"
    CONFIG = ROOT / "config.json"
    SECRETS = ROOT / "secrets.json"
    SESSION_KEY = ROOT / "session.key"
    TELEGRAM_SESSION_KEY = ROOT / "telegram-session.key"
    TELEGRAM_SESSION = ROOT / "telegram-session.enc"
    LOGS = ROOT / "logs"
    CACHE = ROOT / "cache"
    STRM = ROOT / "strm"
    BACKUP = ROOT / "backups"

    @classmethod
    def ensure(cls):
        for path in [cls.ROOT, cls.LOGS, cls.CACHE, cls.STRM, cls.BACKUP]:
            path.mkdir(parents=True, exist_ok=True)
            try:
                path.chmod(0o700)
            except OSError:
                pass
        cls.adopt_legacy_database()

    @classmethod
    def adopt_legacy_database(cls) -> bool:
        """Rename a MediaVault-era database to the current name.

        Without this the rename would silently start a fresh, empty database
        beside the real one.  Only runs when the new name is absent, so it can
        never overwrite live data, and the WAL sidecars move with it so no
        committed transaction is left behind.
        """
        if cls.DB.exists() or not cls.LEGACY_DB.exists():
            return False
        for suffix in ("", "-wal", "-shm"):
            source = Path(f"{cls.LEGACY_DB}{suffix}")
            if source.exists():
                source.rename(Path(f"{cls.DB}{suffix}"))
        logger.info(
            "Adopted the MediaVault-era database as %s", cls.DB.name
        )
        return True

class CredentialStore:
    """Replaces KeychainHelper by storing credentials in a local secrets.json file."""

    @classmethod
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
    def set(cls, key: str, value: str):
        data = cls.load()
        data[key] = value
        cls.save(data)

    @classmethod
    def delete(cls, key: str):
        data = cls.load()
        if key in data:
            del data[key]
            cls.save(data)

    @classmethod
    def delete_all(cls):
        cls.save({})


class AppConfig:
    def __init__(self,
                 redirectBaseURL: str = "http://127.0.0.1:11580",
                 tmdbAPIKey: Optional[str] = None,
                 strReplaceRules: Optional[List[Dict[str, Any]]] = None,
                 strmMode: str = "incremental",
                 pansouAPIAddress: Optional[str] = "http://192.168.0.4:805",
                 monitoredTgChannels: Optional[str] = None,
                 httpProxy: Optional[str] = None,
                 tempDir: str = "",
                 targetDir: str = "",
                 localMediaRoot: str = "/media",
                 scrapeMode: str = "emby",
                 enableTgNotify: bool = True,
                 resourcePrewarmScope: str = "subscriptions",
                 cloudPathPickerResetVersion: int = CLOUD_PATH_PICKER_RESET_VERSION):
        self.redirectBaseURL = redirectBaseURL
        self.tmdbAPIKey = tmdbAPIKey
        self.strReplaceRules = strReplaceRules or []
        self.strmMode = strmMode
        self.pansouAPIAddress = pansouAPIAddress
        self.monitoredTgChannels = monitoredTgChannels
        self.httpProxy = httpProxy
        self.tempDir = tempDir
        self.targetDir = targetDir
        self.localMediaRoot = localMediaRoot
        self.scrapeMode = scrapeMode
        self.enableTgNotify = enableTgNotify
        self.resourcePrewarmScope = resourcePrewarmScope
        self.cloudPathPickerResetVersion = cloudPathPickerResetVersion

    def to_dict(self) -> Dict[str, Any]:
        return {
            "redirectBaseURL": self.redirectBaseURL,
            "strReplaceRules": self.strReplaceRules,
            "strmMode": self.strmMode,
            "pansouAPIAddress": self.pansouAPIAddress,
            "monitoredTgChannels": self.monitoredTgChannels,
            "httpProxy": self.httpProxy,
            "tempDir": self.tempDir,
            "targetDir": self.targetDir,
            "localMediaRoot": self.localMediaRoot,
            "scrapeMode": self.scrapeMode,
            "enableTgNotify": self.enableTgNotify,
            "resourcePrewarmScope": self.resourcePrewarmScope,
            "cloudPathPickerResetVersion": self.cloudPathPickerResetVersion,
        }

    @classmethod
    def load(cls) -> "AppConfig":
        if not AppPaths.CONFIG.exists():
            return cls(tmdbAPIKey=CredentialStore.get("tmdb.api_key"))
        try:
            _restrict_file_permissions(AppPaths.CONFIG)
            with open(AppPaths.CONFIG, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("config.json 必须是对象")
            changed = False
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
                redirectBaseURL=data.get("redirectBaseURL", "http://127.0.0.1:11580"),
                tmdbAPIKey=CredentialStore.get("tmdb.api_key"),
                strReplaceRules=data.get("strReplaceRules", []),
                strmMode=data.get("strmMode", "incremental"),
                pansouAPIAddress=data.get("pansouAPIAddress", "http://192.168.0.4:805"),
                monitoredTgChannels=data.get("monitoredTgChannels"),
                httpProxy=data.get("httpProxy"),
                tempDir=data.get("tempDir", ""),
                targetDir=data.get("targetDir", ""),
                localMediaRoot=data.get("localMediaRoot", "/media"),
                scrapeMode=data.get("scrapeMode", "emby"),
                enableTgNotify=data.get("enableTgNotify", True),
                resourcePrewarmScope=data.get("resourcePrewarmScope", "subscriptions"),
                cloudPathPickerResetVersion=max(
                    reset_version, CLOUD_PATH_PICKER_RESET_VERSION
                ),
            )
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
            logger.error("Failed to load config: %s", e)
            raise RuntimeError("config.json 损坏或不可读取，请从备份恢复") from e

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


def save_config_and_secrets(
    config: AppConfig, secrets: Dict[str, str]
) -> None:
    """Atomically publish config and secrets as one recoverable settings update.

    Both documents are fully staged and fsynced before either live file is
    replaced. If publishing the second document fails, the original files are
    restored so callers never observe a partial settings update.
    """
    AppPaths.ensure()
    documents = (
        (AppPaths.CONFIG, config.to_dict()),
        (AppPaths.SECRETS, secrets),
    )
    staged: Dict[Path, str] = {}
    originals: Dict[Path, Optional[bytes]] = {}
    try:
        for path, data in documents:
            originals[path] = path.read_bytes() if path.exists() else None
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{path.name}.settings.", dir=str(path.parent)
            )
            staged[path] = temp_name
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())

        published: List[Path] = []
        try:
            for path, _ in documents:
                os.replace(staged.pop(path), path)
                path.chmod(0o600)
                published.append(path)
            _fsync_directory(AppPaths.ROOT)
        except Exception:
            for path in reversed(published):
                original = originals[path]
                if original is None:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                else:
                    _atomic_bytes_write(path, original)
            raise
    finally:
        for temp_name in staged.values():
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _atomic_bytes_write(path: Path, data: bytes) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.restore.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        path.chmod(0o600)
        _fsync_directory(path.parent)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # Some container filesystems do not support directory fsync. File data
        # is already fsynced; keep the update usable on those platforms.
        pass
