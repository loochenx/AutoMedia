"""Acquire provider facts in the resources lane; file work owns its connection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from collections.abc import Callable
import asyncio
import sqlite3
import threading

from app.contracts.episode_identity import EpisodeIdentityError
from app.file_work import filesystem_work
from app.pipeline_store import iso, utcnow
from app.services.episode_identity.metadata import EpisodeMetadataProvider, collect_metadata
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from .constants import _JobDeferred, _CancelledAtCheckpoint
from .store import JobStore


@dataclass(frozen=True)
class EpisodeIdentityJobDependencies:
    conn: sqlite3.Connection
    jobs: JobStore
    checkpoint: Callable[[str], None]
    provider: EpisodeMetadataProvider | None


class EpisodeIdentityJobs:
    def __init__(self, dependencies: EpisodeIdentityJobDependencies):
        self.dependencies=dependencies

    def enqueue_due(self, now: datetime | None = None) -> list[str]:
        """Only bounded SQL and durable enqueue; active/backoff jobs cannot starve later works."""
        current=now or utcnow()
        cutoff=iso(current-timedelta(hours=6))
        rows=self.dependencies.conn.execute("""WITH subscribed AS (
            SELECT DISTINCT tmdb_id FROM subscription WHERE kind='tv' AND enabled=1 AND archived_at IS NULL
          ), targets AS (
            SELECT tmdb_id FROM subscribed UNION
            SELECT member.tmdb_id FROM subscribed s JOIN episode_external_series own ON own.tmdb_id=s.tmdb_id
            JOIN episode_external_series member ON member.series_id=own.series_id
          ) SELECT t.tmdb_id FROM targets t
          LEFT JOIN episode_provider_head h ON h.tmdb_id=t.tmdb_id
          LEFT JOIN episode_provider_snapshot p ON p.id=h.snapshot_id
          WHERE (p.id IS NULL OR p.complete=0 OR p.fetched_at<=?)
            AND NOT EXISTS(SELECT 1 FROM job_run j WHERE j.kind='episode_metadata_sync'
              AND j.target_type='episode_tmdb' AND j.target_id=CAST(t.tmdb_id AS TEXT)
              AND j.state IN ('queued','running','waiting_user','waiting_retry'))
            AND NOT EXISTS(SELECT 1 FROM job_run j WHERE j.kind='episode_metadata_sync'
              AND j.target_type='episode_tmdb' AND j.target_id=CAST(t.tmdb_id AS TEXT)
              AND j.state IN ('failed','cancelled') AND j.updated_at>?)
          ORDER BY COALESCE(p.fetched_at,''),t.tmdb_id LIMIT 25""",(cutoff,cutoff)).fetchall()
        identifiers=[]
        for row in rows:
            result=self.dependencies.jobs.enqueue(
                module='resources',kind='episode_metadata_sync',title='同步剧集编号资料',source='scheduled',
                target_type='episode_tmdb',target_id=str(row['tmdb_id']),mode='identity_metadata',priority=35,
                progress_unit='季',indeterminate=True,
            )
            identifiers.append(result['job']['id'])
        return identifiers

    def _defer(self, job: dict, code: str) -> None:
        delay=min(21600,60*2**min(9,max(0,int(job.get('attempt_count') or 1)-1)))
        self.dependencies.jobs.finish(job['id'],'waiting_retry','编号资料尚未补齐，稍后继续',
                                      failure_code=code,next_run_at=iso(utcnow()+timedelta(seconds=delay)))
        raise _JobDeferred

    async def execute(self, job: dict) -> None:
        deps=self.dependencies
        if deps.conn.in_transaction:
            raise RuntimeError('metadata_job_requires_idle_connection')
        if job.get('target_type')!='episode_tmdb' or not str(job.get('target_id') or '').isdigit():
            raise ValueError('metadata_job_target_invalid')
        tmdb_id=int(job['target_id'])
        if tmdb_id<1:
            raise ValueError('metadata_job_target_invalid')
        deps.checkpoint(job['id'])
        if deps.provider is None:
            deps.jobs.finish(job['id'],'waiting_user','请配置 TMDB 后重试编号资料同步',failure_code='tmdb_not_configured')
            return
        deps.jobs.progress(job['id'],'metadata','正在读取剧集编号资料',indeterminate=True)
        head=deps.conn.execute('SELECT revision FROM episode_provider_head WHERE tmdb_id=?',(tmdb_id,)).fetchone()
        expected=head['revision'] if head else 0
        try:
            value=await collect_metadata(deps.provider,tmdb_id,lambda:deps.checkpoint(job['id']))
        except (asyncio.CancelledError, _CancelledAtCheckpoint):
            raise
        except Exception:
            self._defer(job,'episode_metadata_sync_failed')
            return
        deps.checkpoint(job['id'])

        def save(own: sqlite3.Connection, stop: threading.Event) -> str:
            own.set_progress_handler(lambda:int(stop.is_set()),1000)
            own.execute('BEGIN IMMEDIATE')
            try:
                identifier=EpisodeMetadataStore(own).save(value,expected_revision=expected)
                publish_observations(own,tmdb_id)
                if stop.is_set():
                    raise InterruptedError('metadata_save_cancelled')
                own.commit()
                return identifier
            finally:
                own.rollback()
                own.set_progress_handler(None,0)
        try:
            identifier=await filesystem_work(deps.conn,lambda:deps.checkpoint(job['id']),save)
        except EpisodeIdentityError:
            self._defer(job,'episode_metadata_revision_changed')
            return
        deps.checkpoint(job['id'])
        deps.jobs.update_metadata(job['id'],{'tmdbId':tmdb_id,'observationId':identifier,'complete':value.complete})
        if not value.complete:
            self._defer(job,'episode_metadata_incomplete')
        deps.jobs.finish(job['id'],'succeeded','已保存编号资料并发布逐集索引')

