import os
from typing import Optional

from app.config import AppConfig, CredentialStore
from app.db import CloudDriveRepo, Database, MediaServerRepo, NotifyChannelRepo, SubscriptionRepo
from app.job_center import JobCenter, JobReadModel
from app.services.notify import NotifyRouter
from app.services.pipeline import PipelineEngine
from app.services.telegram_source import TelegramSourceService
from app.services.tmdb import TMDBClient


class AppServices:
    def __init__(self):
        self.db_conn = Database.get_connection()
        self.db_cloud_repo = CloudDriveRepo(self.db_conn)
        self.db_media_repo = MediaServerRepo(self.db_conn)
        self.db_subscription_repo = SubscriptionRepo(self.db_conn)
        self.db_notify_repo = NotifyChannelRepo(self.db_conn)
        self.config = AppConfig.load()
        self.http_proxy = self.config.httpProxy
        self.tmdb_client: Optional[TMDBClient] = self._make_tmdb()
        self.notify_router = NotifyRouter(self.http_proxy, self.db_notify_repo)
        self.pipeline = PipelineEngine(
            self.db_conn,
            self.db_subscription_repo,
            self.db_cloud_repo,
            self.db_media_repo,
            self.config,
            self.tmdb_client,
            self.notify_router,
        )
        self.telegram_source = TelegramSourceService(
            self.db_conn, self.pipeline.resources
        )
        self.pipeline.telegram_source = self.telegram_source
        self.jobs = JobCenter(self.db_conn, self.pipeline, self.telegram_source)
        self.job_read_model = JobReadModel(
            self.db_conn, self.pipeline, self.jobs.store
        )
        self.pipeline.job_center = self.jobs

    def _make_tmdb(self) -> Optional[TMDBClient]:
        key = CredentialStore.get("tmdb.api_key")
        return TMDBClient(key, self.http_proxy) if key else None

    async def bootstrap(self) -> None:
        try:
            await self.telegram_source.restore()
        except Exception:
            # Telegram is an optional source and must never prevent the main
            # PanSou/115 pipeline from starting.
            pass
        if os.environ.get("MEDIAVAULT_DISABLE_WORKER", "").lower() not in {"1", "true", "yes"}:
            self.pipeline.start()
            self.jobs.start()

    def reload_config(self) -> None:
        self.config = AppConfig.load()
        self.http_proxy = self.config.httpProxy
        self.tmdb_client = self._make_tmdb()
        self.notify_router.proxy = self.http_proxy
        self.pipeline.reload(self.config, self.tmdb_client)
