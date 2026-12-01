"""Aggregate catalog statistics without materializing public resource details."""

from collections import Counter
import sqlite3
import threading
from typing import Any

from app.domain import transfer_type_for_url
from app.file_work import READ_QUERY_PROGRESS_OPCODES, filesystem_work
from app.pipeline_store import iso, utcnow
from app.services.resource_health import health_is_current, resource_link_state


class ResourceCatalogStats:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    async def snapshot_async(self) -> dict[str, Any]:
        """HTTP aggregates own a read snapshot and never borrow a request connection."""

        def read(own: sqlite3.Connection, stop: threading.Event) -> dict[str, Any]:
            own.execute("PRAGMA query_only=ON")
            own.set_progress_handler(lambda: int(stop.is_set()), READ_QUERY_PROGRESS_OPCODES)
            own.execute("BEGIN")
            try:
                return ResourceCatalogStats(own).snapshot()
            finally:
                own.rollback()
                own.set_progress_handler(None, 0)

        return await filesystem_work(self.conn, lambda: None, read)

    def snapshot(self) -> dict[str, Any]:
        now = utcnow()

        # Functions belong only to this execution owner's connection and this
        # snapshot. They preserve Python's legacy ISO parsing/type inference.
        self.conn.create_function(
            "_ma_health_current", 1, lambda value: health_is_current(value, now), deterministic=True
        )
        self.conn.create_function(
            "_ma_transfer_type",
            1,
            lambda value: transfer_type_for_url(value or ""),
            deterministic=True,
        )
        try:
            groups = self.conn.execute(
                """WITH items AS (
                SELECT id,COALESCE(NULLIF(transfer_type,''),
                       CASE WHEN substr(share_url,1,8)='https://' OR substr(share_url,1,7)='http://' THEN 'share'
                            WHEN lower(substr(share_url,1,7))='magnet:' THEN 'magnet'
                            WHEN lower(substr(share_url,1,5))='ed2k:' THEN 'ed2k'
                            ELSE _ma_transfer_type(share_url) END) AS kind,
                       permanent_state,suspected_state,last_recheck_result FROM resource_item INDEXED BY resource_statistics_cover
              ), active_origins AS MATERIALIZED (
                SELECT origin.resource_id,
                    CASE WHEN COALESCE(NULLIF(origin.transfer_type,''),item.kind)!='share' THEN 'not_applicable'
                         WHEN NULLIF(health.expires_at,'') IS NULL OR _ma_health_current(health.expires_at)
                         THEN NULLIF(health.state,'') END AS state
                  FROM resource_origin origin JOIN items item ON item.id=origin.resource_id
                  LEFT JOIN resource_link_health health ON health.url_hash=origin.health_url_hash
                 WHERE origin.enabled!=0 AND (NULLIF(origin.stale_at,'') IS NULL OR origin.stale_at>?)
              ), summary AS (
                SELECT resource_id,COUNT(*) AS active_count,COUNT(state) AS checked,
                       SUM(state='ok') AS ok,SUM(state='bad') AS bad,
                       SUM(state='locked') AS locked,SUM(state='uncertain') AS uncertain
                  FROM active_origins GROUP BY resource_id
              )
              SELECT item.kind,COALESCE(item.permanent_state,'')!='' AS permanent,
                     COALESCE(item.suspected_state,'')!='' AS suspected,
                     COALESCE(summary.active_count,0)>0 AS active,
                     COALESCE(summary.ok,0)>0 AS ok,COALESCE(summary.bad,0)>0 AS bad,
                     COALESCE(summary.locked,0)>0 AS locked,COALESCE(summary.uncertain,0)>0 AS uncertain,
                     COALESCE(summary.checked,0)>(COALESCE(summary.ok,0)+COALESCE(summary.bad,0)+
                         COALESCE(summary.locked,0)+COALESCE(summary.uncertain,0)) AS other,
                     COUNT(*) AS n,SUM(item.last_recheck_result='restored') AS restored
                FROM items item LEFT JOIN summary ON summary.resource_id=item.id
                GROUP BY 1,2,3,4,5,6,7,8,9""",
                (iso(now),),
            ).fetchall()
        finally:
            for name, arity in [
                ("_ma_health_current", 1),
                ("_ma_transfer_type", 1),
            ]:
                self.conn.create_function(name, arity, None)
        states: Counter[str] = Counter()
        types: Counter[str] = Counter()
        count = restored = 0
        for row in groups:
            # Classify equivalent groups once, instead of calling Python from
            # SQLite for every resource and contending for the event loop GIL.
            active_states = {name for name in ("ok", "bad", "locked", "uncertain") if row[name]}
            if row["other"]:
                active_states.add("unsupported")
            state = resource_link_state(row["kind"], permanent=bool(row["permanent"]),
                                        suspected=bool(row["suspected"]), active_count=row["active"],
                                        active_states=active_states)
            states[state] += row["n"]
            types[row["kind"]] += row["n"]
            count += row["n"]
            restored += row["restored"] or 0
        origins = {
            row["provider"]: int(row["n"])
            for row in self.conn.execute(
                "SELECT provider,COUNT(*) AS n FROM resource_origin WHERE enabled=1 GROUP BY provider"
            )
        }
        queued = self.conn.execute(
            "SELECT COUNT(*) FROM resource_fetch_job WHERE state IN ('pending','running')"
        ).fetchone()[0]
        latest = self.conn.execute("""
            WITH published AS (
              SELECT origin.resource_id AS id,origin.published_at AS latest_at
                FROM resource_origin origin JOIN resource_item item ON item.id=origin.resource_id
               WHERE NULLIF(origin.published_at,'') IS NOT NULL
               ORDER BY origin.published_at DESC,origin.resource_id LIMIT 1
            ), unpublished AS (
              SELECT item.id,item.first_seen_at AS latest_at FROM resource_item item
               WHERE NOT EXISTS(SELECT 1 FROM resource_origin origin WHERE origin.resource_id=item.id
                                AND NULLIF(origin.published_at,'') IS NOT NULL)
               ORDER BY item.first_seen_at DESC,item.id LIMIT 1
            ), candidates AS (SELECT * FROM published UNION ALL SELECT * FROM unpublished)
            SELECT latest.id,latest.latest_at,
                   (SELECT origin.provider FROM resource_origin origin WHERE origin.resource_id=latest.id
                    ORDER BY NULLIF(origin.published_at,'') DESC,origin.enabled DESC,origin.last_seen_at DESC LIMIT 1) AS provider
              FROM candidates latest ORDER BY latest.latest_at DESC,latest.id LIMIT 1
        """).fetchone()
        telegram = self.conn.execute("SELECT MAX(last_synced_at) FROM telegram_channel").fetchone()[
            0
        ]
        return {
            "resourceCount": count,
            "availableCount": states.get("ok", 0),
            "uncheckedCount": states.get("unchecked", 0),
            "suspectedCount": states.get("suspected_invalid", 0),
            "permanentInvalidCount": states.get("permanent_invalid", 0),
            "transferTypeCounts": dict(types),
            "notCheckableCount": states.get("not_applicable", 0),
            "restoredCount": restored,
            "states": dict(states),
            "origins": origins,
            "fetchQueueDepth": int(queued),
            "latestResourceAt": latest["latest_at"] if latest else None,
            "latestResourceProvider": latest["provider"] if latest else None,
            "latestTelegramSyncAt": telegram,
        }
