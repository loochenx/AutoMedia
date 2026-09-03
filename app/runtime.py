import sqlite3
import logging
from contextvars import ContextVar, Token
from typing import Optional

from app.config import AppConfig, CredentialStore, env_setting
from app.log_buffer import log_buffer_handler
from app.db import (
    CloudDriveRepo,
    Database,
    MediaServerRepo,
    StrmOrphanRepo,
    SubscriptionRepo,
)
from app.job_center import JobCenter, JobReadModel
from app.resource_catalog import ResourceCatalog
from app.services.notify import NotifyRouter
from app.services.pipeline import PipelineEngine
from app.services.telegram_bot import TelegramBotInbox
from app.services.telegram_source import TelegramSourceService
from app.services.tmdb import TMDBClient
from app.security import redact_sensitive

logger = logging.getLogger("runtime")


class RequestConnection:
    """Route repositories resolve to the current request's SQLite connection."""

    def __init__(self, fallback: sqlite3.Connection):
        self.fallback = fallback
        self._current: ContextVar[Optional[sqlite3.Connection]] = ContextVar(
            "mediaauto_request_connection", default=None
        )

    def bind(self, conn: sqlite3.Connection) -> Token:
        return self._current.set(conn)

    def reset(self, token: Token) -> None:
        self._current.reset(token)

    def connection(self) -> sqlite3.Connection:
        return self._current.get() or self.fallback

    def __getattr__(self, name: str):
        return getattr(self.connection(), name)

    def __enter__(self):
        return self.connection().__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        return self.connection().__exit__(exc_type, exc_value, traceback)


class AppServices:
    def __init__(self):
        Database.initialize()
        # Each execution owner gets a dedicated SQLite connection. HTTP routes
        # use db_conn; workers never borrow it.
        self.api_fallback_conn = Database.connect()
        self.db_conn = RequestConnection(self.api_fallback_conn)
        self.pipeline_conn = Database.connect()
        self.telegram_conn = Database.connect()
        self.job_conn = Database.connect()
        self.bot_conn = Database.connect()
        self.db_cloud_repo = CloudDriveRepo(self.db_conn)
        self.db_media_repo = MediaServerRepo(self.db_conn)
        self.db_subscription_repo = SubscriptionRepo(self.db_conn)
        self.db_strm_orphan_repo = StrmOrphanRepo(self.db_conn)
        pipeline_subscriptions = SubscriptionRepo(self.pipeline_conn)
        pipeline_drives = CloudDriveRepo(self.pipeline_conn)
        pipeline_media = MediaServerRepo(self.pipeline_conn)
        self.config = AppConfig.load()
        self.http_proxy = self.config.httpProxy
        log_buffer_handler.resize(self.config.logBufferSize)
        self.tmdb_client: Optional[TMDBClient] = self._make_tmdb()
        self.notify_router = NotifyRouter(self.http_proxy)
        self.pipeline = PipelineEngine(
            self.pipeline_conn,
            pipeline_subscriptions,
            pipeline_drives,
            pipeline_media,
            self.config,
            self.tmdb_client,
            self.notify_router,
        )
        self.telegram_source = TelegramSourceService(
            self.telegram_conn, ResourceCatalog(self.telegram_conn)
        )
        self.telegram_restore_error: Optional[str] = None
        self.pipeline.telegram_source = self.telegram_source
        self.jobs = JobCenter(self.job_conn, self.pipeline, self.telegram_source)
        self.job_read_model = JobReadModel(
            self.db_conn, self.pipeline, self.jobs.store
        )
        self.pipeline.job_center = self.jobs
        self.telegram_bot = TelegramBotInbox(self, self.bot_conn)

    def _make_tmdb(self) -> Optional[TMDBClient]:
        key = CredentialStore.get("tmdb.api_key")
        if not key:
            return None
        proxy = self.http_proxy if self.config.tmdbUseProxy else None
        return TMDBClient(key, proxy, self.config.tmdbAPIBaseURL)

    async def bootstrap(self) -> None:
        try:
            await self.telegram_source.restore()
            self.telegram_restore_error = self.telegram_source.restore_error
        except Exception as exc:
            # Telegram is an optional source and must never prevent the main
            # PanSou/115 pipeline from starting.
            logger.warning("Telegram session restore failed: %s", redact_sensitive(str(exc)))
            self.telegram_restore_error = redact_sensitive(str(exc))
        if env_setting("DISABLE_WORKER").lower() not in {"1", "true", "yes"}:
            self.pipeline.start()
            self.jobs.start()
            self.telegram_bot.start()

    def reload_config(self) -> None:
        self.config = AppConfig.load()
        self.http_proxy = self.config.httpProxy
        log_buffer_handler.resize(self.config.logBufferSize)
        self.tmdb_client = self._make_tmdb()
        self.notify_router.proxy = self.http_proxy
        self.pipeline.reload(self.config, self.tmdb_client)
        self.telegram_bot.reload()

    async def close(self) -> None:
        await self.telegram_bot.stop()
        await self.jobs.stop()
        await self.pipeline.stop()
        await self.telegram_source.close()
        for conn in (
            self.bot_conn,
            self.job_conn,
            self.telegram_conn,
            self.pipeline_conn,
            self.api_fallback_conn,
        ):
            conn.close()

    def bind_request_connection(self, conn: sqlite3.Connection) -> Token:
        return self.db_conn.bind(conn)

    def reset_request_connection(self, token: Token) -> None:
        self.db_conn.reset(token)


class ServiceProxy:
    """Lazy runtime holder that keeps module import free of I/O side effects."""

    def __init__(self) -> None:
        self._instance: Optional[AppServices] = None

    def initialize(self) -> AppServices:
        if self._instance is None:
            self._instance = AppServices()
        return self._instance

    @property
    def initialized(self) -> bool:
        return self._instance is not None

    def __getattr__(self, name: str):
        return getattr(self.initialize(), name)

    async def close(self) -> None:
        if self._instance is not None:
            instance, self._instance = self._instance, None
            await instance.close()
