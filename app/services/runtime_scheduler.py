"""Runtime-owned, database-only scheduling. Workers own external and file I/O."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Protocol

from croniter import croniter

from app.update_channel import draining
from app.pipeline_store import iso, parse_iso, utcnow
from app.services.telegram_source import INCREMENTAL_SYNC_INTERVAL

logger = logging.getLogger("runtime.scheduler")


def next_local_cron(cron_expression: str, now: datetime | None = None) -> datetime:
    current = now or datetime.now().astimezone()
    following = croniter(cron_expression, current).get_next(datetime)
    return following if following.tzinfo else following.replace(tzinfo=current.tzinfo)


class DueSchedule(Protocol):
    def enqueue_due(self, now: datetime | None = None) -> object: ...


class DueFollowup(Protocol):
    def enqueue_due(self) -> object: ...


class SchedulerJobs(Protocol):
    @property
    def asset_catalog(self) -> DueSchedule: ...
    @property
    def episode_identity_jobs(self) -> DueSchedule: ...
    @property
    def video_size_maintenance(self) -> DueSchedule: ...
    @property
    def delivery_size_intents(self) -> DueFollowup: ...
    def enqueue_automation(self, automation_id: str, source: str) -> dict: ...
    def enqueue_telegram_sync(self, channel_id: str, mode: str, source: str = "manual") -> dict: ...
    def enqueue_runtime_maintenance(self) -> dict: ...
    def enqueue_resource_reparse(self) -> dict: ...


class RuntimeScheduler:
    """One scheduling task per runtime; each tick only reads facts and enqueues."""

    INTERVAL_SECONDS = 30

    def __init__(self, conn: sqlite3.Connection, jobs: SchedulerJobs):
        self.conn = conn
        self.jobs = jobs
        self.task: asyncio.Task[None] | None = None
        self.closed = True
        self._maintenance_enqueued_at: datetime | None = None

    def start(self) -> None:
        if self.task and not self.task.done():
            return
        self.closed = False
        self.task = asyncio.create_task(self.run(), name="runtime-scheduler")

    async def stop(self) -> None:
        self.closed = True
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        self.task = None

    def tick(self, now: datetime | None = None) -> None:
        if draining():
            return
        current = now or utcnow()
        for name in (
            "asset_catalog",
            "episode_identity_jobs",
            "video_size_maintenance",
            "delivery_size_intents",
        ):
            try:
                followup = getattr(self.jobs, name)
                if name in {"asset_catalog", "episode_identity_jobs", "video_size_maintenance"}:
                    followup.enqueue_due(current)
                else:
                    followup.enqueue_due()
            except Exception:
                logger.exception("Local scheduling failed: %s", name)
        for row in self.conn.execute(
            "SELECT * FROM automation_schedule WHERE enabled=1"
        ).fetchall():
            next_run = parse_iso(row["next_run_at"])
            if next_run and current < next_run:
                continue
            try:
                following = next_local_cron(row["cron"])
                self.jobs.enqueue_automation(row["id"], "scheduled")
                with self.conn:
                    self.conn.execute(
                        "UPDATE automation_schedule SET last_run_at=?,next_run_at=?,updated_at=? WHERE id=?",
                        (iso(current), iso(following), iso(), row["id"]),
                    )
            except Exception:
                logger.exception("Automation enqueue failed: %s", row["id"])
        try:
            if self.conn.execute("SELECT 1 FROM resource_parse_state WHERE complete=0 LIMIT 1").fetchone():
                self.jobs.enqueue_resource_reparse()
            periodic_due = self._maintenance_enqueued_at is None or (
                current - self._maintenance_enqueued_at >= timedelta(minutes=5)
            )
            pending_notice = self.conn.execute(
                """SELECT 1 FROM pipeline_task
                   WHERE state='completed' AND notified_at IS NULL AND notice_attempted_at IS NULL AND history_hidden_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM telegram_notice_backoff WHERE retry_at > ?)
                     AND completion_policy IN ('legacy_emby','legacy_dual','asset_delivery_v1')
                     AND (completion_policy!='asset_delivery_v1' OR asset_delivery_status='delivered')
                   LIMIT 1""", (iso(current),)
            ).fetchone()
            if periodic_due or pending_notice:
                self.jobs.enqueue_runtime_maintenance()
                self._maintenance_enqueued_at = current
        except Exception:
            logger.exception("Runtime maintenance enqueue failed")
        try:
            rows = self.conn.execute(
                """SELECT id FROM telegram_channel
                   WHERE enabled=1 AND access_state IN ('available','retrying')
                     AND (last_synced_at IS NULL OR last_synced_at<=?)
                     AND (next_retry_at IS NULL OR next_retry_at<=?)
                     AND NOT EXISTS (SELECT 1 FROM telegram_recent_index_channel recent
                         WHERE recent.channel_id=telegram_channel.id AND recent.state IN ('pending','running'))
                   ORDER BY COALESCE(last_synced_at,created_at) LIMIT 10""",
                (iso(current - INCREMENTAL_SYNC_INTERVAL), iso(current)),
            ).fetchall()
            for row in rows:
                self.jobs.enqueue_telegram_sync(row["id"], "incremental", "scheduled")
        except Exception:
            logger.exception("Telegram scheduling failed")

    async def run(self) -> None:
        await asyncio.sleep(2)
        while not self.closed:
            self.tick()
            await asyncio.sleep(self.INTERVAL_SECONDS)
