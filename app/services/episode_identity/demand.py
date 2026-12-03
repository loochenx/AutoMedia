"""Bind a native subscription coordinate to exactly one current V2 output."""

import json
import sqlite3

from app.application.pipeline_delivery_context import (
    DeliveryContextError,
    FrozenDeliveryContext,
    FrozenDeliveryContextV2,
    freeze_episode_context,
)
from app.contracts.episode_identity import (
    CoordinateQuery,
    EpisodeIdentityError,
    NativeCoordinate,
    ResolutionStatus,
    utc_stamp,
)
from .resolver import EpisodeResolver
from .store import EpisodeIdentityStore


class DemandUnresolved(DeliveryContextError):
    def __init__(self, reason: str):
        super().__init__("episode_output_not_ready")
        self.reason = reason


def bind_demand(
    conn: sqlite3.Connection, task_id: str, base: FrozenDeliveryContext
) -> FrozenDeliveryContextV2:
    store = EpisodeIdentityStore(conn)
    request = NativeCoordinate(base.tmdb_id, base.season, base.episode)
    series_id = store.register_series(request.tmdb_id)
    series = conn.execute("SELECT * FROM episode_series WHERE id=?", (series_id,)).fetchone()
    snapshot = conn.execute(
        "SELECT manifest_json FROM episode_index_snapshot WHERE id=?",
        (series["active_snapshot_id"],),
    ).fetchone()
    # A subscription already names a native TMDB coordinate. This snapshot
    # makes no claim about absolute numbers, other works, or missing episodes.
    if snapshot is None or json.loads(snapshot[0]).get("nativeOnly"):
        count = conn.execute(
            "SELECT count(*) FROM episode_external_series WHERE series_id=?", (series_id,)
        ).fetchone()[0]
        if count != 1 or series["primary_tmdb_id"] != request.tmdb_id:
            raise DemandUnresolved("native_namespace_not_confirmed")
        try:
            prior = conn.execute(
                "SELECT state FROM episode_external_alias WHERE tmdb_id=? AND season=? AND episode=?",
                (request.tmdb_id, request.season, request.episode),
            ).fetchone()
            if prior and prior["state"] != "active":
                raise DemandUnresolved("native_coordinate_withdrawn")
            store.register_native(request)
            if snapshot is not None and prior is None:
                conn.execute(
                    "DELETE FROM episode_source_projection WHERE series_id=?", (series_id,)
                )
        except EpisodeIdentityError as exc:
            raise DemandUnresolved(str(exc)) from exc
        if snapshot is None:
            store.publish(
                series_id,
                series["revision"],
                (),
                manifest={"nativeOnly": True},
                fetched_at=utc_stamp(),
            )
    resolved = EpisodeResolver(conn).resolve_coordinates(
        CoordinateQuery(
            series_id,
            (request.episode,),
            request.season,
            mode="native",
            source_tmdb_id=request.tmdb_id,
        )
    )
    if (
        resolved.status != ResolutionStatus.RESOLVED
        or len(resolved.matches) != 1
        or not resolved.snapshot_id
    ):
        raise DemandUnresolved(resolved.reason)
    match = resolved.matches[0]
    if match.output is None or len(match.episode_ids) != 1:
        raise DemandUnresolved("native_output_coordinate_missing")
    naming = json.loads(base.naming_json)
    if match.output.tmdb_id != request.tmdb_id:
        observation = conn.execute(
            """SELECT p.observation_json FROM episode_provider_head h
            JOIN episode_provider_snapshot p ON p.id=h.snapshot_id WHERE h.tmdb_id=?""",
            (match.output.tmdb_id,),
        ).fetchone()
        if observation:
            native = json.loads(observation[0])
        else:
            sub = conn.execute(
                "SELECT title,first_air_date FROM subscription WHERE kind='tv' AND tmdb_id=? ORDER BY id LIMIT 1",
                (match.output.tmdb_id,),
            ).fetchone()
            if sub is None:
                raise DemandUnresolved("primary_metadata_missing")
            native = dict(sub)
        naming = {
            **naming,
            "tmdb_id": match.output.tmdb_id,
            "title": native["title"],
            "first_air_date": native["first_air_date"],
        }
    policy = conn.execute(
        """SELECT s.resolution,s.quality FROM pipeline_task t JOIN subscription s ON s.id=t.subscription_id
                              WHERE t.id=?""",
        (task_id,),
    ).fetchone()
    if policy is None:
        raise DeliveryContextError("identity_task_missing")
    result = freeze_episode_context(
        conn,
        base,
        match.episode_ids[0],
        resolved.snapshot_id,
        output_naming=naming,
        quality_policy=dict(policy),
    )
    store.bind_task(task_id, match.episode_ids[0], resolved.snapshot_id)
    return result
