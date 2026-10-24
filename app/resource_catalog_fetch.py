from __future__ import annotations
from dataclasses import dataclass
from typing import Callable
import sqlite3
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence

from app.domain import (
    normalize_title,
)
from app.pipeline_store import iso, utcnow
from app.services.resource_labels import (
    evidence_label as evidence_label,
    query_hash as _query_hash,
)


@dataclass(frozen=True)
class ResourceCatalogFetchDependencies:
    _origin_rows_for: Callable[..., Dict[str, List[Dict[str, Any]]]]
    _resource_public: Callable[..., Dict[str, Any]]


class ResourceCatalogFetch:
    def __init__(self, conn: sqlite3.Connection, dependencies: ResourceCatalogFetchDependencies):
        self.conn = conn
        self.dependencies = dependencies

    def query(
        self, provider: str, query: str, media_kind: str, season: int
    ) -> Optional[Dict[str, Any]]:
        digest = _query_hash(query, media_kind, season)
        row = self.conn.execute(
            "SELECT * FROM resource_query WHERE provider = ? AND query_hash = ?",
            (provider, digest),
        ).fetchone()
        return dict(row) if row else None

    def schedule_fetch(
        self,
        provider: str,
        query: str,
        media_kind: str,
        season: int,
        *,
        priority: int,
        reason: str,
        task_id: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        digest = _query_hash(query, media_kind, season)
        cached = self.query(provider, query, media_kind, season)
        if cached and not force and cached["expires_at"] > iso():
            return {
                "cached": True,
                "queryId": cached["id"],
                "jobId": None,
                "created": False,
                "externalQuery": False,
            }
        row = self.conn.execute(
            """SELECT * FROM resource_fetch_job WHERE provider = ? AND query_hash = ?
               AND state IN ('pending', 'running') LIMIT 1""",
            (provider, digest),
        ).fetchone()
        now = iso()
        job_id = row["id"] if row else str(uuid.uuid4())
        with self.conn:
            if not row:
                self.conn.execute(
                    """INSERT INTO resource_fetch_job
                       (id, provider, query_hash, query_text, media_kind, season,
                        priority, reason, state, next_run_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        job_id,
                        provider,
                        digest,
                        query,
                        media_kind,
                        int(season or 0),
                        int(priority),
                        reason,
                        now,
                        now,
                        now,
                    ),
                )
            elif int(priority) < int(row["priority"]):
                self.conn.execute(
                    "UPDATE resource_fetch_job SET priority = ?, updated_at = ? WHERE id = ?",
                    (int(priority), now, job_id),
                )
            if task_id:
                self.conn.execute(
                    """INSERT OR IGNORE INTO resource_fetch_waiter
                       (job_id, task_id, created_at) VALUES (?, ?, ?)""",
                    (job_id, task_id, now),
                )
        return {
            "cached": False,
            "queryId": cached["id"] if cached else None,
            "jobId": job_id,
            # A pre-existing active row will already make exactly one provider
            # request.  Callers can join it without spending another budget slot.
            "created": row is None,
            "externalQuery": row is None,
        }

    def has_active_fetch(
        self,
        provider: str,
        titles: Sequence[str],
        media_kind: str,
        season: int,
    ) -> bool:
        """Whether this media/season already has a coalesced provider request."""

        hashes = list(
            dict.fromkeys(
                _query_hash(title, media_kind, season) for title in titles if normalize_title(title)
            )
        )
        if not hashes:
            return False
        marks = ",".join("?" for _ in hashes)
        row = self.conn.execute(
            f"""SELECT 1 FROM resource_fetch_job
                WHERE provider = ? AND query_hash IN ({marks})
                  AND state IN ('pending', 'running') LIMIT 1""",
            (provider, *hashes),
        ).fetchone()
        return row is not None

    def acquire_fetch(self, lease_seconds: int = 90) -> Optional[Dict[str, Any]]:
        now = iso()
        row = self.conn.execute(
            """SELECT * FROM resource_fetch_job
               WHERE state = 'pending' AND (next_run_at IS NULL OR next_run_at <= ?)
                 AND (lease_until IS NULL OR lease_until <= ?)
               ORDER BY priority ASC, created_at ASC LIMIT 1""",
            (now, now),
        ).fetchone()
        if not row:
            return None
        lease = iso(utcnow() + timedelta(seconds=lease_seconds))
        with self.conn:
            changed = self.conn.execute(
                """UPDATE resource_fetch_job SET state = 'running', lease_until = ?,
                   updated_at = ? WHERE id = ? AND state = 'pending'""",
                (lease, now, row["id"]),
            )
        return dict(row) if changed.rowcount == 1 else None

    def finish_fetch(
        self,
        job: Dict[str, Any],
        state: str,
        count: int = 0,
        error_code: Optional[str] = None,
        retry_after: Optional[int] = None,
    ) -> str:
        now = utcnow()
        if state == "success":
            ttl = timedelta(hours=6) if count else timedelta(hours=2)
        elif error_code == "rate_limited":
            # Honor the provider's explicit Retry-After.  Without one, leave
            # a full 30-minute quiet period before the next automatic attempt.
            ttl = timedelta(seconds=max(60, int(retry_after or 1800)))
        else:
            ttl = timedelta(minutes=15)
        query_id = str(uuid.uuid4())
        existing = self.conn.execute(
            "SELECT id FROM resource_query WHERE provider = ? AND query_hash = ?",
            (job["provider"], job["query_hash"]),
        ).fetchone()
        if existing:
            query_id = existing["id"]
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_query
                   (id, provider, query_hash, query_text, media_kind, season, state,
                    result_count, error_code, requested_at, completed_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(provider, query_hash) DO UPDATE SET
                     state=excluded.state, result_count=excluded.result_count,
                     error_code=excluded.error_code, requested_at=excluded.requested_at,
                     completed_at=excluded.completed_at, expires_at=excluded.expires_at""",
                (
                    query_id,
                    job["provider"],
                    job["query_hash"],
                    job["query_text"],
                    job.get("media_kind"),
                    int(job.get("season") or 0),
                    state,
                    int(count),
                    error_code,
                    iso(now),
                    iso(now),
                    iso(now + ttl),
                ),
            )
            self.conn.execute(
                """UPDATE resource_fetch_job SET state = 'completed',
                   error_code = ?, lease_until = NULL, completed_at = ?, updated_at = ?
                   WHERE id = ?""",
                (error_code, iso(now), iso(now), job["id"]),
            )
        return query_id

    def query_id_for_job(self, job: Dict[str, Any]) -> str:
        row = self.conn.execute(
            "SELECT id FROM resource_query WHERE provider = ? AND query_hash = ?",
            (job["provider"], job["query_hash"]),
        ).fetchone()
        if row:
            return row["id"]
        return self.finish_fetch(job, "running", 0)

    def stats(self) -> Dict[str, Any]:
        rows = self.conn.execute(
            "SELECT * FROM resource_item ORDER BY last_seen_at DESC"
        ).fetchall()
        grouped_origins = self.dependencies._origin_rows_for([row["id"] for row in rows])
        items = [
            self.dependencies._resource_public(
                dict(row), origin_rows=grouped_origins.get(row["id"], [])
            )
            for row in rows
        ]
        origins = {
            row["provider"]: int(row["n"])
            for row in self.conn.execute(
                "SELECT provider, COUNT(*) AS n FROM resource_origin WHERE enabled = 1 GROUP BY provider"
            ).fetchall()
        }
        queued = self.conn.execute(
            "SELECT COUNT(*) AS n FROM resource_fetch_job WHERE state IN ('pending', 'running')"
        ).fetchone()["n"]
        states: Dict[str, int] = {}
        transfer_type_counts: Dict[str, int] = {}
        for item in items:
            states[item["linkState"]] = states.get(item["linkState"], 0) + 1
            kind = item.get("transferType") or "share"
            transfer_type_counts[kind] = transfer_type_counts.get(kind, 0) + 1
        latest = self.conn.execute(
            """WITH resource_latest AS (
                   SELECT item.id,
                          COALESCE(MAX(NULLIF(origin.published_at, '')),
                                   item.first_seen_at) AS latest_at
                     FROM resource_item item
                     LEFT JOIN resource_origin origin ON origin.resource_id = item.id
                    GROUP BY item.id
                 )
                 SELECT latest.id, latest.latest_at,
                        (SELECT origin.provider FROM resource_origin origin
                          WHERE origin.resource_id = latest.id
                          ORDER BY NULLIF(origin.published_at, '') DESC,
                                   origin.enabled DESC, origin.last_seen_at DESC
                          LIMIT 1) AS provider
                   FROM resource_latest latest
                  ORDER BY latest.latest_at DESC, latest.id
                  LIMIT 1"""
        ).fetchone()
        telegram_last = self.conn.execute(
            "SELECT MAX(last_synced_at) AS value FROM telegram_channel"
        ).fetchone()
        return {
            "resourceCount": len(items),
            "availableCount": states.get("ok", 0),
            "uncheckedCount": states.get("unchecked", 0),
            "suspectedCount": states.get("suspected_invalid", 0),
            "permanentInvalidCount": states.get("permanent_invalid", 0),
            "transferTypeCounts": transfer_type_counts,
            "notCheckableCount": states.get("not_applicable", 0),
            "restoredCount": sum(item.get("lastRecheckResult") == "restored" for item in items),
            "states": states,
            "origins": origins,
            "fetchQueueDepth": int(queued),
            "latestResourceAt": latest["latest_at"] if latest else None,
            "latestResourceProvider": latest["provider"] if latest else None,
            "latestTelegramSyncAt": telegram_last["value"] if telegram_last else None,
        }

    def prewarm_state(self, titles: Sequence[str], media_kind: str, season: int) -> Dict[str, Any]:
        hashes = [_query_hash(title, media_kind, season) for title in titles if title]
        if not hashes:
            return {"status": "idle", "lastCompletedAt": None, "resultCount": 0}
        marks = ",".join("?" for _ in hashes)
        active = self.conn.execute(
            f"""SELECT COUNT(*) AS n FROM resource_fetch_job
                WHERE provider = 'pansou' AND query_hash IN ({marks})
                  AND state IN ('pending', 'running')""",
            hashes,
        ).fetchone()["n"]
        rows = self.conn.execute(
            f"""SELECT * FROM resource_query WHERE provider = 'pansou'
                AND query_hash IN ({marks}) ORDER BY completed_at DESC""",
            hashes,
        ).fetchall()
        if active:
            status = "queued"
        elif rows and any(row["state"] == "success" for row in rows):
            status = "ready"
        elif rows:
            status = "error"
        else:
            status = "idle"
        return {
            "status": status,
            "lastCompletedAt": rows[0]["completed_at"] if rows else None,
            "resultCount": sum(int(row["result_count"] or 0) for row in rows),
        }

    def prune(self) -> Dict[str, int]:
        cutoff = iso(utcnow() - timedelta(days=30))
        with self.conn:
            queries = self.conn.execute(
                "DELETE FROM resource_query WHERE expires_at < ?", (cutoff,)
            ).rowcount
            jobs = self.conn.execute(
                "DELETE FROM resource_fetch_job WHERE state = 'completed' AND completed_at < ?",
                (cutoff,),
            ).rowcount
        return {"queries": queries, "jobs": jobs}
