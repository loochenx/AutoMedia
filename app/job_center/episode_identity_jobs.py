"""Acquire provider facts in the resources lane; file work owns its connection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from collections.abc import Callable
import asyncio
import sqlite3
import threading

from app.contracts.episode_identity import EpisodeIdentityError, digest
from app.contracts.episode_metadata import MAX_METADATA_AGE, ProviderSnapshot
from app.file_work import filesystem_work
from app.pipeline_store import iso, utcnow
from app.services.episode_identity.inventory_backfill import InventoryBackfillPage, backfill_inventory_page
from app.services.episode_identity.metadata import EpisodeMetadataProvider, collect_metadata
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from app.services.episode_identity.rematch import due_rematches
from .constants import _JobDeferred, _CancelledAtCheckpoint, _json
from .store import JobStore
from app.services.episode_identity.source_projection import SourceProjectionPage, due_origins_sql, project_source_page


def _season_count_drift(value: ProviderSnapshot) -> tuple[str, str] | None:
    """Diagnose a count-only disagreement; never alter provider facts or publication."""
    if (not value.seasons_known or not any(s.season > 0 for s in value.seasons)
            or value.groups_error or not all(g.complete for g in value.groups)):
        return None
    identifiers: set[int] = set()
    mismatch = []
    for season in sorted(value.seasons, key=lambda s: s.season):
        actual = len(season.episodes)
        if not season.rows_observed or season.raw_count != actual or season.expected_count is None:
            return None
        for episode in season.episodes:
            if not episode.provider_id or episode.provider_id in identifiers:
                return None
            identifiers.add(episode.provider_id)
        if season.expected_count != actual:
            # Compare stable coordinates/IDs, not retrieval timestamps or translated titles.
            mismatch.append((season.season, season.expected_count, actual,
                             sorted((e.native.episode, e.provider_id) for e in season.episodes)))
    if not mismatch:
        return None
    number, expected, actual, _ = mismatch[0]
    extra = f'（共 {len(mismatch)} 季不一致）' if len(mismatch) > 1 else ''
    return digest(mismatch), f'TMDB 第 {number} 季总表为 {expected} 集，分季明细为 {actual} 集{extra}'


def _count_drift_retry(job: dict, signature: str) -> tuple[int, timedelta]:
    # The job can already have hundreds of attempts for other reasons. Its
    # lifetime attempt_count is not evidence about a newly observed mismatch.
    previous = (_json(job.get('metadata_json'))
                if job.get('failure_code') == 'episode_metadata_count_mismatch' else {})
    if previous.get('countDriftSignature') == signature:
        return 0, MAX_METADATA_AGE
    prior = previous.get('countDriftShortChecks', 0)
    count = 1 + (prior if type(prior) is int and 0 <= prior <= 5 else 0)
    # Even an oscillating upstream should not trigger a full fetch every minute.
    return min(count, 5), timedelta(minutes=min(15, 2**(count - 1)))


def enqueue_metadata_job(jobs: JobStore,tmdb_id: int,source: str='scheduled') -> dict:
    if type(tmdb_id) is not int or not 0<tmdb_id<2**63:raise ValueError('metadata_job_target_invalid')
    return jobs.enqueue(module='resources',kind='episode_metadata_sync',title='同步剧集编号资料',source=source,
        target_type='episode_tmdb',target_id=str(tmdb_id),mode='identity_metadata',priority=35,
        progress_unit='季',indeterminate=True)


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
          WHERE (p.id IS NULL OR p.complete=0 OR p.fetched_at<=? OR EXISTS(
            SELECT 1 FROM episode_external_series member JOIN episode_series s ON s.id=member.series_id
            JOIN episode_index_snapshot idx ON idx.id=s.active_snapshot_id
            WHERE member.tmdb_id=t.tmdb_id AND json_extract(idx.manifest_json,'$.schema')=2
              AND NOT EXISTS(SELECT 1 FROM episode_index_derivation d WHERE d.snapshot_id=idx.id AND d.protocol=1)))
            AND NOT EXISTS(SELECT 1 FROM job_run j WHERE j.kind='episode_metadata_sync'
              AND j.target_type='episode_tmdb' AND j.target_id=CAST(t.tmdb_id AS TEXT)
              AND j.state IN ('queued','running','waiting_user','waiting_retry'))
            AND NOT EXISTS(SELECT 1 FROM job_run j WHERE j.kind='episode_metadata_sync'
              AND j.target_type='episode_tmdb' AND j.target_id=CAST(t.tmdb_id AS TEXT)
              AND j.state IN ('failed','cancelled') AND j.updated_at>?)
          ORDER BY COALESCE(p.fetched_at,''),t.tmdb_id LIMIT 25""",(cutoff,cutoff)).fetchall()
        identifiers=[]
        for row in rows:
            result=enqueue_metadata_job(self.dependencies.jobs,row['tmdb_id'])
            identifiers.append(result['job']['id'])
        identifiers.extend(self.enqueue_source_due(current))
        identifiers.extend(self.enqueue_inventory_due(current))
        for task_id in due_rematches(self.dependencies.conn, current):
            job = self.dependencies.jobs.enqueue(module="system", kind="episode_mapping_rematch", title="剧集编号重新匹配",
                source="scheduled", target_type="pipeline_task", target_id=task_id, priority=45)
            identifiers.append(job["job"]["id"])
        return identifiers

    def enqueue_inventory_due(self, now: datetime) -> list[str]:
        """Follow published generations even when periodic scans are disabled."""
        deps = self.dependencies
        rows = deps.conn.execute('''SELECT r.id,s.id scan_id FROM asset_root r
            JOIN asset_scan s ON s.id=r.published_scan_id AND s.root_id=r.id
            LEFT JOIN episode_inventory_backfill b ON b.root_id=r.id
            WHERE EXISTS (SELECT 1 FROM episode_external_series)
            AND r.health='healthy' AND s.status='published' AND s.binding_version=r.binding_version
            AND s.base_change_seq=r.change_seq AND s.finished_at>? AND s.finished_at<=?
            AND NOT EXISTS (SELECT 1 FROM asset_scan_issue i WHERE i.scan_id=s.id)
            AND (b.scan_id IS NULL OR b.scan_id!=s.id OR b.completed_at IS NULL)
            AND NOT EXISTS (SELECT 1 FROM job_run j WHERE j.kind='episode_inventory_backfill'
                AND j.target_type='asset_root' AND j.target_id=r.id AND (j.state IN('queued','running','waiting_retry')
                OR j.state IN('failed','cancelled') AND j.updated_at>?
                   AND json_extract(j.metadata_json,'$.scanId')=s.id))
            ORDER BY s.finished_at,r.id LIMIT 5''', (iso(now-timedelta(minutes=30)), iso(now), iso(now-timedelta(minutes=10)))).fetchall()
        return [deps.jobs.enqueue(module='system',kind='episode_inventory_backfill',title='核对库存剧集身份',
            source='scheduled',target_type='asset_root',target_id=row['id'],mode='identity_inventory',priority=40,
            metadata={'scanId':row['scan_id']},progress_unit='文件',indeterminate=True)['job']['id'] for row in rows]

    async def project_inventory(self, job: dict) -> None:
        deps = self.dependencies
        scan_id = _json(job['metadata_json']).get('scanId')
        if job.get('target_type') != 'asset_root' or not isinstance(scan_id, str):
            raise ValueError('identity_inventory_job_invalid')

        def project(own: sqlite3.Connection, stop: threading.Event) -> InventoryBackfillPage:
            def checkpoint() -> None:
                if stop.is_set():
                    raise InterruptedError('identity_inventory_cancelled')
            own.set_progress_handler(lambda: int(stop.is_set()), 10000)
            return backfill_inventory_page(own, job['target_id'], scan_id, checkpoint=checkpoint)

        try:
            page = await filesystem_work(deps.conn, lambda: deps.checkpoint(job['id']), project)
        except EpisodeIdentityError as exc:
            if str(exc) != 'identity_inventory_scan_changed':
                raise
            deps.jobs.finish(job['id'], 'succeeded', '扫描已变化，等待核对当前扫描')
            raise _JobDeferred from None
        previous = _json(job['metadata_json'])
        deps.jobs.update_metadata(job['id'], {'scanId': scan_id, 'scanned': int(previous.get('scanned', 0))+page.scanned,
                                               'recorded': int(previous.get('recorded', 0))+page.recorded})
        if page.remaining:
            deps.jobs.finish(job['id'], 'waiting_retry', '已保存当前进度，继续核对下一页', next_run_at=iso(utcnow()+timedelta(seconds=1)))
            raise _JobDeferred

    def enqueue_source_projection(self,series_id: str) -> str:
        result=self.dependencies.jobs.enqueue(module='resources',kind='episode_source_projection',title='核对资源剧集身份',
            source='scheduled',target_type='episode_series',target_id=series_id,mode='identity_sources',priority=30,
            progress_unit='来源',indeterminate=True)
        return result['job']['id']

    def enqueue_source_due(self,now: datetime) -> list[str]:
        cutoff=iso(now-timedelta(hours=6))
        rows=self.dependencies.conn.execute(f'''SELECT s.id FROM episode_series s
            LEFT JOIN episode_source_projection p ON p.series_id=s.id WHERE s.active_snapshot_id IS NOT NULL
            AND EXISTS(SELECT 1 FROM subscription sub JOIN episode_external_series e ON e.tmdb_id=sub.tmdb_id
                WHERE e.series_id=s.id AND sub.kind='tv' AND sub.enabled=1 AND sub.archived_at IS NULL)
            AND (p.series_id IS NULL OR p.index_revision!=s.revision OR p.completed_at IS NULL
                 OR EXISTS({due_origins_sql("s.id", "p.completed_at")}))
            AND NOT EXISTS(SELECT 1 FROM job_run j WHERE j.kind='episode_source_projection' AND j.target_type='episode_series'
                AND j.target_id=s.id AND (j.state IN('queued','running','waiting_user','waiting_retry')
                  OR j.state IN('failed','cancelled') AND j.updated_at>?)) ORDER BY s.updated_at,s.id LIMIT 25''',(cutoff,)).fetchall()
        return [self.enqueue_source_projection(row['id']) for row in rows]

    async def project_sources(self,job: dict) -> None:
        deps=self.dependencies
        if deps.conn.in_transaction:
            raise RuntimeError('source_projection_requires_idle_connection')
        if job.get('target_type')!='episode_series' or not isinstance(job.get('target_id'),str):
            raise ValueError('source_projection_target_invalid')
        deps.checkpoint(job['id'])
        def project(own: sqlite3.Connection,stop: threading.Event) -> SourceProjectionPage:
            def checkpoint():
                if stop.is_set():raise InterruptedError('source_projection_cancelled')
            own.set_progress_handler(lambda:int(stop.is_set()),1000)
            own.execute('BEGIN IMMEDIATE')
            try:
                result=project_source_page(own,job['target_id'],checkpoint=checkpoint)
                checkpoint();own.commit()
                return result
            finally:
                own.rollback();own.set_progress_handler(None,0)
        try:
            result=await filesystem_work(deps.conn,lambda:deps.checkpoint(job['id']),project)
        except EpisodeIdentityError as exc:
            if str(exc) != 'index_not_ready':
                raise
            self._defer(job,'episode_index_not_ready')
            return
        previous = _json(job['metadata_json'])
        totals = {
            key: int(previous.get(key, 0)) + getattr(result, key)
            for key in ('processed', 'statements', 'issues', 'woken', 'missing', 'unavailable')
        }
        deps.jobs.update_metadata(job['id'], totals)
        if result.remaining:
            deps.jobs.finish(job['id'],'waiting_retry','本页核对完成，继续下一页',next_run_at=iso(utcnow()+timedelta(seconds=1)))
            raise _JobDeferred
        if not totals['issues']:
            deps.jobs.finish(job['id'], 'succeeded', '资源剧集身份核对完成')
            return
        counts = (
            ('缺少集号', totals['missing']),
            ('来源不可用', totals['unavailable']),
            ('其他编号问题', totals['issues'] - totals['missing'] - totals['unavailable']),
        )
        reasons = '，'.join(f'{label} {count} 条' for label, count in counts if count)
        deps.jobs.finish(job['id'], 'succeeded',
                         f"已核对 {totals['processed']} 条来源，跳过 {totals['issues']} 条（{reasons}）",
                         stage='source_issues')

    def _defer(self, job: dict, code: str, *, detail: str | None = None,
               interval: timedelta | None = None) -> None:
        attempt = max(0, int(job.get('attempt_count') or 1) - 1)
        delay = interval or timedelta(seconds=min(21600, 60 * 2**min(9, attempt)))
        self.dependencies.jobs.finish(
            job['id'], 'waiting_retry', detail or '编号资料尚未补齐，稍后继续',
            failure_code=code, failure_detail=detail, next_run_at=iso(utcnow() + delay),
        )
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
        complete = value.complete
        drift = None if complete else _season_count_drift(value)
        metadata: dict[str, object] = {'tmdbId': tmdb_id, 'observationId': identifier, 'complete': complete}
        interval = None
        if drift:
            short_checks, interval = _count_drift_retry(job, drift[0])
            metadata.update(countDriftSignature=drift[0], countDriftShortChecks=short_checks)
        deps.jobs.update_metadata(job['id'], metadata)
        series=deps.conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=?',(tmdb_id,)).fetchone()
        if series:
            self.enqueue_source_projection(series['series_id'])
        if drift:
            self._defer(job, 'episode_metadata_count_mismatch', detail=drift[1] + '，稍后自动复核',
                        interval=interval)
        if not complete:
            self._defer(job,'episode_metadata_incomplete')
        deps.jobs.finish(job['id'],'succeeded','已保存编号资料并发布逐集索引')
