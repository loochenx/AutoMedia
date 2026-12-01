"""Two-way schedule reconciliation; never cancels or replays external work."""

import sqlite3
import uuid
import json
from collections.abc import Mapping
from typing import Any

from app.contracts.episodes import AirState, schedule_state
from app.pipeline_store.common import iso, parse_iso, utcnow


PRE_TRANSFER = ("pending_search", "searching", "waiting_resource", "awaiting_selection", "pending_transfer")

ACTIVE_SUBSCRIPTION_SQL = """EXISTS (
    SELECT 1 FROM subscription sub
    WHERE sub.id=pipeline_task.subscription_id AND sub.enabled=1 AND sub.archived_at IS NULL
      AND sub.reconcile_token IS NULL
      AND (pipeline_task.media_kind='movie' OR (
          (sub.season=pipeline_task.season OR (sub.season IS NULL AND pipeline_task.season>0))
          AND pipeline_task.episode>=COALESCE(sub.start_episode,1)
      ))
)"""


def subscription_wants_task(conn: sqlite3.Connection, task_id: str) -> bool:
    return conn.execute(
        f"SELECT 1 FROM pipeline_task WHERE id=? AND {ACTIVE_SUBSCRIPTION_SQL}",
        (task_id,),
    ).fetchone() is not None


class EpisodeEligibility:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def state(self, tmdb_id: int, season: int, episode: int) -> AirState:
        row = self.conn.execute("""SELECT air_date FROM tmdb_episode_cache
            WHERE tmdb_id=? AND season=? AND episode=?""", (tmdb_id, season, episode)).fetchone()
        return schedule_state(row["air_date"] if row else None)

    def allow(self, task: Mapping[str, Any], *, owned: bool = False) -> bool:
        if (task.get("state") not in PRE_TRANSFER
                or str(task.get("completion_policy") or "").startswith("legacy_")):
            return True
        context=json.loads(task.get('delivery_context_json') or '{}')
        if context.get('schema')==2:
            from app.services.episode_identity.schedule import episode_air_state
            state=episode_air_state(self.conn,context['episode_identity_id'],context['output_tmdb_id'],
                                    context['output_season'],context['output_episode'])
        elif task["media_kind"] == "movie":
            row = self.conn.execute("SELECT release_date FROM subscription WHERE id=?", (task["subscription_id"],)).fetchone()
            state = schedule_state(row["release_date"] if row else None)
            if state == AirState.UNKNOWN:
                state = AirState.DUE
        else:
            state = self.state(int(task["tmdb_id"]), int(task["season"]), int(task["episode"]))
        reason = None if state == AirState.DUE else state.value
        previous = task.get("episode_hold_reason")
        lease = parse_iso(task.get("lease_until"))
        if not owned and lease and lease > utcnow():
            return reason is None
        if previous != reason:
            now = iso()
            with self.conn:
                row = self.conn.execute("""UPDATE pipeline_task
                    SET episode_hold_reason=?,episode_held_at=?,updated_at=?,
                        lease_until=CASE WHEN ? IS NULL THEN lease_until ELSE NULL END,
                        state=CASE WHEN ? IS NULL AND state IN ('searching','waiting_resource') THEN 'pending_search' ELSE state END,
                        next_run_at=CASE WHEN ? IS NULL THEN ? ELSE next_run_at END
                    WHERE id=? AND state IN ('pending_search','searching','waiting_resource','awaiting_selection','pending_transfer')
                    AND episode_hold_reason IS ? RETURNING *""",
                    (reason, now if reason else None, now, reason, reason, reason, now, task["id"], previous)).fetchone()
                if row is not None:
                    detail = ("播出日期未知，等待元数据确认" if state == AirState.UNKNOWN else
                              "尚未到计划播出日期，等待排期" if state == AirState.SCHEDULED else
                              "已到计划播出日期，恢复原处理阶段")
                    self.conn.execute("""INSERT INTO pipeline_event
                        (id,task_id,subscription_id,stage,from_state,to_state,level,detail,created_at)
                        VALUES (?,?,?,'schedule',?,?,'info',?,?)""",
                        (str(uuid.uuid4()), task["id"], task["subscription_id"], task["state"], row["state"], detail, now))
        return reason is None

    def reconcile(self, subscription_id: str) -> None:
        rows = self.conn.execute("""SELECT * FROM pipeline_task WHERE subscription_id=?
            AND completion_policy='asset_delivery_v1'
            AND state IN ('pending_search','searching','waiting_resource','awaiting_selection','pending_transfer')""",
            (subscription_id,)).fetchall()
        for row in rows:
            self.allow(dict(row))
