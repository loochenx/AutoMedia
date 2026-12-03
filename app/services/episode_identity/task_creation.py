"""The new task, native output envelope and identity binding commit together."""
import sqlite3

from app.application.pipeline_delivery_context import DeliveryContextError,FrozenDeliveryContext,FrozenDeliveryContextV2,validate_episode_binding
from app.contracts.episode_identity import utc_stamp
from app.contracts.episodes import AirState
from app.services.episode_eligibility import subscription_wants_task
from app.services.library_inventory import LibraryInventory
from .rematch import RematchAlreadyInLibrary, has_execution_evidence
from .demand import bind_demand
from .schedule import episode_air_state
from .store import EpisodeIdentityStore


def initialize_task_identity(conn: sqlite3.Connection, task_id: str, context: FrozenDeliveryContext,
                             inventory: LibraryInventory) -> FrozenDeliveryContext | None:
    if not conn.in_transaction:
        raise RuntimeError('episode_task_creation_requires_transaction')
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
    if rematches and not subscription_wants_task(conn, task_id):
        raise DeliveryContextError("episode_output_not_ready")
    if isinstance(context, FrozenDeliveryContextV2):
        # Replacing a failed source preserves its verified output and policy.
        if not conn.execute("SELECT 1 FROM episode_external_alias WHERE tmdb_id=? AND season=? AND episode=? AND episode_id=? AND state='active'",
                            (context.tmdb_id, context.season, context.episode, context.episode_identity_id)).fetchone():
            raise DeliveryContextError("episode_output_not_ready")
        snapshot = conn.execute("""SELECT s.id FROM episode_index_snapshot s JOIN episode_identity e ON e.series_id=s.series_id
            WHERE e.id=? AND s.revision=? AND s.state='published'""", (context.episode_identity_id, context.mapping_revision)).fetchone()
        if not snapshot:
            raise DeliveryContextError("episode_output_not_ready")
        store.bind_task(task_id, context.episode_identity_id, snapshot[0])
        validate_episode_binding(conn, {"id":task_id}, context)
        frozen = context
    else:
        try:
            frozen = bind_demand(conn, task_id, context)
        except DeliveryContextError as exc:
            if rematches or exc.code != "episode_output_not_ready":
                raise
            from .cutover import hold_for_identity
            hold_for_identity(conn, task_id, context, "identity_coordinates_review", getattr(exc,"reason",exc.code))
            return None
    episode_id = frozen.episode_identity_id
    if rematches:
        if any(has_execution_evidence(conn, prior["task_id"]) for prior in rematches):
            raise DeliveryContextError("identity_rematch_execution_evidence")
        file = inventory.local_reader().verified_episode_file(context.tmdb_id, episode_id)
        if file:
            if file["episode_id"] != episode_id:
                raise DeliveryContextError("identity_inventory_unverified")
            policy = conn.execute("""SELECT resolution,quality,best_version FROM subscription WHERE id=(
                SELECT subscription_id FROM pipeline_task WHERE id=?)""", (task_id,)).fetchone()
            if policy["best_version"] or policy["resolution"] or policy["quality"]:
                raise DeliveryContextError("identity_rematch_quality_unverified")
            raise RematchAlreadyInLibrary(store.conn.execute("SELECT series_id FROM episode_identity WHERE id=?", (episode_id,)).fetchone()[0], file)
        if episode_air_state(conn, episode_id, frozen.output_tmdb_id, frozen.output_season, frozen.output_episode) != AirState.DUE:
            raise DeliveryContextError("identity_rematch_air_date_pending")
    if rematches:
        prior_ids = [item["task_id"] for item in rematches]
        stamp = utc_stamp()
        conn.executemany("UPDATE episode_mapping_rematch SET state='queued',updated_at=? WHERE task_id=? AND state='pending'",
                         [(stamp, prior_id) for prior_id in prior_ids])
        store.record_event(conn.execute("SELECT series_id FROM episode_identity WHERE id=?",(episode_id,)).fetchone()[0], "episode_demand_rematched", {"taskId": task_id, "previousTaskIds": prior_ids})
    return frozen
