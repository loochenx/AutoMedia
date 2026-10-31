"""Local candidate selection, independent of provider clients and the engine."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
import json
from typing import Any

from app.domain import TaskState, resource_url_hash
from app.pipeline_store import PipelineStore, parse_iso, utcnow
from app.resource_catalog import ResourceCatalog


NO_LOCAL_RESOURCE = "资源库暂无已结构化且覆盖目标季集的资源；可在订阅详情预热或在资源库完成分类"
Task = dict[str, Any]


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

    def candidates_and_dead_links(
        self, task: Task, subscription: Task, *, classify: bool = True
    ) -> tuple[list[Task], list[Task]]:
        context=json.loads(task.get('delivery_context_json') or '{}')
        identity=context.get('episode_identity_id') if context.get('schema')==2 else None
        if classify and identity is None:
            self.resources.classify_for_subscription(subscription)
        ranked = self.resources.structured_search(
            int(task["tmdb_id"]),
            task["media_kind"],
            int(task.get("season") or 0),
            int(task.get("episode") or 0),
            subscription.get("resolution"),
            subscription.get("quality"),
            100,
            episode_identity_id=identity,
        )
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
            f"尚无该集经过核对的资源。本剧另有 {count} 条标着{label}的来源待核对编号，"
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
        ranked, dead_links = self.candidates_and_dead_links(task, subscription)
        candidates = self.store.replace_candidates(task["id"], ranked)
        if not candidates:
            if dead_links:
                self.wait_for_link_verdicts(task, dead_links)
            else:
                detail = self.waiting_detail(subscription)
                self.store.transition(
                    task["id"],
                    TaskState.WAITING_RESOURCE,
                    "search",
                    detail,
                    quiet=self.store.last_event_detail(task["id"]) == detail,
                )
            return
        usable = [item for item in candidates if not item.get("auto_excluded")]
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
