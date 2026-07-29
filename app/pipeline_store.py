import base64
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.domain import (
    STATE_LABELS, TRANSITIONS, TaskState, resource_share_hash,
    resource_url_hash, resource_url_with_access,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: Optional[datetime] = None) -> str:
    return (value or utcnow()).isoformat()


def _task_dict(row: sqlite3.Row) -> Dict[str, Any]:
    result = dict(row)
    result["stateLabel"] = STATE_LABELS.get(TaskState(result["state"]), result["state"])
    result["retryable"] = bool(result.get("retryable"))
    return result


class PipelineStore:
    RUNNABLE_STATES = (
        TaskState.PENDING_SEARCH.value,
        TaskState.PENDING_TRANSFER.value,
        TaskState.TRANSFERRING.value,
        TaskState.PENDING_ORGANIZE.value,
        TaskState.PENDING_STRM.value,
        TaskState.PENDING_EMBY.value,
        TaskState.AWAITING_EMBY.value,
    )

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def create_task(
        self,
        subscription: Dict[str, Any],
        season: int = 0,
        episode: int = 0,
    ) -> Tuple[Dict[str, Any], bool]:
        task_id = str(uuid.uuid4())
        now = iso()
        tmdb_value = subscription.get("tmdb_id") or subscription.get("tmdbId")
        if tmdb_value is None:
            raise ValueError("订阅缺少 TMDB ID")
        try:
            with self.conn:
                self.conn.execute(
                    """INSERT INTO pipeline_task
                       (id, subscription_id, tmdb_id, media_kind, title, season,
                        episode, state, next_run_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        task_id,
                        subscription["id"],
                        int(tmdb_value),
                        str(subscription.get("kind") or "tv"),
                        subscription["title"],
                        int(season),
                        int(episode),
                        TaskState.PENDING_SEARCH.value,
                        now,
                        now,
                        now,
                    ),
                )
                self._add_event_locked(
                    task_id,
                    subscription["id"],
                    "reconcile",
                    None,
                    TaskState.PENDING_SEARCH.value,
                    "缺失内容已进入处理队列",
                )
            return self.get_task(task_id), True
        except sqlite3.IntegrityError:
            row = self.conn.execute(
                """SELECT * FROM pipeline_task
                   WHERE subscription_id = ? AND season = ? AND episode = ?
                     AND state NOT IN ('completed', 'cancelled')
                   ORDER BY created_at DESC LIMIT 1""",
                (subscription["id"], int(season), int(episode)),
            ).fetchone()
            if row is None:
                raise
            return _task_dict(row), False

    def get_task(self, task_id: str) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM pipeline_task WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return _task_dict(row)

    def list_tasks(
        self,
        state: Optional[str] = None,
        subscription_id: Optional[str] = None,
        limit: int = 200,
        failure_stage: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if state:
            clauses.append("state = ?")
            params.append(state)
        if subscription_id:
            clauses.append("subscription_id = ?")
            params.append(subscription_id)
        if failure_stage:
            clauses.append("failure_stage = ?")
            params.append(failure_stage)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        rows = self.conn.execute(
            f"SELECT * FROM pipeline_task{where} ORDER BY updated_at DESC LIMIT ?", params
        ).fetchall()
        return [_task_dict(row) for row in rows]

    def tasks_for_media(self, tmdb_id: int) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM pipeline_task WHERE tmdb_id = ?
               ORDER BY updated_at DESC""",
            (int(tmdb_id),),
        ).fetchall()
        return [_task_dict(row) for row in rows]

    def counts(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) AS count FROM pipeline_task GROUP BY state"
        ).fetchall()
        return {row["state"]: int(row["count"]) for row in rows}

    def set_fields(self, task_id: str, **fields: Any) -> Dict[str, Any]:
        if not fields:
            return self.get_task(task_id)
        fields["updated_at"] = iso()
        columns = ", ".join(f"{key} = ?" for key in fields)
        with self.conn:
            self.conn.execute(
                f"UPDATE pipeline_task SET {columns} WHERE id = ?",
                (*fields.values(), task_id),
            )
        return self.get_task(task_id)

    def acquire_next(self, lease_seconds: int = 60) -> Optional[Dict[str, Any]]:
        now = iso()
        states = ",".join("?" for _ in self.RUNNABLE_STATES)
        row = self.conn.execute(
            f"""SELECT * FROM pipeline_task
                WHERE state IN ({states})
                  AND (state != 'pending_search' OR EXISTS (
                    SELECT 1 FROM subscription sub
                    WHERE sub.id = pipeline_task.subscription_id AND sub.enabled = 1
                  ))
                  AND (next_run_at IS NULL OR next_run_at <= ?)
                  AND (lease_until IS NULL OR lease_until <= ?)
                ORDER BY CASE state
                    WHEN 'pending_emby' THEN 1
                    WHEN 'pending_strm' THEN 2
                    WHEN 'pending_organize' THEN 3
                    WHEN 'transferring' THEN 4
                    WHEN 'pending_transfer' THEN 5
                    WHEN 'pending_search' THEN 6
                    WHEN 'awaiting_emby' THEN 7
                    ELSE 10 END,
                    created_at ASC LIMIT 1""",
            (*self.RUNNABLE_STATES, now, now),
        ).fetchone()
        if row is None:
            return None
        lease_until = iso(utcnow() + timedelta(seconds=lease_seconds))
        with self.conn:
            updated = self.conn.execute(
                """UPDATE pipeline_task SET lease_until = ?, updated_at = ?
                   WHERE id = ? AND (lease_until IS NULL OR lease_until <= ?)""",
                (lease_until, now, row["id"], now),
            )
        if updated.rowcount != 1:
            return None
        return self.get_task(row["id"])

    def release(self, task_id: str, next_run_at: Optional[datetime] = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE pipeline_task SET lease_until = NULL, next_run_at = ?, updated_at = ? WHERE id = ?",
                (iso(next_run_at) if next_run_at else None, iso(), task_id),
            )

    def recover_expired_leases(self) -> int:
        """Recover every task abandoned by the previous worker process.

        This runs once at service startup, so even a lease whose timestamp is
        still in the future belongs to the dead worker and must be cleared.
        Non-runnable intermediate states are rolled back to their idempotent
        stage boundary before the queue starts.
        """
        now = iso()
        recovered: Set[str] = set()
        interrupted = {
            TaskState.SEARCHING.value: TaskState.PENDING_SEARCH.value,
            TaskState.ORGANIZING.value: TaskState.PENDING_ORGANIZE.value,
            TaskState.GENERATING_STRM.value: TaskState.PENDING_STRM.value,
        }
        with self.conn:
            rows = self.conn.execute(
                "SELECT * FROM pipeline_task WHERE state IN ('searching', 'organizing', 'generating_strm')"
            ).fetchall()
            for row in rows:
                target = interrupted[row["state"]]
                self.conn.execute(
                    """UPDATE pipeline_task SET state = ?, lease_until = NULL,
                       next_run_at = ?, updated_at = ? WHERE id = ?""",
                    (target, now, now, row["id"]),
                )
                self._add_event_locked(
                    row["id"], row["subscription_id"], "recovery", row["state"], target,
                    "服务重启后已回到可安全重试的阶段",
                )
                recovered.add(row["id"])

            runnable = ",".join("?" for _ in self.RUNNABLE_STATES)
            leased = self.conn.execute(
                f"""SELECT id FROM pipeline_task WHERE lease_until IS NOT NULL
                    AND state IN ({runnable})""",
                self.RUNNABLE_STATES,
            ).fetchall()
            recovered.update(row["id"] for row in leased)
            self.conn.execute(
                f"""UPDATE pipeline_task SET lease_until = NULL, next_run_at = ?, updated_at = ?
                    WHERE lease_until IS NOT NULL AND state IN ({runnable})""",
                (now, now, *self.RUNNABLE_STATES),
            )
        return len(recovered)

    def transition(
        self,
        task_id: str,
        target: TaskState,
        stage: str,
        detail: str,
        fields: Optional[Dict[str, Any]] = None,
        next_run_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        task = self.get_task(task_id)
        current = TaskState(task["state"])
        if target != current and target not in TRANSITIONS.get(current, set()):
            raise ValueError(f"invalid task transition: {current.value} -> {target.value}")
        values = dict(fields or {})
        values.update(
            {
                "state": target.value,
                "updated_at": iso(),
                "lease_until": None,
                "next_run_at": iso(next_run_at) if next_run_at else None,
            }
        )
        if target == TaskState.COMPLETED:
            values["completed_at"] = iso()
        columns = ", ".join(f"{key} = ?" for key in values)
        with self.conn:
            self.conn.execute(
                f"UPDATE pipeline_task SET {columns} WHERE id = ?",
                (*values.values(), task_id),
            )
            self._add_event_locked(
                task_id,
                task["subscription_id"],
                stage,
                current.value,
                target.value,
                detail,
                "error" if target == TaskState.FAILED else "info",
            )
        return self.get_task(task_id)

    def fail(
        self,
        task_id: str,
        stage: str,
        code: str,
        detail: str,
        retryable: bool,
        resume_state: TaskState,
    ) -> Dict[str, Any]:
        return self.transition(
            task_id,
            TaskState.FAILED,
            stage,
            detail,
            {
                "failure_stage": stage,
                "failure_code": code,
                "failure_detail": detail,
                "retryable": 1 if retryable else 0,
                "resume_state": resume_state.value,
            },
        )

    def retry(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task["state"] != TaskState.FAILED.value or not task["retryable"]:
            raise ValueError("task is not retryable")
        target = TaskState(task.get("resume_state") or TaskState.PENDING_SEARCH.value)
        return self.transition(
            task_id,
            target,
            "retry",
            "用户手动从失败阶段继续执行",
            {
                "failure_stage": None,
                "failure_code": None,
                "failure_detail": None,
                "retryable": 0,
                "attempt_count": int(task.get("attempt_count") or 0) + 1,
            },
            utcnow(),
        )

    def cancel(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        allowed = {
            TaskState.PENDING_SEARCH.value,
            TaskState.AWAITING_SELECTION.value,
            TaskState.PENDING_TRANSFER.value,
            TaskState.FAILED.value,
        }
        if task["state"] not in allowed:
            raise ValueError("当前阶段不能安全取消")
        return self.transition(
            task_id, TaskState.CANCELLED, "cancel", "用户取消了尚未执行的任务"
        )

    def events(self, task_id: str) -> List[Dict[str, Any]]:
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT * FROM pipeline_event WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        ]

    def _add_event_locked(
        self,
        task_id: Optional[str],
        subscription_id: Optional[str],
        stage: str,
        from_state: Optional[str],
        to_state: Optional[str],
        detail: str,
        level: str = "info",
    ) -> None:
        self.conn.execute(
            """INSERT INTO pipeline_event
               (id, task_id, subscription_id, stage, from_state, to_state,
                level, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()), task_id, subscription_id, stage, from_state,
                to_state, level, detail, iso(),
            ),
        )

    def replace_candidates(self, task_id: str, candidates: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        now = iso()
        with self.conn:
            self.conn.execute("DELETE FROM resource_candidate WHERE task_id = ?", (task_id,))
            for candidate in candidates:
                self.conn.execute(
                    """INSERT OR IGNORE INTO resource_candidate
                       (id, task_id, title, url, url_hash, source, title_matched,
                        season_matched, episode_matched, high_confidence,
                        resolution, video_codec, dynamic_range, quality_score,
                        published_at, work_title, resource_id, origin_id, share_hash,
                        sources_json, match_reasons_json, auto_excluded, source_count,
                        coverage_kind, covered_episode_count, selected, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                    (
                        candidate.get("id") or str(uuid.uuid4()), task_id,
                        candidate["title"], candidate["url"],
                        resource_url_hash(candidate.get("health_url") or candidate["url"]),
                        candidate.get("source", "盘搜"),
                        int(candidate.get("title_matched", False)),
                        int(candidate.get("season_matched", False)),
                        int(candidate.get("episode_matched", False)),
                        int(candidate.get("high_confidence", False)),
                        candidate.get("resolution"), candidate.get("video_codec"),
                        candidate.get("dynamic_range"), int(candidate.get("quality_score") or 0),
                        candidate.get("published_at"), candidate.get("work_title"),
                        candidate.get("resource_id"), candidate.get("origin_id"),
                        candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                        json.dumps(candidate.get("sources") or [candidate.get("source", "盘搜")], ensure_ascii=False),
                        json.dumps(candidate.get("match_reasons") or [], ensure_ascii=False),
                        int(bool(candidate.get("auto_excluded"))),
                        int(candidate.get("source_count") or 1),
                        candidate.get("coverage_kind"),
                        int(candidate.get("coverage_episode_count") or 0),
                        now,
                    ),
                )
        return self.candidates(task_id)

    def wake_waiting_resources(
        self, tmdb_id: int, media_kind: str, season: Optional[int] = None
    ) -> int:
        """Wake only tasks whose local catalog may now contain a resource."""

        clauses = ["state = 'waiting_resource'", "tmdb_id = ?", "media_kind = ?"]
        params: List[Any] = [int(tmdb_id), media_kind]
        if media_kind == "tv" and season:
            clauses.append("season = ?")
            params.append(int(season))
        rows = self.conn.execute(
            f"SELECT id, subscription_id, state FROM pipeline_task WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        if not rows:
            return 0
        now = iso()
        with self.conn:
            for row in rows:
                self.conn.execute(
                    """UPDATE pipeline_task SET state = 'pending_search', next_run_at = ?,
                       lease_until = NULL, updated_at = ? WHERE id = ?""",
                    (now, now, row["id"]),
                )
                self._add_event_locked(
                    row["id"], row["subscription_id"], "search", "waiting_resource",
                    "pending_search", "资源库已新增或完成分类，重新匹配本地资源",
                )
        return len(rows)

    def attach_transfer_for_covered_tasks(
        self,
        source_task_id: str,
        source_candidate_id: str,
        transfer_id: str,
        drive_id: str,
    ) -> List[str]:
        """Attach waiting sibling episodes to one accepted season-pack transfer.

        This never splits a merged video.  Every sibling still goes through the
        existing exact-file matcher after the shared transfer becomes stable;
        a non-segmented video therefore safely fails for manual handling.
        """

        source_task = self.get_task(source_task_id)
        if source_task["media_kind"] != "tv":
            return []
        candidate = self.conn.execute(
            """SELECT * FROM resource_candidate WHERE id = ? AND task_id = ?""",
            (source_candidate_id, source_task_id),
        ).fetchone()
        if not candidate or not candidate["resource_id"]:
            return []
        coverage_rows = self.conn.execute(
            """SELECT coverage.season, coverage.episode, coverage.coverage_kind
               FROM resource_media_binding binding
               JOIN catalog_media media ON media.id = binding.media_id
               JOIN resource_episode_coverage coverage ON coverage.binding_id = binding.id
               WHERE binding.resource_id = ? AND media.tmdb_id = ? AND media.media_kind = 'tv'
                 AND binding.match_state IN ('auto', 'confirmed')
                 AND binding.confidence >= 90""",
            (candidate["resource_id"], int(source_task["tmdb_id"])),
        ).fetchall()
        coverage = {
            (int(row["season"]), int(row["episode"])): row["coverage_kind"]
            for row in coverage_rows
        }
        if not coverage:
            return []
        siblings = self.conn.execute(
            """SELECT * FROM pipeline_task
               WHERE subscription_id = ? AND id != ?
                 AND state IN ('pending_search', 'waiting_resource')
               ORDER BY season, episode""",
            (source_task["subscription_id"], source_task_id),
        ).fetchall()
        now = iso()
        attached: List[str] = []
        with self.conn:
            for sibling in siblings:
                key = (int(sibling["season"]), int(sibling["episode"]))
                if key not in coverage and (key[0], 0) not in coverage:
                    continue
                clone_id = str(uuid.uuid4())
                self.conn.execute(
                    "DELETE FROM resource_candidate WHERE task_id = ?", (sibling["id"],)
                )
                self.conn.execute(
                    """INSERT INTO resource_candidate
                       (id, task_id, title, url, url_hash, source, title_matched,
                        season_matched, episode_matched, high_confidence,
                        resolution, video_codec, dynamic_range, quality_score,
                        published_at, work_title, resource_id, origin_id, share_hash,
                        sources_json, match_reasons_json, auto_excluded, source_count,
                        coverage_kind, covered_episode_count, selected, created_at)
                       SELECT ?, ?, title, url, url_hash, source, title_matched,
                              season_matched, episode_matched, high_confidence,
                              resolution, video_codec, dynamic_range, quality_score,
                              published_at, work_title, resource_id, origin_id, share_hash,
                              sources_json, match_reasons_json, auto_excluded, source_count,
                              coverage_kind, covered_episode_count, 1, ?
                         FROM resource_candidate WHERE id = ?""",
                    (clone_id, sibling["id"], now, source_candidate_id),
                )
                self.conn.execute(
                    """INSERT OR IGNORE INTO transfer_job_task(transfer_job_id, task_id)
                       VALUES (?, ?)""",
                    (transfer_id, sibling["id"]),
                )
                self.conn.execute(
                    """UPDATE pipeline_task SET state = 'transferring',
                       selected_candidate_id = ?, forced_candidate_id = NULL,
                       transfer_job_id = ?, cloud_drive_id = ?, next_run_at = ?,
                       lease_until = NULL, updated_at = ? WHERE id = ?""",
                    (clone_id, transfer_id, drive_id, now, now, sibling["id"]),
                )
                self._add_event_locked(
                    sibling["id"], sibling["subscription_id"], "transfer", sibling["state"],
                    "transferring", "已加入覆盖该集的共享季包转存，等待稳定后自动分发",
                )
                attached.append(sibling["id"])
        return attached

    def candidates(self, task_id: str, internal: bool = False) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT candidate.*, health.state AS link_state, health.summary AS link_summary,
                      health.checked_at AS link_checked_at, health.expires_at AS link_expires_at,
                      health.cache_hit AS link_cache_hit,
                      origin.access_code AS _access_code
               FROM resource_candidate candidate
               LEFT JOIN resource_link_health health ON health.url_hash = candidate.url_hash
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.task_id = ?
               ORDER BY high_confidence DESC, quality_score DESC,
                        source_count DESC, created_at ASC""",
            (task_id,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for key in ("title_matched", "season_matched", "episode_matched", "high_confidence", "selected", "link_cache_hit", "auto_excluded"):
                item[key] = bool(item[key])
            for source_key in ("sources_json", "match_reasons_json"):
                public_key = source_key.removesuffix("_json")
                try:
                    item[public_key] = json.loads(item.pop(source_key) or "[]")
                except json.JSONDecodeError:
                    item[public_key] = []
            item["access_code_configured"] = bool(item.get("_access_code"))
            if not internal:
                item.pop("_access_code", None)
            result.append(item)
        return result

    def link_health_for(self, urls: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        hashes = list(dict.fromkeys(resource_url_hash(url) for url in urls))
        if not hashes:
            return {}
        marks = ",".join("?" for _ in hashes)
        rows = self.conn.execute(
            f"SELECT * FROM resource_link_health WHERE url_hash IN ({marks})", hashes
        ).fetchall()
        return {row["url_hash"]: dict(row) for row in rows}

    def cache_link_health(self, checks: Sequence[Dict[str, Any]]) -> None:
        if not checks:
            return
        now = iso()
        with self.conn:
            for check in checks:
                self.conn.execute(
                    """INSERT INTO resource_link_health
                       (url_hash, state, summary, checked_at, expires_at, cache_hit, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(url_hash) DO UPDATE SET state=excluded.state,
                         summary=excluded.summary, checked_at=excluded.checked_at,
                         expires_at=excluded.expires_at, cache_hit=excluded.cache_hit,
                         updated_at=excluded.updated_at""",
                    (resource_url_hash(check["url"]), check["state"], check.get("summary"),
                     check.get("checked_at") or now, check.get("expires_at"),
                     int(bool(check.get("cache_hit"))), now),
                )

    def active_link_health(self, url: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT * FROM resource_link_health WHERE url_hash = ?
               AND (expires_at IS NULL OR expires_at > ?)""", (resource_url_hash(url), iso())
        ).fetchone()
        return dict(row) if row else None

    def prune_link_health(self) -> int:
        cutoff = iso(utcnow() - timedelta(days=30))
        with self.conn:
            result = self.conn.execute(
                "DELETE FROM resource_link_health WHERE expires_at IS NOT NULL AND expires_at < ?", (cutoff,)
            )
        return result.rowcount

    def save_pansou_runtime(self, **values: Any) -> None:
        columns = {"id": 1, **values}
        names = ", ".join(columns)
        slots = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{key}=excluded.{key}" for key in columns if key != "id")
        with self.conn:
            self.conn.execute(
                f"INSERT INTO pansou_runtime_state ({names}) VALUES ({slots}) ON CONFLICT(id) DO UPDATE SET {updates}",
                tuple(columns.values()),
            )

    def pansou_runtime(self) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM pansou_runtime_state WHERE id = 1").fetchone()
        return dict(row) if row else {}

    def sanitize_candidates(self) -> Dict[str, int]:
        """Remove legacy PanSou results produced without a matching title.

        Earlier clients retried unsupported query parameter names, causing the
        PanSou service to return its global feed. Tasks left without a usable
        candidate are safely returned to search instead of exposing that feed.
        """
        invalid_clause = """title_matched = 0 OR EXISTS (
            SELECT 1 FROM resource_item item
            WHERE item.share_hash = resource_candidate.share_hash
              AND item.permanent_state IS NOT NULL
        ) OR (
            resource_id IS NULL AND url_hash IN (
                SELECT transfer.url_hash FROM transfer_job transfer
                JOIN transfer_job_task link ON link.transfer_job_id = transfer.id
                JOIN pipeline_task task ON task.id = link.task_id
                WHERE transfer.state = 'failed'
                  AND (
                    transfer.failure_code IN ('share_invalid', 'share_expired', 'share_cancelled')
                    OR task.failure_code = 'share_invalid'
                  )
            )
        )"""
        invalid_selected = {
            row["task_id"]
            for row in self.conn.execute(
                f"SELECT task_id FROM resource_candidate WHERE selected = 1 AND ({invalid_clause})"
            ).fetchall()
        }
        deleted = int(self.conn.execute(
            f"SELECT COUNT(*) AS count FROM resource_candidate WHERE {invalid_clause}"
        ).fetchone()["count"])
        requeued = 0
        now = iso()
        with self.conn:
            self.conn.execute(f"DELETE FROM resource_candidate WHERE {invalid_clause}")
            empty_waiting = {
                row["id"]
                for row in self.conn.execute(
                    """SELECT p.id FROM pipeline_task p
                       WHERE p.state = 'awaiting_selection'
                         AND NOT EXISTS (
                           SELECT 1 FROM resource_candidate c WHERE c.task_id = p.id
                         )"""
                ).fetchall()
            }
            for task_id in empty_waiting | invalid_selected:
                row = self.conn.execute(
                    "SELECT * FROM pipeline_task WHERE id = ?", (task_id,)
                ).fetchone()
                if not row:
                    continue
                state = row["state"]
                if state in {"awaiting_selection", "pending_transfer"}:
                    self.conn.execute(
                        """UPDATE pipeline_task SET state = 'pending_search',
                           selected_candidate_id = NULL, lease_until = NULL,
                           next_run_at = ?, updated_at = ? WHERE id = ?""",
                        (now, now, task_id),
                    )
                    self._add_event_locked(
                        task_id, row["subscription_id"], "search", state,
                        "pending_search", "已清理与媒体标题无关的历史候选，重新搜索",
                    )
                    requeued += 1
                elif state == "failed":
                    self.conn.execute(
                        """UPDATE pipeline_task SET selected_candidate_id = NULL,
                           resume_state = 'pending_search', updated_at = ? WHERE id = ?""",
                        (now, task_id),
                    )
                elif state == "transferring":
                    self.conn.execute(
                        """UPDATE pipeline_task SET state = 'failed', selected_candidate_id = NULL,
                           failure_stage = 'transfer', failure_code = 'candidate_invalid',
                           failure_detail = '所选资源与媒体标题不匹配', retryable = 1,
                           resume_state = 'pending_search', lease_until = NULL, updated_at = ?
                           WHERE id = ?""",
                        (now, task_id),
                    )
                    self._add_event_locked(
                        task_id, row["subscription_id"], "transfer", state,
                        "failed", "所选资源与媒体标题不匹配，已停止任务", "error",
                    )
        return {"deleted": deleted, "requeued": requeued}

    def known_invalid_resource(self, url: str) -> bool:
        digest = resource_share_hash(url)
        row = self.conn.execute(
            """SELECT 1
               WHERE EXISTS (
                   SELECT 1 FROM resource_item item
                   WHERE item.share_hash = ? AND item.permanent_state IS NOT NULL
               ) OR (
                   NOT EXISTS (
                       SELECT 1 FROM resource_item item WHERE item.share_hash = ?
                   ) AND EXISTS (
                       SELECT 1 FROM transfer_job transfer
                       WHERE COALESCE(transfer.share_hash, transfer.url_hash) = ?
                         AND transfer.state = 'failed'
                         AND (
                             transfer.failure_code IN (
                                 'share_invalid', 'share_expired', 'share_cancelled'
                             ) OR EXISTS (
                                 SELECT 1 FROM transfer_job_task link
                                 JOIN pipeline_task task ON task.id = link.task_id
                                 WHERE link.transfer_job_id = transfer.id
                                   AND task.failure_code = 'share_invalid'
                             )
                         )
                   )
               )""",
            (digest, digest, digest),
        ).fetchone()
        return row is not None

    def known_invalid_resources(self, urls: Sequence[str]) -> Set[str]:
        digests = list(dict.fromkeys(resource_share_hash(url) for url in urls))
        if not digests:
            return set()
        marks = ",".join("?" for _ in digests)
        rows = self.conn.execute(
            f"""SELECT item.share_hash
                FROM resource_item item
                WHERE item.share_hash IN ({marks})
                  AND item.permanent_state IS NOT NULL
                UNION
                SELECT DISTINCT COALESCE(transfer.share_hash, transfer.url_hash)
                FROM transfer_job transfer
                WHERE COALESCE(transfer.share_hash, transfer.url_hash) IN ({marks})
                  AND transfer.state = 'failed'
                  AND (
                      transfer.failure_code IN (
                          'share_invalid', 'share_expired', 'share_cancelled'
                      ) OR EXISTS (
                          SELECT 1 FROM transfer_job_task link
                          JOIN pipeline_task task ON task.id = link.task_id
                          WHERE link.transfer_job_id = transfer.id
                            AND task.failure_code = 'share_invalid'
                      )
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM resource_item item
                      WHERE item.share_hash =
                            COALESCE(transfer.share_hash, transfer.url_hash)
                  )""",
            (*digests, *digests),
        ).fetchall()
        return {row["share_hash"] for row in rows}

    def select_candidate(self, task_id: str, candidate_id: str, force: bool = False) -> Dict[str, Any]:
        candidate = self.conn.execute(
            """SELECT candidate.*, origin.access_code AS _access_code
               FROM resource_candidate candidate
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.id = ? AND candidate.task_id = ?""",
            (candidate_id, task_id),
        ).fetchone()
        if candidate is None:
            raise KeyError(candidate_id)
        health = self.active_link_health(
            resource_url_with_access(candidate["url"], candidate["_access_code"])
        )
        if health and health["state"] == "bad":
            raise ValueError("已确认失效的分享链接不能转存")
        with self.conn:
            self.conn.execute("UPDATE resource_candidate SET selected = 0 WHERE task_id = ?", (task_id,))
            self.conn.execute("UPDATE resource_candidate SET selected = 1 WHERE id = ?", (candidate_id,))
        target = TaskState.PENDING_TRANSFER
        return self.transition(
            task_id,
            target,
            "search",
            f"已选择资源：{candidate['title']}",
            {"selected_candidate_id": candidate_id, "forced_candidate_id": candidate_id if force else None},
            utcnow(),
        )

    def selected_candidate(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT candidate.*, origin.access_code AS _access_code
               FROM resource_candidate candidate
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.task_id = ? AND candidate.selected = 1 LIMIT 1""",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["transfer_url"] = resource_url_with_access(
            result["url"], result.pop("_access_code", None)
        )
        return result

    def find_or_create_transfer(
        self, task_id: str, url: str, drive_id: str, target_dir: str
    ) -> Dict[str, Any]:
        digest = resource_url_hash(url)
        share_digest = resource_share_hash(url)
        row = self.conn.execute(
            """SELECT * FROM transfer_job
               WHERE COALESCE(share_hash, url_hash) = ? AND drive_id = ?
               AND state NOT IN ('completed', 'failed', 'cancelled') LIMIT 1""",
            (share_digest, drive_id),
        ).fetchone()
        if row is None:
            row = self.conn.execute(
                """SELECT transfer.* FROM transfer_job transfer
                   WHERE COALESCE(transfer.share_hash, transfer.url_hash) = ?
                     AND transfer.drive_id = ?
                     AND (
                       transfer.state = 'completed' OR (
                       transfer.state = 'failed' AND (
                         EXISTS (
                             SELECT 1 FROM resource_item item
                             WHERE item.share_hash =
                                   COALESCE(transfer.share_hash, transfer.url_hash)
                               AND item.permanent_state IS NOT NULL
                         ) OR (
                             NOT EXISTS (
                                 SELECT 1 FROM resource_item item
                                 WHERE item.share_hash =
                                       COALESCE(transfer.share_hash, transfer.url_hash)
                             ) AND (
                                 transfer.failure_code IN (
                                     'share_invalid', 'share_expired', 'share_cancelled'
                                 ) OR EXISTS (
                                     SELECT 1 FROM transfer_job_task link
                                     JOIN pipeline_task task ON task.id = link.task_id
                                     WHERE link.transfer_job_id = transfer.id
                                       AND task.failure_code = 'share_invalid'
                                 )
                             )
                         )
                       )
                       )
                     )
                   ORDER BY CASE transfer.state WHEN 'completed' THEN 0 ELSE 1 END,
                            transfer.updated_at DESC LIMIT 1""",
                (share_digest, drive_id),
            ).fetchone()
        now = iso()
        with self.conn:
            if row is None:
                transfer_id = str(uuid.uuid4())
                self.conn.execute(
                    """INSERT INTO transfer_job
                       (id, url, url_hash, share_hash, drive_id, target_dir,
                        state, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                    (transfer_id, url, digest, share_digest, drive_id, target_dir, now, now),
                )
            else:
                transfer_id = row["id"]
            # A task may be retried after a transient transfer failure. Its
            # one-to-one link must follow the replacement job, while other
            # episode tasks can continue sharing the previous season-pack job.
            self.conn.execute(
                "DELETE FROM transfer_job_task WHERE task_id = ? AND transfer_job_id != ?",
                (task_id, transfer_id),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO transfer_job_task (transfer_job_id, task_id) VALUES (?, ?)",
                (transfer_id, task_id),
            )
            self.conn.execute(
                "UPDATE pipeline_task SET transfer_job_id = ?, cloud_drive_id = ?, updated_at = ? WHERE id = ?",
                (transfer_id, drive_id, now, task_id),
            )
        return self.get_transfer(transfer_id)

    def get_transfer(self, transfer_id: str) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM transfer_job WHERE id = ?", (transfer_id,)).fetchone()
        if row is None:
            raise KeyError(transfer_id)
        result = dict(row)
        for key in ("submit_result_json", "discovered_files_json"):
            try:
                result[key.removesuffix("_json")] = json.loads(result.get(key) or "null")
            except json.JSONDecodeError:
                result[key.removesuffix("_json")] = None
        return result

    def tasks_for_transfer(self, transfer_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT task.* FROM pipeline_task task
               JOIN transfer_job_task link ON link.task_id = task.id
               WHERE link.transfer_job_id = ? ORDER BY task.season, task.episode""",
            (transfer_id,),
        ).fetchall()
        return [_task_dict(row) for row in rows]

    def update_transfer(self, transfer_id: str, **fields: Any) -> Dict[str, Any]:
        values = dict(fields)
        for key in ("submit_result", "discovered_files"):
            if key in values:
                values[f"{key}_json"] = json.dumps(values.pop(key), ensure_ascii=False)
        values["updated_at"] = iso()
        columns = ", ".join(f"{key} = ?" for key in values)
        with self.conn:
            self.conn.execute(
                f"UPDATE transfer_job SET {columns} WHERE id = ?",
                (*values.values(), transfer_id),
            )
        return self.get_transfer(transfer_id)


class SnapshotStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def replace_emby_snapshot(
        self,
        server_id: str,
        media: Sequence[Dict[str, Any]],
        episodes: Sequence[Dict[str, Any]],
    ) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM emby_episode_snapshot WHERE server_id = ?", (server_id,))
            self.conn.execute("DELETE FROM emby_media_snapshot WHERE server_id = ?", (server_id,))
            for item in media:
                self.conn.execute(
                    """INSERT INTO emby_media_snapshot
                       (id, server_id, library_id, library_name, emby_item_id,
                        tmdb_id, title, kind, category, poster_url, overview,
                        production_year, runtime_minutes, synced_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item.get("id") or str(uuid.uuid4()), server_id, item["library_id"],
                        item.get("library_name"), item["emby_item_id"], item.get("tmdb_id"),
                        item["title"], item["kind"], item.get("category"), item.get("poster_url"),
                        item.get("overview"), item.get("production_year"),
                        item.get("runtime_minutes"), item.get("synced_at") or iso(),
                    ),
                )
            for item in episodes:
                self.conn.execute(
                    """INSERT INTO emby_episode_snapshot
                       (id, server_id, library_id, series_item_id, season_item_id,
                        emby_item_id, tmdb_id, season, episode, title, synced_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item.get("id") or str(uuid.uuid4()), server_id, item["library_id"],
                        item["series_item_id"], item.get("season_item_id"),
                        item["emby_item_id"], item.get("tmdb_id"), int(item["season"]),
                        int(item["episode"]), item.get("title"), item.get("synced_at") or iso(),
                    ),
                )

    def media(self) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM emby_media_snapshot ORDER BY title COLLATE NOCASE"
        ).fetchall()]

    def library_options(self) -> List[Dict[str, Any]]:
        """List snapshot libraries without contacting Emby."""
        rows = self.conn.execute(
            """SELECT server_id, library_id, COALESCE(library_name, library_id) AS library_name,
                      COUNT(*) AS item_count
                 FROM emby_media_snapshot
                GROUP BY server_id, library_id, library_name
                ORDER BY library_name COLLATE NOCASE, library_id"""
        ).fetchall()
        return [dict(row) for row in rows]

    def media_page(
        self,
        *,
        query: Optional[str] = None,
        kind: Optional[str] = None,
        library_id: Optional[str] = None,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Return one SQL-aggregated, keyset-paginated Emby snapshot page."""
        clauses: List[str] = []
        params: List[Any] = []
        if query:
            clauses.append("media.title LIKE ?")
            params.append(f"%{query.strip()}%")
        if kind:
            clauses.append("media.kind = ?")
            params.append(kind)
        if library_id:
            clauses.append("media.library_id = ?")
            params.append(library_id)
        count_clauses = list(clauses)
        count_base_params = list(params)
        cursor_title, cursor_id = self._media_cursor(cursor)
        if cursor_title is not None and cursor_id:
            clauses.append(
                "(media.title COLLATE NOCASE > ? COLLATE NOCASE "
                "OR (media.title = ? COLLATE NOCASE AND media.id > ?))"
            )
            params.extend((cursor_title, cursor_title, cursor_id))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        count_where = (
            " WHERE " + " AND ".join(count_clauses)
            if count_clauses else ""
        )
        status_filter = ""
        status_params: List[Any] = []
        if status:
            accepted = {
                "missing": "partial",
                "complete": "complete",
                "partial": "partial",
                "current_complete": "current_complete",
                "importing": "importing",
                "in_library": "in_library",
            }
            expected_status = accepted.get(status, status)
            status_filter = " WHERE read_status = ?"
            status_params.append(expected_status)
        bounded = max(1, min(int(limit), 100))
        cte = f"""
            WITH present AS (
              SELECT tmdb_id, COUNT(*) AS n
                FROM emby_episode_snapshot
               WHERE tmdb_id IS NOT NULL GROUP BY tmdb_id
            ),
            tracked AS (
              SELECT tmdb_id, COUNT(*) AS n
                FROM subscription
               WHERE archived_at IS NULL AND enabled = 1 AND kind = 'tv'
               GROUP BY tmdb_id
            ),
            expected AS (
              SELECT episode.tmdb_id, COUNT(*) AS n
                FROM tmdb_episode_cache episode
               WHERE episode.aired = 1
                 AND EXISTS (
                   SELECT 1 FROM subscription sub
                    WHERE sub.tmdb_id = episode.tmdb_id
                      AND sub.kind = 'tv' AND sub.enabled = 1
                      AND sub.archived_at IS NULL
                      AND (sub.season IS NULL OR sub.season = episode.season)
                      AND episode.episode >= COALESCE(sub.start_episode, 1)
                 )
               GROUP BY episode.tmdb_id
            ),
            active AS (
              SELECT tmdb_id, COUNT(*) AS n
                FROM pipeline_task
               WHERE state NOT IN ('completed', 'failed', 'cancelled')
               GROUP BY tmdb_id
            ),
            base AS (
              SELECT media.*,
                     COALESCE(present.n, 0) AS present_episode_count,
                     COALESCE(expected.n, 0) AS expected_episode_count,
                     MAX(COALESCE(expected.n, 0) - COALESCE(present.n, 0), 0)
                       AS missing_episode_count,
                     COALESCE(active.n, 0) AS active_task_count,
                     COALESCE(tracked.n, 0) > 0 AS subscription_tracked,
                     CASE
                       WHEN media.kind = 'movie' THEN 'complete'
                       WHEN COALESCE(active.n, 0) > 0 THEN 'importing'
                       WHEN COALESCE(tracked.n, 0) = 0
                         OR COALESCE(expected.n, 0) = 0 THEN 'in_library'
                       WHEN COALESCE(expected.n, 0) > COALESCE(present.n, 0)
                         THEN 'partial'
                       ELSE 'current_complete'
                     END AS read_status
                FROM emby_media_snapshot media
                LEFT JOIN present ON present.tmdb_id = media.tmdb_id
                LEFT JOIN tracked ON tracked.tmdb_id = media.tmdb_id
                LEFT JOIN expected ON expected.tmdb_id = media.tmdb_id
                LEFT JOIN active ON active.tmdb_id = media.tmdb_id
                {where}
            )
        """
        rows = self.conn.execute(
            f"""{cte} SELECT * FROM base{status_filter}
                 ORDER BY title COLLATE NOCASE, id LIMIT ?""",
            (*params, *status_params, bounded + 1),
        ).fetchall()
        has_more = len(rows) > bounded
        rows = rows[:bounded]
        count = self.conn.execute(
            f"{cte.replace(where, count_where)} "
            f"SELECT COUNT(*) AS n FROM base{status_filter}",
            (*count_base_params, *status_params),
        ).fetchone()
        items = []
        for raw in rows:
            item = dict(raw)
            item.update({
                "status": item.pop("read_status"),
                "presentEpisodeCount": int(item.pop("present_episode_count")),
                "expectedEpisodeCount": int(item.pop("expected_episode_count")),
                "missingEpisodeCount": int(item.pop("missing_episode_count")),
                "activeTaskCount": int(item.pop("active_task_count")),
                "subscriptionTracked": bool(item.pop("subscription_tracked")),
            })
            items.append(item)
        next_cursor = None
        if has_more and rows:
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {"title": rows[-1]["title"], "id": rows[-1]["id"]},
                    separators=(",", ":"),
                ).encode()
            ).decode().rstrip("=")
        return {
            "items": items,
            "total": int(count["n"]),
            "nextCursor": next_cursor,
            "syncedAt": self.latest_emby_sync(),
        }

    @staticmethod
    def _media_cursor(
        cursor: Optional[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        if not cursor:
            return None, None
        try:
            payload = json.loads(
                base64.urlsafe_b64decode(
                    cursor + "=" * (-len(cursor) % 4)
                ).decode()
            )
            return payload.get("title"), payload.get("id")
        except (ValueError, TypeError, json.JSONDecodeError):
            return None, None

    def media_by_tmdb(self, tmdb_id: int, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if kind:
            row = self.conn.execute(
                "SELECT * FROM emby_media_snapshot WHERE tmdb_id = ? AND kind = ? LIMIT 1",
                (int(tmdb_id), kind),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM emby_media_snapshot WHERE tmdb_id = ? LIMIT 1",
                (int(tmdb_id),),
            ).fetchone()
        return dict(row) if row else None

    def latest_emby_sync(self) -> Optional[str]:
        row = self.conn.execute(
            "SELECT MAX(synced_at) AS synced_at FROM emby_media_snapshot"
        ).fetchone()
        return row["synced_at"] if row and row["synced_at"] else None

    def media_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM emby_media_snapshot WHERE id = ? OR emby_item_id = ? LIMIT 1",
            (item_id, item_id),
        ).fetchone()
        return dict(row) if row else None

    def present_episodes(self, tmdb_id: int) -> Set[Tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT season, episode FROM emby_episode_snapshot WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchall()
        return {(int(row["season"]), int(row["episode"])) for row in rows}

    def episodes_for_item(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        if item.get("tmdb_id"):
            rows = self.conn.execute(
                """SELECT * FROM emby_episode_snapshot WHERE tmdb_id = ?
                   ORDER BY season, episode""",
                (item["tmdb_id"],),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT * FROM emby_episode_snapshot WHERE series_item_id = ?
                   ORDER BY season, episode""",
                (item["emby_item_id"],),
            ).fetchall()
        return [dict(row) for row in rows]

    def replace_tmdb_episodes(self, tmdb_id: int, episodes: Sequence[Dict[str, Any]]) -> None:
        seasons = sorted({int(item["season"]) for item in episodes})
        with self.conn:
            for season in seasons:
                self.conn.execute(
                    "DELETE FROM tmdb_episode_cache WHERE tmdb_id = ? AND season = ?",
                    (int(tmdb_id), season),
                )
            for episode in episodes:
                self.conn.execute(
                    """INSERT INTO tmdb_episode_cache
                       (tmdb_id, season, episode, title, air_date, aired, fetched_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        int(tmdb_id), int(episode["season"]), int(episode["episode"]),
                        episode.get("title"), episode.get("air_date"),
                        int(bool(episode.get("aired"))), episode.get("fetched_at") or iso(),
                    ),
                )

    def aired_episodes(self, tmdb_id: int) -> Set[Tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT season, episode FROM tmdb_episode_cache WHERE tmdb_id = ? AND aired = 1",
            (int(tmdb_id),),
        ).fetchall()
        return {(int(row["season"]), int(row["episode"])) for row in rows}

    def cached_episodes(self, tmdb_id: int) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.conn.execute(
            """SELECT season, episode, title, air_date, aired, fetched_at
               FROM tmdb_episode_cache WHERE tmdb_id = ?
               ORDER BY season, episode""",
            (int(tmdb_id),),
        ).fetchall()]

    def tmdb_cache_fetched_at(self, tmdb_id: int) -> Optional[datetime]:
        row = self.conn.execute(
            "SELECT MAX(fetched_at) AS fetched_at FROM tmdb_episode_cache WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def tmdb_season_fetched_at(self, tmdb_id: int, season: int) -> Optional[datetime]:
        row = self.conn.execute(
            """SELECT MAX(fetched_at) AS fetched_at FROM tmdb_episode_cache
               WHERE tmdb_id = ? AND season = ?""",
            (int(tmdb_id), int(season)),
        ).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def mappings(self, server_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if server_id:
            rows = self.conn.execute(
                "SELECT * FROM media_library_mapping WHERE server_id = ? ORDER BY category",
                (server_id,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM media_library_mapping ORDER BY server_id, category").fetchall()
        return [dict(row) for row in rows]

    def upsert_mapping(self, mapping: Dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO media_library_mapping
                   (server_id, category, library_id, library_name, local_root)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(server_id, category) DO UPDATE SET
                     library_id = excluded.library_id,
                     library_name = excluded.library_name,
                     local_root = excluded.local_root""",
                (
                    mapping["server_id"], mapping["category"], mapping["library_id"],
                    mapping["library_name"], mapping.get("local_root", "/media"),
                ),
            )
