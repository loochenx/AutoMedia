"""Local candidate selection, independent of provider clients and the engine."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
import json
from typing import Any

from app.application.delivery_reservation import DeliveryReservationError, DeliveryReservationService
from app.domain import TaskState, resource_access_code, resource_share_hash, resource_url_hash
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.pipeline_store.common import SHARED_NOT_RECEIVABLE_WINDOW
from app.pipeline_store.resource_waits import NUMBERING_WAIT_DETAIL, NUMBERING_WAIT_STAGE
from app.resource_catalog import ResourceCatalog
from app.services.replacement_sources import rank_replacement_claims, replaced_source_keys, replacement_source_key


NO_LOCAL_RESOURCE = "资源库暂无已结构化且覆盖目标季集的资源；可在订阅详情预热或在资源库完成分类"
Task = dict[str, Any]
MAX_AUTOMATIC_TRANSFER_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class SearchDependencies:
    store: PipelineStore
    resources: ResourceCatalog
    subscription: Callable[[str], Task]


class SearchStage:
    def __init__(self, dependencies: SearchDependencies):
        if dependencies.store.conn is not dependencies.resources.conn:
            raise ValueError("search_connection_mismatch")
        self.dependencies = dependencies
        self.store = dependencies.store
        self.resources = dependencies.resources

    def requeue_after_rejected_transfer(self, task: Task) -> None:
        if (
            task["state"] != TaskState.FAILED.value
            or task.get("failure_stage") != "transfer"
            or not task.get("retryable")
            or task.get("forced_candidate_id")
            or task.get("delivery_hold_reason")
            or task.get("episode_hold_reason")
            or not task.get("transfer_job_id")
            or not task.get("delivery_reservation_id")
            or not DeliveryReservationService.can_rotate_failure_code(task.get("failure_code"))
        ):
            return
        transfer = self.store.get_transfer(task["transfer_job_id"])
        if (
            transfer.get("selected_file_ids")
            or task["failure_code"] == "share_preflight_failed"
            or (
                task["failure_code"] == "share_receive_rejected"
                and not self.store.known_invalid_resource(transfer["url"])
            )
        ):
            return
        subscription = self.dependencies.subscription(task["subscription_id"])
        if not subscription.get("enabled") or subscription.get("archived_at"):
            return
        candidates, _ = self.candidates_and_dead_links(task, subscription, classify=False)
        candidates = self._without_rejected_shares(candidates, task["transfer_job_id"])
        if not any(not candidate.get("auto_excluded") for candidate in candidates):
            return
        conn = self.store.conn
        reservations = DeliveryReservationService(conn)
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                current = self.store.get_task(task["id"])
                if current["updated_at"] != task["updated_at"]:
                    return
                reservation = reservations.get(task["delivery_reservation_id"])
                if (
                    reservation.phase != "failed"
                    or reservation.owner_task_id != task["id"]
                    or reservation.attempt_generation >= MAX_AUTOMATIC_TRANSFER_ATTEMPTS
                ):
                    return
                other_claim = conn.execute(
                    """SELECT 1 FROM delivery_reservation_claim
                       WHERE reservation_id=? AND state='active' AND task_id<>? LIMIT 1""",
                    (reservation.id, task["id"]),
                ).fetchone()
                if other_claim:
                    return
                reservations.prepare_confirmed_no_effect_retry(task["id"], commit=False)
                conn.execute(
                    "UPDATE resource_candidate SET selected=0 WHERE task_id=? AND selected=1",
                    (task["id"],),
                )
                self.store.transition(
                    task["id"], TaskState.PENDING_SEARCH, "transfer",
                    "原转存已确认未生效，正在尝试其他来源",
                    {"selected_candidate_id": None, "forced_candidate_id": None},
                    utcnow(), commit=False,
                )
        except DeliveryReservationError:
            # A failed response with evidence of an earlier write stays on its recovery path.
            return

    def _without_rejected_shares(self, ranked: list[Task], transfer_id: str) -> list[Task]:
        # Access codes identify a credential, not a share. A corrected code
        # remains eligible; a provider refusal applies to the share on this drive and target.
        rows = self.store.conn.execute(
            """SELECT failed.share_hash, failed.url, failed.failure_code
               FROM transfer_job prior JOIN transfer_job failed
                 ON failed.drive_id=prior.drive_id AND failed.target_dir=prior.target_dir
               WHERE prior.id=? AND failed.transfer_type='share' AND failed.state='failed'
                 AND (failed.failure_code='access_code_invalid' OR (
                      failed.updated_at>=? AND (
                          failed.failure_code IN ('share_invalid','share_expired','share_cancelled')
                          OR (failed.failure_code='share_not_receivable' AND failed.provider_code='4100018')
                      )
                 ))
                 AND NOT EXISTS (
                    SELECT 1 FROM transfer_job recovered
                    WHERE recovered.drive_id=failed.drive_id
                      AND recovered.transfer_type='share'
                      AND recovered.target_dir=failed.target_dir
                      AND COALESCE(recovered.share_hash,recovered.url_hash)=COALESCE(failed.share_hash,failed.url_hash)
                      AND recovered.state='completed' AND recovered.updated_at>failed.updated_at
                      AND (failed.failure_code<>'access_code_invalid' OR recovered.url_hash=failed.url_hash)
                 )""",
            (transfer_id, iso(utcnow() - SHARED_NOT_RECEIVABLE_WINDOW)),
        )
        rejected_shares, rejected_codes = set(), set()
        for row in rows:
            share = row["share_hash"] or resource_share_hash(row["url"])
            if row["failure_code"] == "access_code_invalid":
                rejected_codes.add((share, resource_access_code(row["url"])))
            else:
                rejected_shares.add(share)
        return [
            item for item in ranked
            if item.get("transfer_type") != "share" or (
                item["share_hash"] not in rejected_shares
                and (item["share_hash"], resource_access_code(item["health_url"])) not in rejected_codes
            )
        ]

    def candidates_and_dead_links(
        self, task: Task, subscription: Task, *, classify: bool = True,
    ) -> tuple[list[Task], list[Task]]:
        context=json.loads(task.get('delivery_context_json') or '{}')
        identity=context.get('episode_identity_id') if task['media_kind'] == 'tv' else None
        if task['media_kind'] == 'tv' and not identity:
            return [], []
        if classify:
            self.resources.classify_subscription_work(subscription)
            if identity:
                from app.repositories import write_transaction
                from app.services.episode_identity.source_projection import project_source_page
                with write_transaction(self.store.conn):
                    series = self.store.conn.execute("SELECT series_id FROM episode_identity WHERE id=?", (identity,)).fetchone()
                    if series:
                        project_source_page(self.store.conn, series["series_id"], checkpoint=lambda: None)
        ranked = self.resources.structured_search(
            int(task["tmdb_id"]),
            task["media_kind"],
            int(task.get("season") or 0),
            int(task.get("episode") or 0),
            subscription.get("resolution"),
            subscription.get("quality"),
            100,
            episode_identity_id=identity,
            **({"preferred_source": subscription["preferred_source"]} if subscription.get("preferred_source") else {}),
        )
        excluded = replaced_source_keys(self.store.conn, task.get("replaces_task_id"))
        if excluded:
            ranked = [item for item in ranked if replacement_source_key(item["url"]) not in excluded]
        if identity and task.get("replaces_task_id"):
            from app.services.episode_identity.confirmed_pack import pinned_pack
            pack = pinned_pack(self.store.conn, task)
            if pack:
                ranked = [item for item in ranked if item["resource_id"] == pack["resource"]
                          and item["share_hash"] == pack["share"] and item["transfer_type"] == "magnet"]
            rank_replacement_claims(self.store.conn, identity, ranked)
        shares = [item for item in ranked if item.get("transfer_type") == "share"]
        invalid = self.store.known_invalid_resources([item["url"] for item in shares])
        verdicts = self.store.dead_link_verdicts(
            [item.get("health_url") or item["url"] for item in shares]
        )
        usable, dead = [], []
        for item in ranked:
            if item.get("transfer_type") != "share":
                usable.append(item)
            elif item["share_hash"] not in invalid:
                verdict = verdicts.get(resource_url_hash(item.get("health_url") or item["url"]))
                if verdict is not None:
                    dead.append(verdict)
                else:
                    usable.append(item)
        return usable, dead

    def eligible_candidates(
        self, task: Task, subscription: Task, *, classify: bool = False,
    ) -> tuple[list[Task], list[Task]]:
        ranked, dead = self.candidates_and_dead_links(task, subscription, classify=classify)
        if task.get("transfer_job_id") and not task.get("retry_transfer_id"):
            ranked = self._without_rejected_shares(ranked, task["transfer_job_id"])
        return ranked, dead

    def waiting_detail(self, subscription: Task) -> str:
        if subscription.get("kind") != "tv":
            return NO_LOCAL_RESOURCE
        seasons = self.resources.pending_publisher_seasons(subscription)
        if not seasons:
            return NO_LOCAL_RESOURCE
        count = self.resources.pending_season_resource_count(subscription, seasons)
        if not count:
            return NO_LOCAL_RESOURCE
        label = "、".join(f"第 {season} 季" for season in seasons)
        return (
            f"{NUMBERING_WAIT_DETAIL}本剧另有 {count} 条标着{label}的来源待核对编号，"
            f"不代表覆盖本集；可在「更多 → 剧集映射」核对"
        )

    def wait_for_link_verdicts(self, task: Task, verdicts: Sequence[Task]) -> None:
        expiries = [
            moment
            for moment in (parse_iso(row.get("expires_at")) for row in verdicts)
            if moment is not None
        ]
        run_at = min(expiries) if expiries else utcnow() + timedelta(minutes=30)
        if run_at <= utcnow():
            run_at = utcnow() + timedelta(minutes=30)
        detail = (
            f"资源库有 {len(verdicts)} 条能对上的资源，链接刚被判定失效；"
            f"等这次判定过期后会自动重试，也可以在这一集里手动指定别的来源"
        )
        self.store.transition(
            task["id"],
            TaskState.PENDING_SEARCH,
            "link_check",
            detail,
            {"selected_candidate_id": None, "forced_candidate_id": None},
            run_at,
            quiet=self.store.last_event_detail(task["id"]) == detail,
        )

    async def run(self, task: Task) -> None:
        self.store.transition(
            task["id"], TaskState.SEARCHING, "search", "开始检索本地统一资源库", quiet=True
        )
        subscription = self.dependencies.subscription(task["subscription_id"])
        if not subscription.get("enabled"):
            self.store.transition(
                task["id"], TaskState.PENDING_SEARCH, "search", "订阅已暂停，等待恢复后继续搜索"
            )
            return
        # Guessed seasons are checked at the transfer boundary by reading files.
        # This stage ranks local facts; it never starts a provider search.
        ranked, dead_links = self.eligible_candidates(task, subscription, classify=True)
        candidates = self.store.replace_candidates(task["id"], ranked)
        if not candidates:
            if dead_links:
                self.wait_for_link_verdicts(task, dead_links)
            else:
                detail = self.waiting_detail(subscription)
                self.store.transition(
                    task["id"],
                    TaskState.WAITING_RESOURCE,
                    "search" if detail == NO_LOCAL_RESOURCE else NUMBERING_WAIT_STAGE,
                    detail,
                    quiet=self.store.last_event_detail(task["id"]) == detail,
                )
            return
        # Do not select an old whole-source receipt only to hit the duplicate
        # guard. A new catalog entry wakes WAITING_RESOURCE normally.
        if all(item.get("prior_download_warning") for item in candidates):
            detail = "现有候选均有历史下载记录，等待其他来源"
            self.store.transition(task["id"], TaskState.WAITING_RESOURCE, "search", detail,
                                  quiet=self.store.last_event_detail(task["id"]) == detail)
            return
        usable = [item for item in candidates if not item.get("auto_excluded") and not item.get("prior_download_warning")]
        if not usable:
            self.store.transition(
                task["id"],
                TaskState.AWAITING_SELECTION,
                "search",
                f"这 {len(candidates)} 条候选都被自动排除了（标题含排除词，或者"
                f"同一条消息里有多个链接、认不准哪个是这部剧）；请在这里指定一条",
            )
            return
        self.store.set_fields(task["id"], attempt_count=0)
        self.store.select_candidate(task["id"], usable[0]["id"])
