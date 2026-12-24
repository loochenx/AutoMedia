import sqlite3
import logging
from contextlib import AsyncExitStack, ExitStack, contextmanager
from contextvars import ContextVar
from threading import Lock
from collections.abc import Iterator
from pathlib import Path
from typing import Optional, cast

from app.application.subscription_commands import SubscriptionCommands
from app.application.subscription_queries import SubscriptionQueries
from app.config import AppConfig, AppPaths, CredentialStore, env_setting
from app.log_buffer import log_buffer_handler
from app.db import (
    CloudDriveRepo,
    Database,
    StrmOrphanRepo,
    SubscriptionRepo,
)
from app.job_center import JobCenter, JobReadModel
from app.job_center.commands import JobCommands
from app.job_center.store import JobStore
from app.resource_catalog import ResourceCatalog
from app.services.notify import NotifyRouter
from app.services.pipeline import PipelineEngine
from app.services.pipeline_capabilities import PipelineJobs
from app.services.runtime_scheduler import RuntimeScheduler
from app.services.library_inventory import LibraryInventory
from app.services.telegram_bot import TelegramBotInbox
from app.services.telegram_source import TelegramSourceService
from app.services.tmdb import TMDBClient
from app.services.system_updates import SystemUpdates
from app.security import redact_sensitive

logger = logging.getLogger("runtime")


class RequestDatabase:
    def __init__(self):
        self.conn: sqlite3.Connection | None = None
        self.closed = False
        self.lock = Lock()

    def connection(self) -> sqlite3.Connection:
        with self.lock:
            if self.closed:
                raise RuntimeError("Request database scope has ended")
            if self.conn is None:
                self.conn = Database.connect()
            return self.conn

    def close(self) -> None:
        with self.lock:
            self.closed = True
            if self.conn is not None:
                self.conn.close()


class RequestConnection:
    """Route repositories resolve to the current request's SQLite connection."""

    def __init__(self, fallback: sqlite3.Connection, *, scopes: "RequestConnection | None" = None):
        self.fallback = fallback
        self._current: ContextVar[Optional[RequestDatabase]] = scopes._current if scopes else ContextVar(
            "automedia_request_connection", default=None
        )

    @contextmanager
    def request_scope(self) -> Iterator[None]:
        owner = RequestDatabase()
        token = self._current.set(owner)
        try:
            yield
        finally:
            self._current.reset(token)
            owner.close()

    def connection(self) -> sqlite3.Connection:
        owner = self._current.get()
        return owner.connection() if owner is not None else self.fallback

    def __getattr__(self, name: str):
        return getattr(self.connection(), name)

    def __enter__(self):
        return self.connection().__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        return self.connection().__exit__(exc_type, exc_value, traceback)


