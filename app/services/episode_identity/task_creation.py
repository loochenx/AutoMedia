"""The new task, native output envelope and identity binding commit together."""
import json
import sqlite3
from datetime import datetime,timezone

from app.application.pipeline_delivery_context import DeliveryContextError,FrozenDeliveryContext,freeze_episode_context
from app.contracts.episode_identity import CoordinateQuery,ResolutionStatus
from .resolver import EpisodeResolver,MAX_METADATA_AGE
from .store import EpisodeIdentityStore


def initialize_task_identity(conn: sqlite3.Connection,task_id: str,context: FrozenDeliveryContext) -> FrozenDeliveryContext:
    if not conn.in_transaction:
        raise RuntimeError('episode_task_creation_requires_transaction')
    from . import EXECUTION_SUPPORTED
    store=EpisodeIdentityStore(conn)
    if context.media_kind!='tv' or not EXECUTION_SUPPORTED or not store.execution_enabled():
        return context
    row=conn.execute('''SELECT s.*,x.state execution_state FROM episode_external_series e
        JOIN episode_series s ON s.id=e.series_id LEFT JOIN episode_execution_scope x ON x.series_id=s.id
        WHERE e.tmdb_id=?''',(context.tmdb_id,)).fetchone()
    if row is None or row['execution_state']!='enabled' or not row['primary_tmdb_id']:
        raise DeliveryContextError('identity_work_not_ready')
    result=EpisodeResolver(conn).resolve_coordinates(CoordinateQuery(row['id'],(context.episode,),context.season,
        mode='native',source_tmdb_id=context.tmdb_id))
    if result.status!=ResolutionStatus.RESOLVED or len(result.matches)!=1 or result.snapshot_id is None:
        raise DeliveryContextError('episode_output_not_ready')
    snapshot=conn.execute('SELECT fetched_at FROM episode_index_snapshot WHERE id=?',(result.snapshot_id,)).fetchone()
    if not snapshot or datetime.now(timezone.utc)-datetime.fromisoformat(snapshot['fetched_at'])>MAX_METADATA_AGE:
        raise DeliveryContextError('identity_metadata_sync_required')
    observation=conn.execute('''SELECT p.observation_json FROM episode_provider_head h
        JOIN episode_provider_snapshot p ON p.id=h.snapshot_id WHERE h.tmdb_id=?''',(row['primary_tmdb_id'],)).fetchone()
    if observation is None:
        raise DeliveryContextError('identity_metadata_sync_required')
    native=json.loads(observation['observation_json'])
    naming={**json.loads(context.naming_json),'tmdb_id':row['primary_tmdb_id'],
            'title':native['title'],'first_air_date':native['first_air_date']}
    episode_id=result.matches[0].episode_ids[0]
    policy=conn.execute('''SELECT s.resolution,s.quality FROM subscription s JOIN pipeline_task t ON t.subscription_id=s.id
        WHERE t.id=?''',(task_id,)).fetchone()
    if policy is None:raise DeliveryContextError('identity_task_missing')
    frozen=freeze_episode_context(conn,context,episode_id,result.snapshot_id,output_naming=naming,
        quality_policy=dict(policy))
    store.bind_task(task_id,episode_id,result.snapshot_id)
    return frozen
