"""One file delivery stage with explicit persistence and metadata capabilities."""

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.application.pipeline_asset_delivery import deliver_pipeline_asset
from app.application.pipeline_delivery_context import frozen_output_task
from app.config import AppPaths
from app.pipeline_store import PipelineStore

logger = logging.getLogger("pipeline")


@dataclass(frozen=True)
class DeliveryDependencies:
    conn: sqlite3.Connection
    store: PipelineStore
    config: Any
    drives: Callable[[], list[dict]]
    metadata_enqueue: Callable[..., Any] | None


class DeliveryStage:
    def __init__(self, dependencies: DeliveryDependencies):
        self.dependencies = dependencies

    async def generate(self, task: dict) -> None:
        await self.deliver(task)

    async def deliver(self, task: dict) -> None:
        d = self.dependencies
        local_path = deliver_pipeline_asset(
            d.conn,
            task["id"],
            config_getter=lambda: d.config,
            drives_getter=d.drives,
            signing_key_path=AppPaths.STRM_KEY,
        )
        self.enqueue_metadata(d.store.get_task(task["id"]), local_path)

    def enqueue_metadata(self, task: dict, local_path: Path) -> None:
        task=frozen_output_task(task)
        enqueue = self.dependencies.metadata_enqueue
        tmdb_id = task.get("tmdb_id")
        if enqueue is None or not tmdb_id:
            return
        is_movie = task["media_kind"] == "movie"
        media_dir = local_path.parent if is_movie else local_path.parent.parent
        try:
            enqueue(
                tmdb_id=int(tmdb_id),
                kind="movie" if is_movie else "tv",
                media_dir=str(media_dir),
                source="pipeline",
            )
        except Exception:
            logger.exception("Enqueuing metadata scrape for %s failed", media_dir)