class AppServices:
    def __init__(self):
        with ExitStack() as startup:
            self._initialize(startup)
            startup.pop_all()

    def _initialize(self, startup: ExitStack):
        def open_connection():
            conn = Database.connect()
            startup.callback(conn.close)
            return conn

        AppPaths.check_legacy_database()
        # Bootstrap only before the first database is created. A missing key on
        # an existing installation must keep blocking scans and frozen tasks.
        if not AppPaths.DB.exists():
            from app.services.strm import initialize_signing_key

            initialize_signing_key()
        Database.initialize()
        # Each execution owner gets a dedicated SQLite connection. HTTP routes
        # use db_conn; workers never borrow it.
        self.api_fallback_conn = open_connection()
        self.db_conn = RequestConnection(self.api_fallback_conn)
        self.pipeline_conn = open_connection()
        self.telegram_conn = open_connection()
        self.job_conn = open_connection()
        self.bot_conn = open_connection()
        self.scheduler_conn = open_connection()
        self.db_cloud_repo = CloudDriveRepo(self.db_conn)
        self.db_subscription_repo = SubscriptionRepo(self.db_conn)
        self.db_strm_orphan_repo = StrmOrphanRepo(self.db_conn)
        pipeline_subscriptions = SubscriptionRepo(self.pipeline_conn)
        pipeline_drives = CloudDriveRepo(self.pipeline_conn)
        self.config = AppConfig.load()
        self.system_updates = SystemUpdates(Path(
            env_setting("UPDATE_CHANNEL", "/run/automedia-updates")
        ))
        from app.services.local_mutations import recover_local_mutations

        recover_local_mutations(self.job_conn, startup=True)
        self.http_proxy = self.config.httpProxy
        log_buffer_handler.resize(self.config.logBufferSize)
        self.tmdb_client: Optional[TMDBClient] = self._make_tmdb()
        self.notify_router = NotifyRouter(self.http_proxy)
        self.pipeline = PipelineEngine(
            self.pipeline_conn,
            pipeline_subscriptions,
            pipeline_drives,
            self.config,
            self.tmdb_client,
            self.notify_router,
        )
        telegram_db = cast(sqlite3.Connection, RequestConnection(self.telegram_conn, scopes=self.db_conn))
        self.telegram_source = TelegramSourceService(
            telegram_db, ResourceCatalog(telegram_db)
        )
        self.pipeline.telegram_source = self.telegram_source
        # Job handlers have their own repositories and connection; this view
        # never starts a second ingestion worker.
        self.job_pipeline = PipelineEngine(
            self.job_conn,
            SubscriptionRepo(self.job_conn),
            CloudDriveRepo(self.job_conn),
            self.config,
            self.tmdb_client,
            self.notify_router,
        )
        self.jobs = JobCenter(
            self.job_conn, self.job_pipeline, self.telegram_source,
            recover_sync_jobs=self.telegram_source.recover_sync_jobs,
            recover_index_channels=self.telegram_source.recover_recent_index_channels,
        )
        self.scheduler_pipeline = PipelineEngine(
            self.scheduler_conn,
            SubscriptionRepo(self.scheduler_conn),
            CloudDriveRepo(self.scheduler_conn),
            self.config,
            self.tmdb_client,
            self.notify_router,
        )
        self.scheduler_jobs = JobCenter(
            self.scheduler_conn, self.scheduler_pipeline, self.telegram_source
        )
        self.scheduler = RuntimeScheduler(self.scheduler_conn, self.scheduler_jobs)
        self.api_pipeline = PipelineEngine(
            cast(sqlite3.Connection, self.db_conn),
            self.db_subscription_repo,
            self.db_cloud_repo,
            self.config,
            self.tmdb_client,
            self.notify_router,
        )
        # These facades resolve the middleware-bound request connection. They
        # never start workers or open a second Telegram session.
        request_conn = cast(sqlite3.Connection, self.db_conn)
        self.api_telegram_source = TelegramSourceService(
            request_conn, ResourceCatalog(request_conn)
        )
        self.api_jobs = JobCenter(request_conn, self.api_pipeline, self.api_telegram_source)
        self.job_read_model = JobReadModel(
            request_conn, JobStore(request_conn), tasks=self.api_pipeline.store,
            manual_pack_gaps=self.api_pipeline.manual_pack_gaps,
            automatic_search=lambda: self.config.resourcePrewarmScope != "disabled",
        )
        self.job_commands = JobCommands(
            request_conn, self.api_pipeline.store, self.job_read_model.store, self.job_read_model,
            retry_media=self.api_pipeline.retry_task,
            retry_video_size=self.api_jobs.retry_video_size,
        )
        self.pipeline_enqueue = JobCenter(
            self.pipeline_conn, self.pipeline, self.telegram_source
        )
        self.pipeline.job_center = PipelineJobs(
            self.pipeline_enqueue.enqueue_metadata_scrape,
            self.pipeline_enqueue.enqueue_share_scan,
            self.pipeline_enqueue.enqueue_episode_metadata,
        )
        self.job_pipeline.job_center = PipelineJobs(
            self.jobs.enqueue_metadata_scrape,
            self.jobs.enqueue_share_scan,
            self.jobs.enqueue_episode_metadata,
        )
        self.api_pipeline.job_center = PipelineJobs(
            self.api_jobs.enqueue_metadata_scrape,
            self.api_jobs.enqueue_share_scan,
            self.api_jobs.enqueue_episode_metadata,
        )
        self.bot_pipeline = PipelineEngine(
            self.bot_conn, SubscriptionRepo(self.bot_conn), CloudDriveRepo(self.bot_conn),
            self.config, self.tmdb_client, self.notify_router,
        )
        bot_jobs = JobCenter(self.bot_conn, self.bot_pipeline, self.telegram_source)
        self.bot_pipeline.job_center = PipelineJobs(
            bot_jobs.enqueue_metadata_scrape, bot_jobs.enqueue_share_scan, bot_jobs.enqueue_episode_metadata,
        )
        self.telegram_bot = TelegramBotInbox(self, self.bot_conn, pipeline=self.bot_pipeline)

    def _make_tmdb(self) -> Optional[TMDBClient]:
        key = CredentialStore.get("tmdb.api_key")
        if not key:
            return None
        proxy = self.http_proxy if self.config.tmdbUseProxy else None
        return TMDBClient(key, proxy, self.config.tmdbAPIBaseURL)

    def subscription_application(self) -> SubscriptionCommands:
        """Resolve the request's catalog and the current enqueue facade."""
        return SubscriptionCommands(self.db_conn.connection())

    def library(self) -> LibraryInventory:
        return LibraryInventory(self.db_conn.connection(), lambda: self.config)

    def subscription_queries(self) -> SubscriptionQueries:
        return SubscriptionQueries(self.db_conn.connection(), lambda: self.config)

    def subscription_detail(self, subscription_id: str) -> dict | None:
        return self.subscription_queries().detail(
            subscription_id, jobs=self.job_read_model,
            prewarm_state=self.api_pipeline.resources.prewarm_state,
            refresh_state=self.api_pipeline.resource_refresh_state,
        )

    async def bootstrap(self) -> None:
        try:
            await self.telegram_source.restore()
        except Exception as exc:
            # Telegram is an optional source and must never prevent the main
            # PanSou/115 pipeline from starting.
            logger.warning("Telegram session restore failed: %s", redact_sensitive(str(exc)))
        # 这里不再抄一份给状态面板。抄下来的那份只有开机这一次会写，代理过一会儿
        # 恢复了、后面每次同步前的 ``restore`` 都成功了，面板上还挂着开机那句红字。
        # 面板改读 ``telegram_source.restore_error``——同步走的是同一个字段。
        if env_setting("DISABLE_WORKER").lower() not in {"1", "true", "yes"}:
            self.pipeline.start()
            self.jobs.start()
            self.telegram_bot.start()
            self.scheduler.start()

    def reload_config(self) -> None:
        self.config = AppConfig.load()
        self.http_proxy = self.config.httpProxy
        log_buffer_handler.resize(self.config.logBufferSize)
        self.tmdb_client = self._make_tmdb()
        self.notify_router.proxy = self.http_proxy
        self.pipeline.reload(self.config, self.tmdb_client)
        self.job_pipeline.reload(self.config, self.tmdb_client)
        self.scheduler_pipeline.reload(self.config, self.tmdb_client)
        self.api_pipeline.reload(self.config, self.tmdb_client)
        self.bot_pipeline.reload(self.config, self.tmdb_client)
        self.telegram_bot.reload()

    async def close(self) -> None:
        async with AsyncExitStack() as cleanup:
            for conn in (self.api_fallback_conn, self.pipeline_conn, self.telegram_conn,
                         self.job_conn, self.bot_conn, self.scheduler_conn):
                cleanup.callback(conn.close)
            for stop in (self.telegram_source.close, self.jobs.stop, self.pipeline.stop,
                         self.telegram_bot.stop, self.scheduler.stop):
                cleanup.push_async_callback(stop)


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

    async def bootstrap(self) -> None:
        # A retained startup callback must always use this lifespan's owners.
        await self.initialize().bootstrap()

    async def close(self) -> None:
        if self._instance is not None:
            instance, self._instance = self._instance, None
            await instance.close()
