"""The new task, native output envelope and identity binding commit together."""
import json
import sqlite3

from app.application.pipeline_delivery_context import DeliveryContextError,FrozenDeliveryContext,freeze_episode_context
from app.contracts.episode_identity import CoordinateQuery,ResolutionStatus,utc_stamp
from app.services.episode_eligibility import subscription_wants_task
from .resolver import EpisodeResolver
from .store import EpisodeIdentityStore


def initialize_task_identity(conn: sqlite3.Connection,task_id: str,context: FrozenDeliveryContext) -> FrozenDeliveryContext:
    if not conn.in_transaction:
        raise RuntimeError('episode_task_creation_requires_transaction')
    from . import EXECUTION_SUPPORTED
    store=EpisodeIdentityStore(conn)
    if context.media_kind != "tv":
        return context
    # A cancelled task retains its request coordinates even when its canonical
    # output changes. Match the demand inside the new task's transaction.
    rematches = conn.execute("""
        SELECT pending.task_id FROM pipeline_task current
        JOIN pipeline_task prior ON prior.subscription_id=current.subscription_id
            AND prior.tmdb_id=current.tmdb_id AND prior.season=current.season AND prior.episode=current.episode
        JOIN episode_mapping_rematch pending ON pending.task_id=prior.id AND pending.subscription_id=current.subscription_id
        WHERE current.id=? AND prior.state='cancelled' AND pending.state='pending'
        ORDER BY pending.task_id""", (task_id,)).fetchall()
    row = None
    if EXECUTION_SUPPORTED and store.execution_enabled():
        row = conn.execute("""SELECT s.*, x.state execution_state FROM episode_external_series e
            JOIN episode_series s ON s.id=e.series_id LEFT JOIN episode_execution_scope x ON x.series_id=s.id
            WHERE e.tmdb_id=?""", (context.tmdb_id,)).fetchone()
    if row is None or row["execution_state"] is None:
        if rematches:
            raise DeliveryContextError("episode_output_not_ready")
        return context
    if row["execution_state"] != "enabled" or not row["primary_tmdb_id"]:
        raise DeliveryContextError("episode_output_not_ready" if rematches else "identity_work_not_ready")
    if rematches and not subscription_wants_task(conn, task_id):
        raise DeliveryContextError("episode_output_not_ready")
    result=EpisodeResolver(conn).resolve_coordinates(CoordinateQuery(row['id'],(context.episode,),context.season,
        mode='native',source_tmdb_id=context.tmdb_id))
    if result.status!=ResolutionStatus.RESOLVED or len(result.matches)!=1 or result.snapshot_id is None:
        raise DeliveryContextError('episode_output_not_ready')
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
    if rematches:
        prior_ids = [item["task_id"] for item in rematches]
        stamp = utc_stamp()
        conn.executemany("UPDATE episode_mapping_rematch SET state='queued',updated_at=? WHERE task_id=? AND state='pending'",
                         [(stamp, prior_id) for prior_id in prior_ids])
        store.record_event(row["id"], "episode_demand_rematched", {"taskId": task_id, "previousTaskIds": prior_ids})
    return frozen
