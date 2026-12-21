from __future__ import annotations
from dataclasses import dataclass
from typing import Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from app.resource_catalog import ResourceCatalog
from contextlib import nullcontext
import json
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Sequence, Set

from app.domain import (
    TaskState,
    resource_access_code,
    resource_share_hash,
    canonical_share_url,
    resource_url_hash,
    resource_url_with_access,
    transfer_label,
    transfer_type_for_url,
)

from app.pipeline_store.common import utcnow, iso
from app.contracts.task_status import can_select_task_candidate


@dataclass(frozen=True)
class PipelineStoreCandidatesDependencies:
    _add_event_locked: Callable[..., None]
    get_task: Callable[..., Dict[str, Any]]
    transition: Callable[..., Dict[str, Any]]
    catalog: Callable[[], ResourceCatalog]


class PipelineStoreCandidates:
    def __init__(self, conn: sqlite3.Connection, dependencies: PipelineStoreCandidatesDependencies):
        self.conn = conn
        self.dependencies = dependencies

    def replace_candidates(
        self, task_id: str, candidates: Sequence[Dict[str, Any]], *, commit: bool = True
    ) -> List[Dict[str, Any]]:
        now = iso()
        if not commit and not self.conn.in_transaction:
            raise RuntimeError("candidate_replace_requires_transaction")
        with self.conn if commit else nullcontext():
            self.conn.execute("DELETE FROM resource_candidate WHERE task_id = ?", (task_id,))
            for candidate in candidates:
                proof = candidate.get("origin_evidence_sha256")
                if "origin_evidence_sha256" not in candidate and candidate.get("origin_id"):
                    from app.services.candidate_evidence import current_origin_fingerprint
                    proof = current_origin_fingerprint(self.conn, candidate["origin_id"])
                self.conn.execute(
                    """INSERT OR IGNORE INTO resource_candidate
                       (id, task_id, title, url, transfer_type, url_hash, source, title_matched,
                        season_matched, episode_matched, high_confidence,
                        resolution, video_codec, dynamic_range, quality_score,
                        published_at, work_title, resource_id, origin_id, share_hash,
                        sources_json, match_reasons_json, auto_excluded, source_count,
                        coverage_kind, covered_episode_count, selected, created_at, origin_evidence_sha256, source_preferred)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
                    (
                        candidate.get("id") or str(uuid.uuid4()),
                        task_id,
                        candidate["title"],
                        candidate["url"],
                        candidate.get("transfer_type") or transfer_type_for_url(candidate["url"]),
                        resource_url_hash(candidate.get("health_url") or candidate["url"]),
                        candidate.get("source", "盘搜"),
                        int(candidate.get("title_matched", False)),
                        int(candidate.get("season_matched", False)),
                        int(candidate.get("episode_matched", False)),
                        int(candidate.get("high_confidence", False)),
                        candidate.get("resolution"),
                        candidate.get("video_codec"),
                        candidate.get("dynamic_range"),
                        int(candidate.get("quality_score") or 0),
                        candidate.get("published_at"),
                        candidate.get("work_title"),
                        candidate.get("resource_id"),
                        candidate.get("origin_id"),
                        candidate.get("share_hash") or resource_share_hash(candidate["url"]),
                        json.dumps(
                            candidate.get("sources") or [candidate.get("source", "盘搜")],
                            ensure_ascii=False,
                        ),
                        json.dumps(candidate.get("match_reasons") or [], ensure_ascii=False),
                        int(bool(candidate.get("auto_excluded"))),
                        int(candidate.get("source_count") or 1),
                        candidate.get("coverage_kind"),
                        int(candidate.get("coverage_episode_count") or 0),
                        now,
                        proof,
                        int(bool(candidate.get("source_preferred"))),
                    ),
                )
        return self.candidates(task_id)

    def wake_waiting_resources(
        self, tmdb_id: int, media_kind: str, season: Optional[int] = None
    ) -> int:
        """Wake only tasks whose local catalog may now contain a resource."""

        from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL

        clauses = [
            "state = 'waiting_resource'",
            "delivery_hold_reason IS NULL",
            "episode_hold_reason IS NULL",
            "lease_until IS NULL AND history_hidden_at IS NULL",
            "completion_policy='asset_delivery_v1'",
            "transfer_job_id IS NULL AND delivery_reservation_id IS NULL",
            "forced_candidate_id IS NULL AND selected_candidate_id IS NULL",
            "cloud_file_id IS NULL AND transferred_cloud_file_id IS NULL",
            "organizer_intent_json IS NULL AND delivery_intent_id IS NULL AND delivery_receipt_id IS NULL",
            ACTIVE_SUBSCRIPTION_SQL,
            "tmdb_id = ?",
            "media_kind = ?",
        ]
        params: List[Any] = [int(tmdb_id), media_kind]
        if media_kind == "tv" and season:
            clauses.append("season = ?")
            params.append(int(season))
        now = iso()
        with self.conn:
            changed = self.conn.execute(
                f"""UPDATE pipeline_task SET state = 'pending_search', next_run_at = ?,
                    lease_until = NULL, updated_at = ? WHERE {' AND '.join(clauses)}""",
                (now, now, *params),
            ).rowcount
        # 这里不记事件。资源库每进一批新东西就唤醒一次，而绝大多数唤醒的结局
        # 是「还是没有」——记下来就是每隔几分钟往时间线里塞一句「重新匹配本地
        # 资源」。它说的是「我们又看了一眼」，不是「情况变了」，情况真变了下一
        # 步自己会说。这一句连同它前后那两句，曾经占了 pipeline_event 全表的
        # 99.5%（43.5 万行里的 43.4 万行）。
        return changed

    def _prior_download_warning(self, task_id: str, url: str) -> str | None:
        prior = self.conn.execute("""
            SELECT old.season, old.episode FROM pipeline_task task
            JOIN episode_transfer_submission s ON s.drive_id=json_extract(task.delivery_context_json,'$.drive_id')
            JOIN pipeline_task old ON old.id=s.task_id AND old.tmdb_id=task.tmdb_id
            JOIN transfer_job j ON j.id=s.transfer_job_id
            WHERE task.id=? AND s.source_sha256=? AND s.no_effect_at IS NULL AND s.whole_pack=1
              AND task.media_kind='tv' AND (old.season,old.episode)<>(task.season,task.episode)
              AND j.state='completed' AND json_valid(j.submit_result_json)
              AND json_type(j.submit_result_json,'$.snapshotTruncated')='true'
            ORDER BY j.updated_at DESC LIMIT 1""", (task_id, resource_share_hash(url))).fetchone()
        if prior:
            return (f"同一资源已用于 S{prior[0]:02d}E{prior[1]:02d}，历史清单不完整。"
                    "请先核对跨季编号或选择其他来源，不会重复下载。")
        return None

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
               -- 自动选源取的就是这一列的第一条，界面上排在最前的那张卡片必须
               -- 是同一条，否则「为什么选了它」在页面上讲不通。发布时间是排序
               -- 里真正的平局裁判：画质和来源数相同时取最新的一版。
               ORDER BY high_confidence DESC, quality_score DESC, candidate.source_preferred DESC,
                        source_count DESC, COALESCE(candidate.published_at, '') DESC,
                        created_at ASC""",
            (task_id,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item.pop("source_preferred", None)
            for key in (
                "title_matched",
                "season_matched",
                "episode_matched",
                "high_confidence",
                "selected",
                "link_cache_hit",
                "auto_excluded",
            ):
                item[key] = bool(item[key])
            for source_key in ("sources_json", "match_reasons_json"):
                public_key = source_key.removesuffix("_json")
                try:
                    item[public_key] = json.loads(item.pop(source_key) or "[]")
                except json.JSONDecodeError:
                    item[public_key] = []
            # UI hint only. Selection independently validates the reviewed proof.
            item["requires_numbering_confirmation"] = (
                "已核对来源编号，转存需另行确认" in item["match_reasons"]
            )
            if not internal and item["requires_numbering_confirmation"]:
                item["prior_download_warning"] = self._prior_download_warning(task_id, item["url"])
            item["access_code_configured"] = bool(item.get("_access_code"))
            item["access_code"] = str(item.get("_access_code") or "") or None
            item["share_url"] = canonical_share_url(
                str(item.get("url") or ""),
                str(item.get("access_code") or ""),
            )
            item["shareURL"] = item["share_url"]
            item["transfer_type"] = item.get("transfer_type") or transfer_type_for_url(
                item.get("url") or ""
            )
            if item["transfer_type"] != "share":
                item["access_code"] = None
                item["access_code_configured"] = False
                item["share_url"] = item.get("url") or ""
                item["shareURL"] = item["share_url"]
            item["transferType"] = item["transfer_type"]
            item["transferLabel"] = transfer_label(item["transfer_type"])
            item["transfer_url"] = item["share_url"]
            item["transferUrl"] = item["share_url"]
            item["link_check_applicable"] = item["transfer_type"] == "share"
            item["linkCheckApplicable"] = item["link_check_applicable"]
            if not item["link_check_applicable"]:
                item["link_state"] = "not_applicable"
                item["linkState"] = "not_applicable"
            if not internal:
                item.pop("_access_code", None)
                item.pop("origin_evidence_sha256", None)
            result.append(item)
        if not internal:
            # Only the UI needs the normalized name; the engine matches on
            # url_hash and would just pay for the extra queries.
            self._attach_display_names(result)
        return result

    def _attach_display_names(self, items: List[Dict[str, Any]]) -> None:
        """Name candidates the way the resource library names the same item.

        The stored title is the provider's raw caption; the catalog already
        derives "剧名（年份）· S01E05" from the structured binding.
        """
        profiles = self.dependencies.catalog().display_profiles_for(
            [str(item["resource_id"]) for item in items if item.get("resource_id")]
        )
        if not profiles:
            return
        for item in items:
            profile = profiles.get(str(item.get("resource_id") or ""))
            if not profile:
                continue
            for key in ("displayName", "displayTitle", "coverageLabel", "structuredKind"):
                item[key] = profile.get(key)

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
                    (
                        resource_url_hash(check["url"]),
                        check["state"],
                        check.get("summary"),
                        check.get("checked_at") or now,
                        check.get("expires_at"),
                        int(bool(check.get("cache_hit"))),
                        now,
                    ),
                )

    def active_link_health(self, url: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT * FROM resource_link_health WHERE url_hash = ?
               AND (expires_at IS NULL OR expires_at > ?)""",
            (resource_url_hash(url), iso()),
        ).fetchone()
        return dict(row) if row else None

    def dead_link_verdicts(self, urls: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """这几条链接里，哪些刚被判定失效——只算判定还没过期的。

        ``select_candidate`` 拿这一列挡下已确认失效的分享，所以排名也不该把它们
        端上来：排出来的第一名如果正好是刚被判死的那条，自动选中当场抛错。判定
        自己会过期，过期之后这里就不再拦——这和「永久失效」是两件事，后者要
        PanSou 和 115 都说话才算。

        整行返回而不只是一个名单，是因为判定什么时候过期决定了任务什么时候该再
        醒来：等的是一个到点自己失效的结论，就该把闹钟定在那个点上。
        """

        hashes = list(dict.fromkeys(resource_url_hash(url) for url in urls))
        if not hashes:
            return {}
        marks = ",".join("?" for _ in hashes)
        rows = self.conn.execute(
            f"""SELECT * FROM resource_link_health
                 WHERE url_hash IN ({marks}) AND state = 'bad'
                   AND (expires_at IS NULL OR expires_at > ?)""",
            (*hashes, iso()),
        ).fetchall()
        return {row["url_hash"]: dict(row) for row in rows}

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
        invalid_clause = f"""({invalid_clause}) AND NOT EXISTS (
            SELECT 1 FROM pipeline_task held WHERE held.id=resource_candidate.task_id
              AND held.delivery_hold_reason IS NOT NULL
        )"""
        invalid_selected = {
            row["task_id"]
            for row in self.conn.execute(
                f"SELECT task_id FROM resource_candidate WHERE selected = 1 AND ({invalid_clause})"
            ).fetchall()
        }
        deleted = int(
            self.conn.execute(
                f"SELECT COUNT(*) AS count FROM resource_candidate WHERE {invalid_clause}"
            ).fetchone()["count"]
        )
        requeued = 0
        now = iso()
        with self.conn:
            self.conn.execute(f"DELETE FROM resource_candidate WHERE {invalid_clause}")
            empty_waiting = {
                row["id"]
                for row in self.conn.execute(
                    """SELECT p.id FROM pipeline_task p
                       WHERE p.state = 'awaiting_selection'
                         AND p.delivery_hold_reason IS NULL
                         AND NOT EXISTS (
                           SELECT 1 FROM resource_candidate c WHERE c.task_id = p.id
                         )"""
                ).fetchall()
            }
            for task_id in empty_waiting | invalid_selected:
                row = self.conn.execute(
                    "SELECT * FROM pipeline_task WHERE id = ?", (task_id,)
                ).fetchone()
                if not row or row["delivery_hold_reason"]:
                    continue
                state = row["state"]
                if state in {"awaiting_selection", "pending_transfer"}:
                    self.conn.execute(
                        """UPDATE pipeline_task SET state = 'pending_search',
                           selected_candidate_id = NULL, lease_until = NULL,
                           failure_stage = NULL, failure_code = NULL,
                           failure_detail = NULL, retryable = 0,
                           next_run_at = ?, updated_at = ? WHERE id = ?""",
                        (now, now, task_id),
                    )
                    self.dependencies._add_event_locked(
                        task_id,
                        row["subscription_id"],
                        "search",
                        state,
                        "pending_search",
                        "已清理与媒体标题无关的历史候选，重新搜索",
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
                    self.dependencies._add_event_locked(
                        task_id,
                        row["subscription_id"],
                        "transfer",
                        state,
                        "failed",
                        "所选资源与媒体标题不匹配，已停止任务",
                        "error",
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

    def select_candidate(
        self, task_id: str, candidate_id: str, force: bool = False, *, confirm_reviewed_numbering: bool = False,
        expected_decision_at: str | None = None,
    ) -> Dict[str, Any]:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            task = self.dependencies.get_task(task_id)
            from app.services.episode_eligibility import subscription_wants_task
            if task.get("subscription_id") and not subscription_wants_task(self.conn, task_id):
                raise ValueError("订阅已暂停、归档或范围已变化，请刷新订阅后再选源")
            # An inbox decision belongs to this pending snapshot. A second browser
            # must not select a different candidate after the first has queued transfer.
            if expected_decision_at is not None and (
                task["state"] != "awaiting_selection" or task["updated_at"] != expected_decision_at
            ):
                raise ValueError("这项待办已变化，请查看最新结果")
            if task.get("lease_until") and task["lease_until"] > iso():
                raise ValueError("任务正在处理，请稍后选源")
            if task["state"] == "failed" and not can_select_task_candidate(task):
                raise ValueError("该失败任务不能直接换源，请先核对原转存结果")
            return self._select_candidate_locked(
                task_id, candidate_id, force, confirm_reviewed_numbering=confirm_reviewed_numbering,
            )

    def _select_candidate_locked(
        self, task_id: str, candidate_id: str, force: bool, *, confirm_reviewed_numbering: bool = False
    ) -> Dict[str, Any]:
        candidate = self.conn.execute(
            """SELECT candidate.*, origin.access_code AS _access_code
               FROM resource_candidate candidate
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.id = ? AND candidate.task_id = ?""",
            (candidate_id, task_id),
        ).fetchone()
        if candidate is None:
            raise KeyError(candidate_id)
        task=self.dependencies.get_task(task_id)
        reviewed = False
        if task['media_kind'] == 'tv':
            from app.services.episode_identity.candidates import candidate_proof
            from app.contracts.episode_identity import EpisodeIdentityError
            from app.application.pipeline_delivery_context import DeliveryContextError
            from app.services.episode_identity.numbering_review import PREFIX
            try:
                proof = candidate_proof(
                    self.conn,task,dict(candidate),confirming_reviewed_numbering=confirm_reviewed_numbering,
                )
                reviewed = (proof.claim.variant_id or '').startswith(PREFIX)
            except (EpisodeIdentityError,DeliveryContextError) as exc:
                if str(exc) == "reviewed_numbering_transfer_requires_explicit_source":
                    raise ValueError("来源编号已确认，请单独确认提交 115 转存") from None
                raise ValueError('资源编号尚未对应当前剧集，请先核对该来源编号') from None
            if reviewed and not confirm_reviewed_numbering:
                raise ValueError("来源编号已确认，请单独确认提交 115 转存")
        if reviewed and (warning := self._prior_download_warning(task_id, candidate["url"])):
            raise ValueError(warning)
        transfer_type = candidate["transfer_type"] or transfer_type_for_url(candidate["url"])
        health = (
            None
            if transfer_type != "share"
            else self.active_link_health(
                resource_url_with_access(candidate["url"], candidate["_access_code"])
            )
        )
        if transfer_type == "share" and health and health["state"] == "bad":
            raise ValueError("已确认失效的分享链接不能转存")
        self.conn.execute(
            "UPDATE resource_candidate SET selected = 0 WHERE task_id = ?", (task_id,)
        )
        self.conn.execute(
            "UPDATE resource_candidate SET selected = 1 WHERE id = ?", (candidate_id,)
        )
        target = TaskState.PENDING_TRANSFER
        return self.dependencies.transition(
            task_id,
            target,
            "search",
            "已选择资源",
            {
                "selected_candidate_id": candidate_id,
                "forced_candidate_id": candidate_id if force or reviewed else None,
            },
            utcnow(),
            commit=False,
        )

    def selected_candidate(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT candidate.*, origin.access_code AS _access_code,
                      origin.season_guessed AS season_guessed
               FROM resource_candidate candidate
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE candidate.task_id = ? AND candidate.selected = 1 LIMIT 1""",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        # 检索出来的候选把访问码存在来源上，人工粘进来的那条没有来源，访问码
        # 只存在于 URL 自己身上。两个地方都读，是因为转存链路只认 transfer_url
        # ——少了访问码，115 会拿「请输入访问码」把整个转存挡回来。
        result["access_code"] = (
            str(result.get("_access_code") or "").strip()
            or resource_access_code(result["url"])
            or None
        )
        result["transfer_url"] = resource_url_with_access(result["url"], result["access_code"])
        result["transfer_type"] = result.get("transfer_type") or transfer_type_for_url(
            result["url"]
        )
        result.pop("_access_code", None)
        return result
