"""Job orchestration: enqueue entry points and the per-kind handlers."""

import asyncio
import re
import sqlite3
import time
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from app.db import StrmOrphanRepo
from app.domain import (
    SETTLED_STATE_SQL,
    CandidateMatcher,
    EpisodeFileMatcher,
    TaskState,
)
from app.pipeline_store import iso, utcnow
from app.profiling import aspan
from app.services.pan115 import (
    Pan115AccessCodeError,
    Pan115ShareInvalidError,
    Pan115ShareUncertainError,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
    failure_code_for,
    safe_error_text,
)
from app.services.organizer import (
    VIDEO_EXTENSIONS,
    decision_lines,
    identity_title,
    is_movie_extra,
)
from app.job_center.operations import OPERATIONS_BY_ID
from app.services.pansou import PansouSearchError
from app.services.share_pick import SHARE_WALK_NOTES, build_preview, names_work
from app.services.season_alias import (
    AliasCandidate,
    AliasRuleStore,
    SeasonAliasStore,
    SiblingStore,
    candidate_landing,
    candidate_offsets,
    choose_group,
    decide,
    family_marker,
    group_candidate,
    identity_mapping,
    rows_landing,
    score_candidates,
    sibling_candidates,
    sibling_relation,
    sibling_season_candidates,
    usable_groups,
)
from app.services.scraper import (
    MetadataScraper,
    scrape_many,
    tmdb_id_from_folder,
)
from app.services.strm import (
    atomic_write_text,
    build_strm_url,
    is_loopback_base_url,
    parse_redirect_url,
)
from app.services.strm_plan import (
    APPLY_SAFE,
    APPLY_TAKEOVER,
    build_plan,
    walk_cloud,
    walk_cloud_entries,
)

from .constants import (
    TELEGRAM_EGRESS_FAILURE_CODES,
    TELEGRAM_SYNC_MAX_ATTEMPTS,
    TELEGRAM_SYNC_MIN_STALL_SECONDS,
    TELEGRAM_SYNC_TIMEOUT_SECONDS,
    _CancelledAtCheckpoint,
    _JobDeferred,
    _JobExecutionError,
    _json,
    logger,
)
from .store import JobStore


def _as_datetime(value: Any) -> Optional[datetime]:
    """Read a stored timestamp, treating a naive one as UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class JobCenter:
    def __init__(self, conn: sqlite3.Connection, pipeline: Any, telegram: Any):
        self.conn = conn
        self.pipeline = pipeline
        self.telegram = telegram
        self.store = JobStore(conn)
        self.worker_task: Optional[asyncio.Task] = None
        self.worker_tasks: Dict[str, List[asyncio.Task]] = {}
        self._pansou_lock = asyncio.Lock()
        self._telegram_lock = asyncio.Lock()
        # 不能用 0.0 当「还没清理过」：time.monotonic() 数的是开机以来的
        # 秒数，一台刚起来的机器读出来就是个小数字，减 0 之后小于间隔，
        # 于是「从没跑过」被当成「刚跑过」，开机后头五分钟一次都不清。
        self._pruned_at: float = float("-inf")
        self.closed = False

    def start(self) -> None:
        if any(not task.done() for tasks in self.worker_tasks.values() for task in tasks):
            return
        recover_sync_jobs = getattr(self.telegram, "recover_sync_jobs", None)
        if callable(recover_sync_jobs):
            recovered_sync = recover_sync_jobs()
            if recovered_sync:
                logger.info("Recovered %s Telegram sync child jobs", recovered_sync)
        recover_index = getattr(self.telegram, "recover_recent_index_channels", None)
        if callable(recover_index):
            recovered_index = recover_index()
            if recovered_index:
                logger.info("Recovered %s Telegram recent-index channels", recovered_index)
        replaced = self.store.supersede_legacy_recent_indexes("v2")
        recovered = self.store.recover()
        compacted = self.store.compact_queued_automatic()
        if recovered:
            logger.info("Recovered %s unified jobs", recovered)
        if compacted:
            logger.info("Coalesced %s duplicate automatic jobs", compacted)
        self.closed = False
        self.worker_tasks = {
            "system": [asyncio.create_task(self._worker("system"), name="job-system")],
            "resources": [asyncio.create_task(self._worker("resources"), name="job-resources")],
            # Emby and Telegram are independent integrations. Two slots keep a
            # large Telegram import from delaying the local media snapshot.
            "sync": [
                asyncio.create_task(self._worker("sync"), name="job-sync-1"),
                asyncio.create_task(self._worker("sync"), name="job-sync-2"),
            ],
        }
        # Compatibility for readiness checks and older callers.
        self.worker_task = self.worker_tasks["system"][0]
        if replaced:
            self.enqueue_telegram_recent_index("migration")
            logger.info("Queued a clean Telegram recent index after replacing %s legacy jobs", replaced)

    async def stop(self) -> None:
        self.closed = True
        tasks = [task for group in self.worker_tasks.values() for task in group]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self.worker_tasks = {}
        self.worker_task = None

    def enqueue_emby_sync(self, source: str = "manual", force: bool = True) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="sync", kind="emby_sync", title="Emby 媒体库同步",
            source=source, target_type="media_library", target_id="all",
            mode="force" if force else "incremental",
            priority=20 if source == "manual" else 50,
            metadata={"force": bool(force)}, progress_total=4, progress_unit="阶段",
        ))

    def enqueue_reconcile(
        self, subscription_id: Optional[str] = None, source: str = "manual",
        sync_emby: bool = False, prewarm_after_reconcile: bool = False,
    ) -> Dict[str, Any]:
        title = "全部订阅缺集核对" if not subscription_id else "订阅缺集核对"
        return self._public(self.store.enqueue(
            module="system", kind="subscription_reconcile", title=title,
            source=source, target_type="subscription",
            target_id=subscription_id or "all",
            mode="with_emby" if sync_emby else "reconcile",
            priority=20 if source == "manual" else 50,
            metadata={
                "syncEmby": bool(sync_emby),
                "prewarmAfterReconcile": bool(prewarm_after_reconcile),
            },
            progress_unit="订阅", indeterminate=True,
        ))

    def enqueue_prewarm(
        self, subscription_id: str, source: str = "manual",
        reason: str = "manual", force: bool = True,
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="resources", kind="resource_prewarm", title="资源预热",
            source=source, target_type="subscription", target_id=subscription_id,
            mode=reason, priority=20 if source == "manual" else 80,
            metadata={"reason": reason, "force": bool(force)},
            progress_unit="查询", indeterminate=True,
        ))

    def enqueue_subscription_restart(
        self, subscription_id: str, source: str = "manual",
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="system", kind="subscription_restart",
            title="重新执行订阅流程", source=source,
            target_type="subscription", target_id=subscription_id,
            mode="full", priority=20 if source == "manual" else 50,
            metadata={"forcePansou": True}, progress_total=4,
            progress_unit="阶段",
        ))

    def enqueue_resource_refresh(
        self, source: str = "scheduled",
    ) -> Dict[str, Any]:
        """Create the single, budgeted refresh owner for all subscriptions."""

        return self._public(self.store.enqueue(
            module="resources", kind="subscription_resource_refresh",
            title="PanSou 订阅资源刷新", source=source,
            target_type="subscription_refresh", target_id="eligible",
            # The dedupe key intentionally stays identical for scheduled and
            # manual invocations so a click cannot create a concurrent sweep.
            mode="conditional", priority=20 if source == "manual" else 80,
            metadata={"ignoreTiming": source == "manual", "queryLimit": 20},
            progress_total=20, progress_unit="查询",
        ))

    def enqueue_resource_search(
        self,
        task_id: str,
        query: str,
        media_kind: str,
        season: int,
        source: str = "subscription",
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="resources",
            kind="pansou_search",
            title=f"PanSou 检索 · {query}",
            source=source,
            target_type="pipeline_task",
            target_id=task_id,
            mode=f"{media_kind}:S{int(season or 0)}:{query}",
            priority=10 if source == "manual" else 60,
            metadata={
                "query": query,
                "mediaKind": media_kind,
                "season": int(season or 0),
                "taskId": task_id,
            },
            progress_total=1,
            progress_unit="查询",
        ))

    def enqueue_telegram_sync(
        self, channel_id: str, mode: str, source: str = "manual",
    ) -> Dict[str, Any]:
        if mode == "recent_full":
            return self.enqueue_telegram_recent_index(source, channel_id)
        title = {
            "backfill": "Telegram 30 天回溯",
        }.get(mode, "Telegram 增量同步")
        return self._public(self.store.enqueue(
            module="sync", kind="telegram_sync", title=title, source=source,
            target_type="telegram_channel", target_id=channel_id, mode=mode,
            priority=20 if source == "manual" else 50,
            metadata={"mode": mode}, progress_unit="消息", indeterminate=True,
        ))

    def enqueue_telegram_recent_index(
        self, source: str = "manual", channel_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        since_at = iso(utcnow() - timedelta(days=30))
        return self._public(self.store.enqueue(
            module="sync", kind="telegram_recent_index",
            title=("Telegram 近 30 天全部 115 资源入库" if not channel_id
                   else "Telegram 近 30 天 115 资源入库"),
            source=source, target_type="telegram_channel", target_id=channel_id or "enabled",
            mode="recent_30d", priority=30 if source == "manual" else 60,
            metadata={
                "sinceAt": since_at,
                "channelId": channel_id,
                "extractorVersion": "v2",
            },
            progress_unit="消息", indeterminate=True,
        ))

    def enqueue_telegram_access_code_backfill(
        self, source: str = "manual",
    ) -> Dict[str, Any]:
        candidates = self.telegram.access_code_backfill_candidates()
        result = self.store.enqueue(
            module="sync", kind="telegram_access_code_backfill",
            title="Telegram 缺失访问码回补", source=source,
            target_type="telegram_access_code", target_id="all",
            mode="existing_origins", priority=20 if source == "manual" else 60,
            metadata={
                "items": candidates["items"], "cursor": 0,
                "missingOrigins": candidates["missingOrigins"],
                "recoverableMessages": candidates["recoverableMessages"],
                "processed": 0, "recovered": 0, "noCode": 0,
                "unavailable": 0, "failed": 0,
            },
            progress_total=candidates["recoverableMessages"], progress_unit="消息",
        )
        payload = self._public(result)
        payload.update({
            "missingOrigins": candidates["missingOrigins"],
            "recoverableMessages": candidates["recoverableMessages"],
        })
        return payload

    def enqueue_telegram_access_code_reconcile(
        self, source: str = "manual",
    ) -> Dict[str, Any]:
        candidates = self.telegram.access_code_reconcile_candidates()
        result = self.store.enqueue(
            module="sync", kind="telegram_access_code_reconcile",
            title="Telegram 多网盘访问码复核", source=source,
            target_type="telegram_access_code", target_id="all",
            mode="existing_origins", priority=20 if source == "manual" else 60,
            metadata={
                "items": candidates["items"], "cursor": 0,
                "originCount": candidates["originCount"],
                "messageCount": candidates["messageCount"],
                "processed": 0, "corrected": 0, "cleared": 0,
                "review": 0, "unavailable": 0, "failed": 0,
            },
            progress_total=candidates["messageCount"], progress_unit="消息",
        )
        payload = self._public(result)
        payload.update({
            "originCount": candidates["originCount"],
            "messageCount": candidates["messageCount"],
        })
        return payload

    def enqueue_index_clear(
        self, channel_id: Optional[str], source: str = "manual"
    ) -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="sync", kind="telegram_index_clear",
            title="Telegram 频道索引清理", source=source,
            target_type="telegram_channel", target_id=channel_id or "all",
            priority=20, metadata={}, progress_total=1, progress_unit="项",
        ))

    def enqueue_batch_retry(
        self, task_ids: Iterable[str], source: str = "manual"
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in task_ids))[:100]
        key = ",".join(sorted(unique))
        return self._public(self.store.enqueue(
            module="system", kind="batch_retry", title="批量重试媒体任务",
            source=source, target_type="pipeline_batch",
            target_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty",
            priority=20, metadata={"taskIds": unique},
            progress_total=len(unique), progress_unit="任务",
        ))

    def enqueue_strm_rebuild(self, source: str = "manual") -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="system", kind="strm_rebuild", title="重建 STRM 文件",
            source=source, target_type="strm_library", target_id="all",
            priority=20, metadata={}, progress_total=1, progress_unit="文件",
        ))

    def enqueue_series_status(self, source: str = "manual") -> Dict[str, Any]:
        return self._public(self.store.enqueue(
            module="system", kind="series_status", title="更新剧集播出状态",
            source=source, target_type="library", target_id="all",
            priority=30, metadata={}, progress_total=1, progress_unit="部",
        ))

    def enqueue_temp_organize(
        self, source: str = "manual", *, preview: bool = False
    ) -> Dict[str, Any]:
        """整理 115 临时目录，或者先只把要做的事说一遍。

        ``preview`` 一个字节都不写：认领、集号、去重判定全跑，删除、改名、
        搬运、改任务、排后续作业一概不做。它会删文件，所以「先看一眼」这条
        路必须存在。
        """
        return self._public(self.store.enqueue(
            module="system", kind="temp_organize",
            title="整理 115 临时目录（预演）" if preview else "整理 115 临时目录",
            source=source, target_type="cloud_temp_dir", target_id="all",
            mode="preview" if preview else None,
            priority=20, metadata={}, progress_total=1, progress_unit="文件",
        ))

    GENERATE_MODES = ("preview", "apply", "takeover")
    GENERATE_TITLES = {
        "preview": "全量生成 STRM（预览）",
        "apply": "全量生成 STRM",
        "takeover": "接管 STRM",
    }

    def enqueue_strm_generate(
        self,
        source: str = "manual",
        *,
        mode: str = "preview",
        subpath: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Rebuild — or first just describe — the local tree from the 115 folder.

        Unlike ``strm_rebuild``, which can only rewrite files that already
        exist, this walks the cloud and sees what the local tree is missing,
        what points somewhere stale, and what has nothing behind it any more.

        ``preview`` writes no media files.  ``apply`` repairs only what this
        service wrote or never wrote at all; ``takeover`` additionally claims
        files another tool wrote, which is a decision about who owns the
        library rather than a repair, so it takes its own mode.  ``subpath``
        limits the whole run to one folder under the cloud media directory —
        enough to try a takeover on a single show before committing to it.
        """
        if mode not in self.GENERATE_MODES:
            raise ValueError(f"unsupported generate mode: {mode}")
        scope = (subpath or "").strip().strip("/")
        return self._public(self.store.enqueue(
            module="system", kind="strm_generate",
            title=self.GENERATE_TITLES[mode],
            source=source, target_type="strm_library", target_id=scope or "all",
            mode=mode, priority=20,
            metadata={"subpath": scope} if scope else {},
            progress_total=1, progress_unit="目录",
        ))

    def enqueue_metadata_scrape(
        self,
        *,
        tmdb_id: Optional[int] = None,
        kind: Optional[str] = None,
        media_dir: Optional[str] = None,
        emby_item_id: Optional[str] = None,
        force: bool = False,
        source: str = "manual",
    ) -> Dict[str, Any]:
        """Queue a scrape for one folder, or for the whole media root.

        A series lands here once per episode.  Keying the dedupe on the TMDB id
        rather than the task means the thirty episodes of one season collapse
        into the single folder-level job they actually describe.
        """
        if tmdb_id is None:
            return self._public(self.store.enqueue(
                module="system", kind="metadata_scrape", title="重建媒体元数据",
                source=source, target_type="metadata_library", target_id="all",
                mode="force" if force else "sweep",
                priority=20, metadata={"force": bool(force)},
                progress_total=1, progress_unit="条目",
            ))
        media_kind = "movie" if kind == "movie" else "tv"
        return self._public(self.store.enqueue(
            module="system", kind="metadata_scrape", title="刮削媒体元数据",
            source=source, target_type="metadata_item",
            target_id=f"{media_kind}:{int(tmdb_id)}",
            mode="force" if force else "item",
            priority=30,
            metadata={
                "tmdbId": int(tmdb_id), "kind": media_kind,
                "dir": media_dir, "force": bool(force),
                "embyItemId": emby_item_id,
            },
            progress_total=1, progress_unit="条目",
        ))

    def enqueue_resource_check(
        self,
        resource_ids: Iterable[str],
        *,
        force: bool = False,
        source: str = "manual",
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in resource_ids if item))[:50]
        key = ",".join(sorted(unique))
        target = str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty"
        return self._public(self.store.enqueue(
            module="resources", kind="resource_link_check",
            title="资源链接检测", source=source,
            target_type="resource_batch", target_id=target,
            mode="force" if force else "cached", priority=20,
            metadata={"resourceIds": unique, "force": bool(force)},
            progress_total=len(unique), progress_unit="资源",
        ))

    def enqueue_share_scan(
        self, subscription_id: str, url: str, source: str = "manual",
    ) -> Dict[str, Any]:
        """Read a hand-pasted pack and work out which missing episode is which.

        The scan only reads.  Nothing is received, and no resource record is
        written -- the job exists to produce the table a person confirms, and
        its result lives in the job's own metadata until they do.
        """

        title = "手动补集扫描"
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if subscription:
            title = f"手动补集扫描 · {subscription['title']}"
        return self._public(self.store.enqueue(
            module="resources", kind="share_cherry_pick", title=title,
            source=source, target_type="subscription", target_id=subscription_id,
            # Pasting a second link while the first is still being read is a
            # new question, not a repeat of the old one.
            mode=str(uuid.uuid5(uuid.NAMESPACE_URL, url)),
            priority=10, metadata={"url": url, "subscriptionId": subscription_id},
            progress_total=None, progress_unit="目录", indeterminate=True,
        ))

    def enqueue_season_alias_probe(
        self,
        subscription_id: str,
        source: str = "auto",
        sibling_tmdb_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """去查一部剧的发布组季号该怎么翻译成 TMDB 的坐标。

        ``classify_for_subscription`` 里绝不能直接打 TMDB——它在分类循环里跑，
        一次要过几百条资源。缺映射时那边只记一个标记，由这个作业收尾。

        带 ``sibling_tmdb_id`` 是另一回事：人在弹窗里指着一个同族条目说「按它的
        编号来」。**换个 ``mode``**——去重键是 ``kind:target_type:target_id:mode``，
        不换的话它会和正在跑的「重新探测」互相顶掉，映射两个不同条目也会串成
        一个。

        人点的「重新探测」「换剧集组」（``source="manual"``）也换 ``mode``：分类
        循环排的自动探测可能正排着或正跑着，并进去就按自动模式跑——旧组写下的
        别名不撤、已定的季号不重判，人点了等于没点。键里再带上人选的剧集组：
        正在跑的那次可能已经读过旧选择，换了组就得另排一次；选择没变，连点几下
        还是同一个作业。lane 只有一个 worker，同一部剧的几次探测挨个跑。
        """

        title = "剧集映射探测"
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if subscription:
            title = f"剧集映射探测 · {subscription['title']}"
        metadata: Dict[str, Any] = {"subscriptionId": subscription_id}
        mode = "tmdb_group"
        if sibling_tmdb_id:
            metadata["siblingTmdbId"] = int(sibling_tmdb_id)
            mode = f"tmdb_sibling:{int(sibling_tmdb_id)}"
            title = f"剧集映射 · 按《{self._sibling_title(subscription, sibling_tmdb_id)}》的编号"
        elif source == "manual":
            rule = (
                AliasRuleStore(self.conn).get(int(subscription["tmdb_id"]))
                if subscription else None
            )
            choice = (
                (rule.get("group_id") or "none")
                if rule and rule.get("chosen_by") == "user" else "machine"
            )
            mode = f"tmdb_group:manual:{choice}"
        return self._public(self.store.enqueue(
            module="resources", kind="season_alias_probe", title=title,
            source=source, target_type="subscription", target_id=subscription_id,
            mode=mode, priority=30,
            metadata=metadata,
            progress_total=None, progress_unit="季", indeterminate=True,
        ))

    def _sibling_title(
        self, subscription: Optional[Dict[str, Any]], sibling_tmdb_id: int
    ) -> str:
        """作业标题里那个书名号。名单里查不到就退回 TMDB ID——标题是给人看的，
        为它多打一次 TMDB 不值当。"""

        if not subscription:
            return str(sibling_tmdb_id)
        rows = SiblingStore(self.conn).list_for(int(subscription["tmdb_id"]))
        for row in rows:
            if int(row["sibling_tmdb_id"]) == int(sibling_tmdb_id):
                return str(row["title"] or sibling_tmdb_id)
        return str(sibling_tmdb_id)

    def enqueue_permanent_recheck(
        self, resource_ids: Iterable[str], source: str = "manual"
    ) -> Dict[str, Any]:
        unique = list(dict.fromkeys(str(item) for item in resource_ids if item))[:20]
        key = ",".join(sorted(unique))
        target = str(uuid.uuid5(uuid.NAMESPACE_URL, key)) if key else "empty"
        return self._public(self.store.enqueue(
            module="resources", kind="resource_permanent_recheck",
            title="永久失效资源复核", source=source,
            target_type="resource_batch", target_id=target,
            mode="pansou_then_pan115", priority=20,
            metadata={"resourceIds": unique},
            progress_total=len(unique), progress_unit="资源",
        ))

    def enqueue_operation(self, operation_id: str, source: str) -> Dict[str, Any]:
        """把目录表里的一条排进队列。

        调度循环、页面上的「立即运行」、以及首页与配置中心保留的快捷入口，
        走的都是这一个方法——「同一个动作只有一条排队路径」就靠它成立。
        """
        operation = OPERATIONS_BY_ID.get(operation_id)
        if operation is None:
            raise KeyError(operation_id)
        return self._OPERATION_ENQUEUE[operation_id](self, source)

    # 目录表只说「它是什么」，这里说「怎么把它排进去」。分成两处是因为
    # 目录表要能被路由层和测试单独读，不该拖着整个 JobCenter 一起导入。
    _OPERATION_ENQUEUE: Dict[str, Any] = {
        "emby.sync":
            lambda self, source: self.enqueue_emby_sync(source, force=True),
        "subscription.reconcile":
            lambda self, source: self.enqueue_reconcile(None, source, sync_emby=True),
        "resource.refresh":
            lambda self, source: self.enqueue_resource_refresh(source),
        "temp.organize.preview":
            lambda self, source: self.enqueue_temp_organize(source, preview=True),
        "temp.organize":
            lambda self, source: self.enqueue_temp_organize(source),
        "strm.rebuild":
            lambda self, source: self.enqueue_strm_rebuild(source),
        "strm.generate.preview":
            lambda self, source: self.enqueue_strm_generate(source, mode="preview"),
        "strm.generate.apply":
            lambda self, source: self.enqueue_strm_generate(source, mode="apply"),
        "metadata.rebuild":
            lambda self, source: self.enqueue_metadata_scrape(force=False, source=source),
        "metadata.force":
            lambda self, source: self.enqueue_metadata_scrape(force=True, source=source),
        "telegram.index.recent":
            lambda self, source: self.enqueue_telegram_recent_index(source),
        "telegram.accesscode.backfill":
            lambda self, source: self.enqueue_telegram_access_code_backfill(source),
        "telegram.accesscode.reconcile":
            lambda self, source: self.enqueue_telegram_access_code_reconcile(source),
    }

    def enqueue_automation(self, automation_id: str, source: str) -> Dict[str, Any]:
        """调度循环的入口。它按 automation_schedule.id 调用，而那张表里
        只会有目录表中 ``schedulable`` 的那几条。"""
        return self.enqueue_operation(automation_id, source)

    PRUNE_INTERVAL_SECONDS = 300

    def _prune_if_due(self) -> None:
        """空闲时清一次过期作业记录，但不是每秒一次。

        这段挂在 worker 的空闲分支上，而三条 lane 同时空闲是常态——原来等于
        每秒开三个写事务去 DELETE 零行。保留期还能被调到 1 年，那条全表扫描
        只会更贵。三条 lane 共用同一个时间戳，所以五分钟里总共只跑一次。
        """
        now = time.monotonic()
        if now - self._pruned_at < self.PRUNE_INTERVAL_SECONDS:
            return
        self._pruned_at = now
        days = int(getattr(self.pipeline.config, "jobRetentionDays", 30))
        self.store.prune(days)

    async def _worker(self, lane: Optional[str] = None) -> None:
        while not self.closed:
            job = self.store.acquire_for_lane(lane)
            if not job:
                self._prune_if_due()
                await asyncio.sleep(1)
                continue
            try:
                await self._execute(job)
                current = self.store.get(job["id"])
                if current["state"] == "running":
                    self.store.finish(job["id"], "succeeded", "作业执行完成")
            except _CancelledAtCheckpoint:
                continue
            except _JobDeferred:
                continue
            except asyncio.CancelledError:
                current = self.store.get(job["id"])
                if current["state"] == "running":
                    self.store.finish(
                        job["id"], "waiting_retry", "服务正在停止，作业稍后继续",
                        next_run_at=iso(utcnow() + timedelta(seconds=5)),
                    )
                raise
            except Exception as exc:
                logger.exception("Unified job %s failed", job["id"])
                self.store.finish(
                    job["id"], "failed", "作业执行失败",
                    failure_code=failure_code_for(exc),
                    # 不是 ``str(exc)``：httpx 的异常文本带整条 URL，而这一行
                    # 会原样出现在作业中心的失败详情里。
                    failure_detail=safe_error_text(exc),
                )

    async def _execute(self, job: Dict[str, Any]) -> None:
        handlers = {
            "emby_sync": self._emby_sync,
            "subscription_reconcile": self._reconcile,
            "subscription_restart": self._restart_subscription,
            "resource_prewarm": self._prewarm,
            "subscription_resource_refresh": self._resource_refresh,
            "pansou_search": self._pansou_search,
            "telegram_sync": self._telegram_sync,
            "telegram_recent_index": self._telegram_recent_index,
            "telegram_access_code_backfill": self._telegram_access_code_backfill,
            "telegram_access_code_reconcile": self._telegram_access_code_reconcile,
            "telegram_index_clear": self._index_clear,
            "batch_retry": self._batch_retry,
            "strm_rebuild": self._strm_rebuild,
            "strm_generate": self._strm_generate,
            "metadata_scrape": self._metadata_scrape,
            "temp_organize": self._temp_organize,
            "series_status": self._series_status,
            "resource_link_check": self._resource_link_check,
            "resource_permanent_recheck": self._resource_permanent_recheck,
            "share_cherry_pick": self._share_cherry_pick,
            "season_alias_probe": self._season_alias_probe,
        }
        handler = handlers.get(job["kind"])
        if not handler:
            raise RuntimeError("不支持的作业类型")
        # Subscription restart also performs a PanSou refresh. Keep all
        # PanSou callers behind one process-level lock even though they live
        # in different logical queues.
        pansou_kinds = {
            "resource_prewarm", "subscription_resource_refresh", "pansou_search",
            "resource_link_check", "resource_permanent_recheck", "subscription_restart",
        }
        # 计时分两层：外层是这类作业端到端花了多久，内层单独把等进程级锁
        # 的时间摘出来。两者差得远就说明慢在跨 lane 抢锁，而不是作业本身。
        async with aspan(f"job.{job['kind']}"):
            if job["kind"] in pansou_kinds:
                async with aspan("lock.pansou"):
                    await self._pansou_lock.acquire()
                try:
                    await handler(job)
                finally:
                    self._pansou_lock.release()
            elif job["kind"] in {
                "telegram_sync", "telegram_recent_index", "telegram_access_code_backfill",
                "telegram_access_code_reconcile",
                "telegram_index_clear",
            }:
                async with aspan("lock.telegram"):
                    await self._telegram_lock.acquire()
                try:
                    await handler(job)
                finally:
                    self._telegram_lock.release()
            else:
                await handler(job)

    async def _telegram_recent_index(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        since_at = str(metadata.get("sinceAt") or iso(utcnow() - timedelta(days=30)))
        try:
            self.telegram.prepare_recent_index(job["id"], since_at, metadata.get("channelId"))
            self._checkpoint(job["id"])
            result = await self.telegram.process_recent_index_chunk(
                job["id"], cancel_check=lambda: self.store.cancelled(job["id"]),
            )
        except ValueError as exc:
            if str(exc) == "Telegram 用户账号未登录":
                self.store.finish(
                    job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后将继续",
                    failure_code="telegram_not_authorized", failure_detail=str(exc),
                )
                raise _JobDeferred() from None
            raise

        for channel in result.get("channels", []):
            self.store.relate(
                job["id"], "telegram_recent_index", str(channel["id"]), "blocking",
                str(channel.get("title") or "Telegram 频道"),
            )
        if self.store.cancelled(job["id"]):
            self.telegram.cancel_recent_index(job["id"])
            self.store.finish(job["id"], "cancelled", "Telegram 索引已在安全批次边界停止")
            raise _JobDeferred()
        classified = {"bindings": 0}
        if int(result.get("chunkResourceCount") or 0):
            # This is local classification only.  It refreshes waiting task
            # candidates but never issues PanSou, 115, or Emby requests.
            classified = self.pipeline.classify_collected_resources()
        processed = int(result.get("processedCount") or 0)
        resources = int(result.get("resourceCount") or 0)
        unique = int(result.get("uniqueResourceCount") or 0)
        if result.get("state") == "failed":
            raise RuntimeError("Telegram 近 30 天索引有频道连续失败")
        if result.get("state") == "cancelled":
            self.store.finish(job["id"], "cancelled", "Telegram 索引已取消")
            raise _JobDeferred()
        if result.get("state") == "waiting_retry":
            next_run_at = str(result.get("nextRunAt") or iso(
                utcnow() + timedelta(seconds=30)
            ))
            self.store.finish(
                job["id"], "waiting_retry", "Telegram 索引遇到临时错误，稍后重试",
                failure_code="telegram_temporary_error", next_run_at=next_run_at,
            )
            raise _JobDeferred()
        if result.get("state") == "completed":
            self.store.progress(
                job["id"], "classify",
                f"近 30 天索引完成：{processed} 条消息，{resources} 个链接，新增 {unique} 个资源"
                + (f"，已关联 {classified['bindings']} 个订阅资源" if classified.get("bindings") else ""),
                processed, processed, indeterminate=False,
            )
            return

        # A channel row nothing can claim keeps its stale next_run_at forever,
        # and handing that past timestamp to defer makes the job instantly
        # re-leasable: it spun roughly 370 times a second and starved the
        # pipeline worker.  The next batch never gets scheduled into the past.
        floor = utcnow() + timedelta(seconds=2)
        next_runs = [
            parsed
            for parsed in (
                _as_datetime(channel.get("nextRunAt"))
                for channel in result.get("channels", [])
            )
            if parsed is not None
        ]
        next_run_at = iso(max(min(next_runs), floor) if next_runs else floor)
        self.store.progress(
            job["id"], "index",
            f"已处理 {processed} 条消息，收集 {resources} 个 115 链接，新增 {unique} 个资源",
            processed, None, indeterminate=True,
        )
        self.store.defer(
            job["id"], "index", "已安全处理一批消息，排队继续读取",
            next_run_at,
        )
        raise _JobDeferred()

    async def _telegram_access_code_backfill(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        items = list(metadata.get("items") or [])
        cursor = max(0, min(int(metadata.get("cursor") or 0), len(items)))

        def checkpoint(next_cursor: int, stats: Dict[str, int]) -> None:
            metadata.update({"cursor": next_cursor, **stats})
            self.store.update_metadata(job["id"], metadata)
            self.store.progress(
                job["id"], "read", "正在回读 Telegram 原消息",
                next_cursor, len(items), indeterminate=False,
            )

        result = await self.telegram.process_access_code_backfill(
            items, cursor, checkpoint,
            cancel_check=lambda: self.store.cancelled(job["id"]),
        )
        metadata.update({
            "cursor": int(result.get("cursor") or cursor),
            "processed": int(result.get("processed") or metadata.get("processed") or 0),
            "recovered": int(result.get("recovered") or metadata.get("recovered") or 0),
            "noCode": int(result.get("noCode") or metadata.get("noCode") or 0),
            "unavailable": int(result.get("unavailable") or metadata.get("unavailable") or 0),
            "failed": int(result.get("failed") or metadata.get("failed") or 0),
        })
        self.store.update_metadata(job["id"], metadata)
        state = result.get("state")
        if state == "cancelled" or self.store.cancelled(job["id"]):
            self.store.finish(job["id"], "cancelled", "访问码回补已在安全批次边界停止")
            raise _JobDeferred()
        if state == "waiting_user":
            self.store.finish(
                job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后可继续",
                failure_code=str(result.get("errorCode") or "telegram_not_authorized"),
            )
            raise _JobDeferred()
        if state == "waiting_retry":
            next_run_at = str(result.get("nextRunAt") or iso(utcnow() + timedelta(minutes=5)))
            self.store.finish(
                job["id"], "waiting_retry", "Telegram 暂时不可用，稍后继续回补",
                failure_code=str(result.get("errorCode") or "telegram_temporary_error"),
                next_run_at=next_run_at,
            )
            raise _JobDeferred()
        self.store.progress(
            job["id"], "complete",
            f"访问码回补完成：恢复 {metadata['recovered']} 个，"
            f"原消息无访问码 {metadata['noCode']} 个，不可用 {metadata['unavailable']} 个",
            len(items), len(items), indeterminate=False,
        )

    async def _telegram_access_code_reconcile(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        items = list(metadata.get("items") or [])
        cursor = max(0, min(int(metadata.get("cursor") or 0), len(items)))

        def checkpoint(next_cursor: int, stats: Dict[str, int]) -> None:
            metadata.update({"cursor": next_cursor, **stats})
            self.store.update_metadata(job["id"], metadata)
            self.store.progress(
                job["id"], "read", "正在复核 Telegram 多网盘访问码",
                next_cursor, len(items), indeterminate=False,
            )

        result = await self.telegram.process_access_code_reconcile(
            items, cursor, checkpoint,
            cancel_check=lambda: self.store.cancelled(job["id"]),
        )
        for key in ("processed", "corrected", "cleared", "review", "unavailable", "failed"):
            metadata[key] = int(result.get(key) or metadata.get(key) or 0)
        metadata["cursor"] = int(result.get("cursor") or cursor)
        self.store.update_metadata(job["id"], metadata)
        state = result.get("state")
        if state == "cancelled" or self.store.cancelled(job["id"]):
            self.store.finish(job["id"], "cancelled", "访问码复核已在安全批次边界停止")
            raise _JobDeferred()
        if state == "waiting_user":
            self.store.finish(
                job["id"], "waiting_user", "Telegram 资源账号未登录，完成登录后可继续",
                failure_code=str(result.get("errorCode") or "telegram_not_authorized"),
            )
            raise _JobDeferred()
        if state == "waiting_retry":
            self.store.finish(
                job["id"], "waiting_retry", "Telegram 暂时不可用，稍后继续复核",
                failure_code=str(result.get("errorCode") or "telegram_temporary_error"),
                next_run_at=str(result.get("nextRunAt") or iso(utcnow() + timedelta(minutes=5))),
            )
            raise _JobDeferred()
        self.store.progress(
            job["id"], "complete",
            f"访问码复核完成：修正 {metadata['corrected']} 个，"
            f"清除串码 {metadata['cleared']} 个，待确认 {metadata['review']} 个，"
            f"原消息不可用 {metadata['unavailable']} 个",
            len(items), len(items), indeterminate=False,
        )

    async def _pansou_search(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        result = self.pipeline.resources.schedule_fetch(
            "pansou",
            str(metadata.get("query") or ""),
            str(metadata.get("mediaKind") or "tv"),
            int(metadata.get("season") or 0),
            priority=int(job.get("priority") or 50),
            reason="task_missing",
            task_id=metadata.get("taskId"),
        )
        child = result.get("jobId")
        if not child:
            self.store.progress(
                job["id"], "cache", "资源查询已命中缓存", 1, 1
            )
            return
        self.store.relate(
            job["id"], "resource_fetch", child, "blocking", job["title"]
        )
        while True:
            self._checkpoint(job["id"])
            row = self.conn.execute(
                "SELECT state, error_code FROM resource_fetch_job WHERE id = ?",
                (child,),
            ).fetchone()
            if not row:
                raise RuntimeError("资源查询子记录不存在")
            if row["state"] == "completed":
                if row["error_code"]:
                    raise RuntimeError("PanSou 查询失败或受到限流")
                self.store.progress(
                    job["id"], "fetch", "PanSou 查询完成", 1, 1
                )
                return
            await self.pipeline._process_resource_fetch()
            await asyncio.sleep(0.2)

    async def _emby_sync(self, job: Dict[str, Any]) -> None:
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "connect", "连接媒体服务器", 1, 4)
        self.store.progress(job["id"], "fetch", "拉取 Emby 媒体数据", 2, 4)
        result = await self.pipeline.sync_library_and_prewarm(
            force=bool(_json(job["metadata_json"]).get("force"))
        )
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "snapshot", "写入本地媒体快照", 3, 4)
        self.store.progress(
            job["id"], "missing", "完成缺集计算并调度预热", 4, 4
        )
        if isinstance(result, dict):
            for fetch_id in self._recent_resource_jobs(job["started_at"]):
                self.store.relate(
                    job["id"], "resource_fetch", fetch_id, "related",
                    "新缺集资源预热",
                )
        # 播出状态跟着「库里有什么」走，所以由这次同步触发，而不是自己排一条定时。
        # 派成独立作业而不是在这里现读：TMDB 不通时该失败的是它，不是 Emby 同步。
        status = self.enqueue_series_status(source="emby_sync")
        self.store.relate(
            job["id"], "job_run", status["jobId"], "related", "更新剧集播出状态",
        )

    async def _reconcile(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        if metadata.get("syncEmby"):
            self.store.progress(
                job["id"], "sync_emby", "先更新 Emby 快照", 0, None,
                indeterminate=True,
            )
            await self.pipeline.sync_library_and_prewarm(force=True)
            self._checkpoint(job["id"])
        subscriptions = [
            item for item in self.pipeline.subscription_repo.fetch_all()
            if item.get("enabled")
            and (job["target_id"] == "all" or item["id"] == job["target_id"])
        ]
        total = len(subscriptions)
        self.store.progress(
            job["id"], "reconcile", "开始计算缺失内容", 0, total,
            indeterminate=False,
        )
        for index, subscription in enumerate(subscriptions, 1):
            self._checkpoint(job["id"])
            note = await self._reconcile_subscription(job, subscription)
            # Gated here rather than inside the handler so a disabled scope
            # leaves no job rows behind that exist only to do nothing.
            if metadata.get("prewarmAfterReconcile") and self.pipeline.prewarm_allowed(
                "subscription_initial"
            ):
                prewarm = self.enqueue_prewarm(
                    subscription["id"], "subscription", "subscription_initial",
                    force=False,
                )
                self.store.relate(
                    job["id"], "job_run", prewarm["jobId"], "related",
                    "订阅创建后的条件资源预热",
                )
            self.store.progress(
                job["id"], "reconcile",
                f"{subscription['title']} {note}", index, total,
            )

    async def _restart_subscription(self, job: Dict[str, Any]) -> None:
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all()
                if item["id"] == job["target_id"] and item.get("enabled")
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在或已暂停")
        # A pipeline task may be in the middle of a 115/STRM safe section.
        # Do not clear rows beneath it; the restart will resume shortly after
        # the worker releases its lease.
        if self.pipeline.store.has_unsafe_activity(subscription["id"]):
            self.store.finish(
                job["id"], "waiting_retry", "等待当前媒体任务到达安全边界",
                failure_code="subscription_reset_busy",
                next_run_at=iso(utcnow() + timedelta(seconds=10)),
            )
            raise _JobDeferred()

        self.store.progress(job["id"], "reset", "清除当前订阅的历史记录", 1, 4)
        pipeline_history = self.pipeline.store.clear_subscription_history(subscription["id"])
        job_history = self.store.clear_subscription_history(
            subscription["id"], keep_job_id=job["id"],
            pipeline_task_ids=pipeline_history["taskIds"],
        )
        self.store.progress(
            job["id"], "reset",
            f"已清除 {pipeline_history['tasks']} 个任务、{pipeline_history['candidates']} 个候选和 {job_history['jobs']} 条作业记录",
            1, 4,
        )
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "sync_emby", "同步 Emby 媒体库", 2, 4)
        # This intentionally avoids sync_library_and_prewarm(), which may
        # enqueue resource work for unrelated subscriptions.
        await self.pipeline.library_sync.sync_all(force=True)
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "reconcile", "核对订阅缺失内容", 3, 4)
        # 重新开始是用户亲手按的：哪怕这部剧已经完结收齐，也要整套重来一遍。
        await self._reconcile_subscription(job, subscription, force=True)
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "prewarm", "强制刷新 PanSou 资源", 4, 4)
        await self._run_prewarm(
            job, subscription, force=True, reason="manual_restart",
        )

    async def _reconcile_subscription(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        force: bool = False,
    ) -> str:
        before = {
            row["id"] for row in self.pipeline.store.list_tasks(
                subscription_id=subscription["id"], limit=500
            )
        }
        result = await self.pipeline.reconcile_subscription(subscription, force=force)
        after = self.pipeline.store.list_tasks(
            subscription_id=subscription["id"], limit=500
        )
        for task in after:
            if task["id"] not in before:
                self.store.relate(
                    job["id"], "pipeline_task", task["id"], "related",
                    self._pipeline_title(task),
                )
        return "已完结收齐，跳过" if result.get("settled") else "已核对"

    async def _prewarm(self, job: Dict[str, Any]) -> None:
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all()
                if item["id"] == job["target_id"]
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在")
        metadata = _json(job["metadata_json"])
        await self._run_prewarm(
            job, subscription, force=bool(metadata.get("force", True)),
            reason=str(metadata.get("reason") or "manual"),
        )

    async def _run_prewarm(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        *,
        force: bool,
        reason: str,
    ) -> None:
        before = set(self._recent_resource_jobs(None))
        self.store.progress(
            job["id"], "schedule", "生成标题和季度查询", 0, None,
            indeterminate=True,
        )
        self.pipeline.prewarm_subscription(
            subscription, priority=20,
            reason=reason, force=force,
        )
        children = [
            item for item in self._recent_resource_jobs(job["started_at"])
            if item not in before
        ]
        for child in children:
            self.store.relate(
                job["id"], "resource_fetch", child, "blocking", "PanSou 查询"
            )
        total = len(children)
        if not total:
            self._record_resource_refresh(
                subscription["id"], result="cached" if not force else "manual_cached",
                skip_reason=None, job_id=job["id"], evaluated=True, started=True,
                completed=True, clear_error=True,
                next_eligible_at=utcnow() + timedelta(hours=12),
            )
            self.store.progress(
                job["id"], "cache",
                "资源库已有可用资源或查询已命中本地缓存" if not force else "资源查询已命中本地缓存",
                1, 1,
                indeterminate=False,
            )
            return
        self._record_resource_refresh(
            subscription["id"], result="running", job_id=job["id"],
            evaluated=True, started=True,
        )
        while True:
            self._checkpoint(job["id"])
            rows = self.conn.execute(
                f"""SELECT id, state, error_code FROM resource_fetch_job
                    WHERE id IN ({','.join('?' for _ in children)})""",
                children,
            ).fetchall()
            completed = sum(row["state"] == "completed" for row in rows)
            self.store.progress(
                job["id"], "fetch", f"已完成 {completed}/{total} 个资源查询",
                completed, total, indeterminate=False,
            )
            if completed >= total:
                failures = [row for row in rows if row["error_code"]]
                if failures:
                    self._record_resource_refresh(
                        subscription["id"], result="failed", job_id=job["id"],
                        error_code="pansou_unavailable", completed=True,
                    )
                    raise RuntimeError(
                        f"{len(failures)} 个资源查询失败或受到限流"
                    )
                self._record_resource_refresh(
                    subscription["id"], result="queried", job_id=job["id"],
                    completed=True, clear_error=True,
                    next_eligible_at=utcnow() + timedelta(hours=12),
                )
                return
            await self.pipeline._process_resource_fetch()
            await asyncio.sleep(0.2)

    async def _resource_refresh(self, job: Dict[str, Any]) -> None:
        """Run one conservative, serial PanSou refresh sweep.

        Selection and matching remain local.  A query is created immediately
        before it is processed so a 429 or outage can stop the sweep without
        leaving a large pending provider queue behind.
        """

        if not self.pipeline.config.pansouAPIAddress:
            raise RuntimeError("PanSou 未配置，无法执行资源刷新")
        metadata = _json(job["metadata_json"])
        limit = min(20, max(1, int(metadata.get("queryLimit") or 20)))
        candidates = self.pipeline.resource_refresh_candidates(
            ignore_timing=bool(metadata.get("ignoreTiming")),
        )
        self.store.progress(
            job["id"], "select", f"已评估 {len(candidates)} 个可刷新订阅",
            0, None, indeterminate=True,
        )
        external = cache_hits = handled = 0
        exhausted = False
        for subscription in candidates:
            self._checkpoint(job["id"])
            if exhausted:
                self._record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="capacity",
                    evaluated=True,
                )
                continue
            self._record_resource_refresh(
                subscription["id"], result="running", job_id=job["id"],
                evaluated=True, started=True,
            )
            query_count = 0
            for query in self.pipeline.resource_prewarm_queries(subscription):
                self._checkpoint(job["id"])
                cached = self.pipeline.resources.query(
                    "pansou", query["title"], subscription.get("kind") or "tv",
                    int(query["season"]),
                )
                if cached and cached.get("expires_at") and cached["expires_at"] > iso():
                    cache_hits += 1
                    handled += 1
                    if cached.get("error_code"):
                        self._record_resource_refresh(
                            subscription["id"], result="deferred", job_id=job["id"],
                            error_code=cached["error_code"], evaluated=True,
                            next_eligible_at=utcnow() + timedelta(seconds=(
                                self._query_retry_after(cached.get("expires_at")) or 300
                            )),
                        )
                        self._defer_pansou(
                            job,
                            PansouSearchError(
                                "PanSou 查询仍处于退避期",
                                429 if cached["error_code"] == "rate_limited" else None,
                                self._query_retry_after(cached.get("expires_at")),
                            ),
                        )
                    continue
                if external >= limit:
                    exhausted = True
                    break
                result = self.pipeline.resources.schedule_fetch(
                    "pansou", query["title"], subscription.get("kind") or "tv",
                    int(query["season"]), priority=80,
                    reason="subscription_refresh", force=False,
                )
                child = result.get("jobId")
                if not child:
                    continue
                self.store.relate(
                    job["id"], "resource_fetch", child, "blocking",
                    f"PanSou · {query['title']}",
                )
                if result.get("externalQuery"):
                    external += 1
                while True:
                    self._checkpoint(job["id"])
                    row = self.conn.execute(
                        "SELECT state, error_code FROM resource_fetch_job WHERE id = ?",
                        (child,),
                    ).fetchone()
                    if not row:
                        raise RuntimeError("资源查询子记录不存在")
                    if row["state"] == "completed":
                        handled += 1
                        if row["error_code"]:
                            cached_error = self.pipeline.resources.query(
                                "pansou", query["title"], subscription.get("kind") or "tv",
                                int(query["season"]),
                            )
                            self._record_resource_refresh(
                                subscription["id"], result="deferred", job_id=job["id"],
                                error_code=row["error_code"], evaluated=True,
                                next_eligible_at=utcnow() + timedelta(seconds=(
                                    self._query_retry_after(
                                        cached_error.get("expires_at") if cached_error else None
                                    ) or 300
                                )),
                            )
                            self._defer_pansou(
                                job,
                                PansouSearchError(
                                    "PanSou 查询失败或受到限流",
                                    429 if row["error_code"] == "rate_limited" else None,
                                    self._query_retry_after(
                                        cached_error.get("expires_at") if cached_error else None
                                    ),
                                ),
                            )
                        break
                    await self.pipeline._process_resource_fetch()
                    await asyncio.sleep(0.2)
                query_count += 1
                self.store.progress(
                    job["id"], "fetch",
                    f"已处理 {external} 次 PanSou 查询，缓存命中 {cache_hits} 次",
                    external, limit, indeterminate=False,
                )
            if exhausted:
                self._record_resource_refresh(
                    subscription["id"], result="skipped", skip_reason="capacity",
                    evaluated=True,
                )
                continue
            self._record_resource_refresh(
                subscription["id"],
                result="queried" if query_count else "cached",
                skip_reason=None, job_id=job["id"], completed=True, clear_error=True,
                next_eligible_at=utcnow() + timedelta(hours=12),
            )
        total = max(1, handled)
        self.store.progress(
            job["id"], "complete",
            f"刷新完成：{external} 次 PanSou 查询，{cache_hits} 次缓存命中",
            handled, total, indeterminate=False,
        )

    @staticmethod
    def _query_retry_after(expires_at: Optional[str]) -> Optional[int]:
        if not expires_at:
            return None
        try:
            expires = datetime.fromisoformat(expires_at)
            now = utcnow()
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=now.tzinfo)
            return max(60, int((expires - now).total_seconds()))
        except ValueError:
            return None

    async def _telegram_sync(self, job: Dict[str, Any]) -> None:
        result = self.telegram.enqueue_sync(job["target_id"], job["mode"])
        child = result["id"]
        self.store.relate(
            job["id"], "telegram_sync", child, "blocking", job["title"]
        )
        while True:
            self._checkpoint(job["id"])
            row = self.conn.execute(
                "SELECT * FROM telegram_sync_job WHERE id = ?", (child,)
            ).fetchone()
            if not row:
                raise RuntimeError("Telegram 同步记录不存在")
            if row["state"] == "completed":
                event = self.conn.execute(
                    """SELECT message_count, resource_count FROM telegram_sync_event
                       WHERE channel_id = ? AND kind = ?
                       ORDER BY created_at DESC LIMIT 1""",
                    (row["channel_id"], row["mode"]),
                ).fetchone()
                processed = int(event["message_count"]) if event else 0
                collected = int(event["resource_count"] or 0) if event else 0
                classified = {"bindings": 0}
                # 一条新分享都没收到就没有东西可分类。分类是一整段同步代码
                # （``def`` 不是 ``async def``），一次约 0.5 秒全程按住事件
                # 循环——生产上近 7 天 2629 次增量同步里只有 100 次真收到了
                # 新资源，剩下 97% 是拿半秒的停顿换一个零。上面
                # ``_telegram_recent_index`` 一直是这么守的，这里补齐。
                if collected:
                    classifier = getattr(
                        self.pipeline, "classify_collected_resources", None
                    )
                    if callable(classifier):
                        classified = classifier()
                self.store.progress(
                    job["id"], "index",
                    "频道消息索引完成" + (
                        f"，已关联 {classified['bindings']} 个资源"
                        if classified["bindings"] else ""
                    ),
                    processed, processed,
                    indeterminate=False,
                )
                return
            if row["state"] == "pending" and row["next_run_at"]:
                try:
                    next_run = datetime.fromisoformat(row["next_run_at"])
                    if next_run.tzinfo is None:
                        next_run = next_run.replace(tzinfo=timezone.utc)
                    if next_run > utcnow():
                        self._guard_telegram_attempts(child, dict(row))
                        self.store.defer(
                            job["id"], "sync",
                            "Telegram 连接暂时失败，稍后自动重试",
                            row["next_run_at"],
                        )
                        raise _JobDeferred()
                except ValueError:
                    pass
            if row["state"] == "failed":
                code = str(row["failure_code"] or "telegram_sync_failed")
                message = {
                    "session_invalid": "Telegram 登录已失效，请重新登录",
                    "channel_inaccessible": "Telegram 频道不可访问，请检查频道权限",
                }.get(code, "Telegram 频道同步失败，已记录具体错误状态")
                raise _JobExecutionError(code, message)
            self.store.progress(
                job["id"], "sync", "正在串行处理频道消息",
                0, None, indeterminate=True,
            )
            try:
                await asyncio.wait_for(
                    self.telegram.process_one_sync(
                        progress=lambda count: self.store.progress(
                            job["id"], "sync",
                            f"已处理 {count} 条频道消息",
                            count, None, indeterminate=True,
                        ),
                        cancel_check=lambda: self.store.cancelled(job["id"]),
                        job_id=child,
                    ),
                    timeout=TELEGRAM_SYNC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                requeue = getattr(self.telegram, "requeue_sync_job", None)
                if callable(requeue):
                    requeue(
                        child,
                        iso(utcnow() + timedelta(seconds=30)),
                        "telegram_sync_timeout",
                    )
                current = self.conn.execute(
                    "SELECT * FROM telegram_sync_job WHERE id = ?", (child,)
                ).fetchone()
                if current:
                    self._guard_telegram_attempts(child, dict(current))
                self.store.defer(
                    job["id"], "sync",
                    "Telegram 同步暂时无响应，已释放队列，稍后继续",
                    iso(utcnow() + timedelta(seconds=30)),
                )
                raise _JobDeferred() from exc
            await asyncio.sleep(0.2)

    def _guard_telegram_attempts(self, child: str, row: Dict[str, Any]) -> None:
        """Fail a channel whose sync has been failing for a whole backoff cycle.

        Retrying forever is the wrong answer to a broken egress: the job stays
        in the queue looking like it is merely waiting its turn, and nothing
        ever tells anyone the resource index stopped moving hours ago.

        Both the count and the clock have to agree.  A timing-out sync is
        requeued thirty seconds later, so counting alone would spend the whole
        budget inside a quarter hour and turn a proxy restart into manual work.
        """
        attempts = int(row.get("attempt_count") or 0)
        if attempts < TELEGRAM_SYNC_MAX_ATTEMPTS:
            return
        if self._stalled_seconds(row) < TELEGRAM_SYNC_MIN_STALL_SECONDS:
            return
        code = str(row.get("failure_code") or "") or "telegram_unreachable"
        abandon = getattr(self.telegram, "abandon_sync_job", None)
        if callable(abandon):
            abandon(child, code)
        if code in TELEGRAM_EGRESS_FAILURE_CODES:
            raise _JobExecutionError(
                "telegram_unreachable",
                f"连续 {attempts} 次未能连上 Telegram（{code}），已停止重试。"
                "请检查代理到 Telegram 的出口是否可用；出口恢复后会自动重新排期。",
            )
        raise _JobExecutionError(
            "telegram_sync_failed",
            f"连续 {attempts} 次同步都出错（{code}），已停止重试。"
            "连得上 Telegram，是同步过程本身失败了——错误码里的类型名就是抛出的"
            "异常，去运行日志里查它；修好之后会自动重新排期。",
        )

    @staticmethod
    def _stalled_seconds(row: Dict[str, Any]) -> float:
        """How long this sync has been failing, measured from when it started."""
        started = str(row.get("created_at") or "")
        if not started:
            return 0.0
        try:
            since = datetime.fromisoformat(started)
        except ValueError:
            return 0.0
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        return (utcnow() - since).total_seconds()

    async def _index_clear(self, job: Dict[str, Any]) -> None:
        self._checkpoint(job["id"])
        self.store.progress(job["id"], "clear", "清理本地频道索引", 0, 1)
        self.telegram.clear_index(
            None if job["target_id"] == "all" else job["target_id"]
        )
        self.store.progress(job["id"], "clear", "频道索引清理完成", 1, 1)

    async def _batch_retry(self, job: Dict[str, Any]) -> None:
        task_ids = list(_json(job["metadata_json"]).get("taskIds") or [])
        total = len(task_ids)
        errors = 0
        for index, task_id in enumerate(task_ids, 1):
            self._checkpoint(job["id"])
            try:
                task = self.pipeline.store.retry(task_id)
                self.store.relate(
                    job["id"], "pipeline_task", task_id, "related",
                    self._pipeline_title(task),
                )
            except (KeyError, ValueError):
                errors += 1
            self.store.progress(
                job["id"], "retry", f"已处理 {index}/{total} 个媒体任务",
                index, total,
            )
        if errors:
            raise RuntimeError(f"{errors} 个媒体任务无法重试")

    async def _strm_rebuild(self, job: Dict[str, Any]) -> None:
        """Re-point every .strm this service wrote at the current address.

        Changing the redirect address does not touch files already on disk, and
        the signature added to the URL means older files stop resolving until
        they are rewritten.  Both are fixed by the same sweep.
        """
        config = self.pipeline.config
        base_url = str(getattr(config, "redirectBaseURL", "") or "").strip()
        if not base_url:
            raise RuntimeError("请先在配置中心填写公开重定向地址")
        if is_loopback_base_url(base_url):
            raise RuntimeError("公开重定向地址是本机回环地址，播放器无法访问")
        root = Path(str(getattr(config, "localMediaRoot", "") or "").strip())
        if not root.is_dir():
            raise RuntimeError("媒体库本地根目录不存在")

        files = sorted(root.rglob("*.strm"))
        total = len(files)
        self.store.progress(
            job["id"], "strm", f"共发现 {total} 个 STRM 文件", 0, total,
        )
        rewritten = skipped = foreign = errors = 0
        for index, path in enumerate(files, 1):
            self._checkpoint(job["id"])
            try:
                current = path.read_text(encoding="utf-8")
                params = parse_redirect_url(current)
                if params is None:
                    # Other tools write .strm files into the same media tree;
                    # a URL shape we do not recognise is not ours to rewrite.
                    foreign += 1
                else:
                    content = build_strm_url(base_url, *params)
                    if content == current.strip():
                        skipped += 1
                    else:
                        atomic_write_text(path, content)
                        rewritten += 1
            except (OSError, UnicodeDecodeError, ValueError):
                logger.exception("Rebuilding STRM %s failed", path)
                errors += 1
            if index % 50 == 0 or index == total:
                self.store.progress(
                    job["id"], "strm", f"已处理 {index}/{total} 个文件",
                    index, total,
                )
                # One sweep can cover thousands of files; hand the loop back so
                # the other lanes are not starved by a long stretch of file I/O.
                await asyncio.sleep(0)
        self.store.progress(
            job["id"], "strm",
            f"重写 {rewritten} 个，跳过 {skipped} 个，非本服务 {foreign} 个",
            total, total,
        )
        if errors:
            raise RuntimeError(f"{errors} 个 STRM 文件重建失败")

    async def _strm_generate(self, job: Dict[str, Any]) -> None:
        """Diff the whole local STRM tree against the 115 media folder.

        `strm_rebuild` can only ever fix files that already exist: it reads
        each one, re-signs what it finds and writes it back.  Anything the
        local tree never had, or has under a stale path, is invisible to it.
        The cloud folder knows all of that, and carries the pickcodes a STRM
        URL is built from, so it — not the database, not the disk — is the
        source a full rebuild has to start from.

        In ``preview`` this writes nothing to the media tree and records what it
        found, so the numbers can be looked at before anything acts on them.
        The write modes act on that same plan, rebuilt from a fresh walk — a
        stored plan says what was true when it ran, not what is true now.
        """
        config = self.pipeline.config
        base_url = str(getattr(config, "redirectBaseURL", "") or "").strip()
        if not base_url:
            raise RuntimeError("请先在配置中心填写公开重定向地址")
        if is_loopback_base_url(base_url):
            raise RuntimeError("公开重定向地址是本机回环地址，播放器无法访问")
        root = Path(str(getattr(config, "localMediaRoot", "") or "").strip())
        if not root.is_dir():
            raise RuntimeError("媒体库本地根目录不存在")
        target_dir = str(getattr(config, "targetDir", "") or "").strip()
        if not target_dir:
            raise RuntimeError("请先在配置中心填写云端媒体目录")

        mode = str(job.get("mode") or "preview")
        scope = str(_json(job["metadata_json"]).get("subpath") or "").strip("/")
        drive, client = self.pipeline._default_drive()
        target_root = "/" + target_dir.strip("/")
        walk_root = f"{target_root}/{scope}" if scope else target_root
        self.store.progress(job["id"], "strm", f"正在遍历 {walk_root}", 0, 1)

        async def on_directory(visited: int, path: str) -> None:
            self._checkpoint(job["id"])
            if visited % 5 == 0:
                self.store.progress(
                    job["id"], "strm", f"已遍历 {visited} 个云端目录", visited, visited + 1,
                )
            await asyncio.sleep(0)

        cloud_files = await walk_cloud(client, walk_root, on_directory=on_directory)
        if not cloud_files:
            # An empty answer here would mark the whole local tree as orphaned
            # and, in a write mode, hand every file to the takeover pile.  A
            # media folder is never legitimately empty, so stop instead.
            raise RuntimeError(f"{walk_root} 下没有找到任何视频文件，已中止")

        plan = build_plan(
            cloud_files, target_root=target_root, local_root=root,
            base_url=base_url, drive_id=drive["id"],
            orphan_root=(root / scope) if scope else None,
        )
        if not scope:
            # A scoped run saw one folder; letting it replace the snapshot would
            # drop every orphan outside that folder from the cleanup list.
            StrmOrphanRepo(self.conn).replace_all(job["id"], plan.orphans)

        counts = plan.counts()
        summary = (
            f"云端 {len(cloud_files)} 个视频："
            f"一致 {counts['identical']} 个，"
            f"需更新 {counts['rewrite']} 个，"
            f"待接管 {counts['takeover']} 个，"
            f"缺失 {counts['create']} 个；"
            f"本地孤儿 {counts['orphan']} 个"
        )
        if counts["conflict"]:
            summary += f"，同名冲突 {counts['conflict']} 个"
        if plan.skipped_no_pickcode:
            summary += f"，无 pickcode 跳过 {plan.skipped_no_pickcode} 个"
        if scope:
            summary = f"{walk_root}：{summary}"
        total = len(plan.entries)
        if mode == "preview":
            self.store.progress(job["id"], "strm", summary, total, total)
            return

        allowed = APPLY_TAKEOVER if mode == "takeover" else APPLY_SAFE
        todo = [entry for entry in plan.entries if entry.action in allowed]
        written = failed = 0
        self.store.progress(
            job["id"], "strm", f"{summary}；开始写入 {len(todo)} 个", 0, len(todo),
        )
        for index, entry in enumerate(todo, 1):
            self._checkpoint(job["id"])
            try:
                entry.local_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(entry.local_path, entry.content)
                written += 1
            except OSError:
                logger.exception("Writing STRM %s failed", entry.local_path)
                failed += 1
            if index % 50 == 0 or index == len(todo):
                self.store.progress(
                    job["id"], "strm", f"已写入 {index}/{len(todo)} 个",
                    index, len(todo),
                )
                await asyncio.sleep(0)
        summary += f"；本次写入 {written} 个"
        if failed:
            summary += f"，失败 {failed} 个"
        self.store.progress(job["id"], "strm", summary, len(todo), len(todo))
        if failed:
            raise RuntimeError(f"{failed} 个 STRM 文件写入失败")

    def _scrape_targets(self, root: Path) -> List[Dict[str, Any]]:
        """Every folder under the media root that names a TMDB id.

        AutoOrganizer writes ``<root>/<category>/<title> (year) {tmdb-id}``, so
        the ids are already on disk and the sweep needs neither the Emby
        snapshot nor our own task table — it repairs folders this service never
        created just as well as the ones it did.
        """
        targets: Dict[str, Dict[str, Any]] = {}
        candidates: List[Path] = []
        for first in sorted(root.iterdir()):
            if not first.is_dir():
                continue
            candidates.append(first)
            candidates.extend(sorted(item for item in first.iterdir() if item.is_dir()))
        for path in candidates:
            tmdb_id = tmdb_id_from_folder(path.name)
            if tmdb_id is None:
                continue
            has_season = any(
                child.is_dir() and child.name.lower().startswith("season")
                for child in path.iterdir()
            )
            targets[str(path)] = {
                "tmdbId": tmdb_id,
                "kind": "tv" if has_season else "movie",
                "dir": str(path),
            }
        return [targets[key] for key in sorted(targets)]

    # A temp root deep or wide beyond this is not the directory this sweep was
    # written for; stopping is safer than deleting on a half-read picture.
    TEMP_CLEANUP_MAX_DIRECTORIES = 200
    TEMP_CLEANUP_MAX_DEPTH = 6

    # 整理只搬视频，字幕从来是留在原地的；删掉就再也配不回去，所以杂项清理绕
    # 开这几个后缀，改成留下并写进报告。
    TEMP_SIDECAR_EXTENSIONS = frozenset(
        {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt"}
    )
    # 115 的写请求最少隔 3 秒，200 次就是十分钟。到顶就收工并说清楚没走完，下一
    # 轮接着来——把整个临时目录一次做完，不值得占住 system lane 半小时。
    TEMP_ORGANIZE_MAX_WRITES = 200
    # 报告里逐个列出的文件数上限：看得见几个例子就够判断该怎么处置，全列出来
    # 只会把摘要淹掉。
    TEMP_ORGANIZE_REPORT_LIMIT = 20
    _SEASON_DIR_RE = re.compile(r"^season\s*0*(\d{1,3})$", re.I)

    def _temp_reserved(self) -> Tuple[List[str], Set[str]]:
        """临时目录里还有人要的东西：正在收的目录，和还没落地的任务的文件。

        这两条是整个作业唯一的「别碰」名单。一次转存还没完成时，它收进来的文件
        随时可能被 ``_snapshot_temp`` 认领；一个还没走完的任务指着的文件就是它
        下一步要整理的那个。两者都还有主，不该被当成遗留物。
        """

        directories = [
            str(row["target_dir"]).rstrip("/")
            for row in self.conn.execute(
                """SELECT DISTINCT target_dir FROM transfer_job
                   WHERE state NOT IN ('completed', 'failed', 'cancelled')"""
            ).fetchall()
            if str(row["target_dir"] or "").strip()
        ]
        file_ids = {
            str(row["cloud_file_id"])
            for row in self.conn.execute(
                f"""SELECT DISTINCT cloud_file_id FROM pipeline_task
                    WHERE cloud_file_id IS NOT NULL
                      AND state NOT IN {SETTLED_STATE_SQL}"""
            ).fetchall()
            if row["cloud_file_id"]
        }
        return directories, file_ids

    def _temp_claim(
        self, name: str, subscriptions: Sequence[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """这个文件自己的名字说它属于哪个订阅——说不清就回 None。

        所在目录故意不算数。线上「遮天 (2023) {tmdb-224839}」这个我们自己按订阅
        命名的接收目录里，就躺着一集《一念永恆》：按目录认领会把它整理成遮天的
        同集，然后把真正的那一集当成画质较差的一份删掉。文件不肯说自己是谁，就
        让它留在原地并写进报告，代价只是人工看一眼。

        名字里写着 ``{tmdb-ID}`` 时以 ID 为准：它比标题更明确，也是我们自己整理
        过的文件唯一还带着的身份。
        """

        declared = tmdb_id_from_folder(name)
        claimed: Dict[int, Dict[str, Any]] = {}
        for subscription in subscriptions:
            raw = subscription.get("tmdb_id")
            if raw is None:
                continue
            tmdb_id = int(raw)
            if declared is not None:
                if tmdb_id != declared:
                    continue
            elif not CandidateMatcher.title_matched(
                name, self.pipeline._titles(subscription)
            ):
                continue
            claimed.setdefault(tmdb_id, subscription)
        # 两部剧都认，等于谁都没认出来。
        return next(iter(claimed.values())) if len(claimed) == 1 else None

    def _temp_repoint_tasks(
        self,
        tmdb_id: int,
        removed: Sequence[str],
        winner_path: str,
        winner_file_id: Optional[str],
        winner_pickcode: Optional[str],
        detail: str,
        *,
        dry_run: bool = False,
    ) -> int:
        """把指着已删文件的任务改指到留下来的那一份。

        去重删掉的是媒体库里的文件，而某个已完成的任务正指着它——不改的话，任务
        卡片上的路径、STRM 和 Emby 三者立刻对不上，而且没有任何地方会再纠正。

        终态任务本来就不该再流转，所以这里走同态转换：``transition`` 的守卫只拦
        「换一个状态」，同一个状态原地改字段是合法的，还能顺带留下一条事件说明
        文件为什么换了。
        """

        gone = {str(path) for path in removed}
        if not gone:
            return 0
        config = self.pipeline.config
        target_root = "/" + str(config.targetDir or "").strip("/")
        fields: Dict[str, Any] = {"cloud_path": winner_path}
        if winner_file_id:
            fields["cloud_file_id"] = winner_file_id
        if winner_pickcode:
            fields["pickcode"] = winner_pickcode
        if winner_path.startswith(target_root + "/"):
            relative = winner_path[len(target_root):].lstrip("/")
            fields["local_strm_path"] = str(
                (Path(str(config.localMediaRoot)) / relative).with_suffix(".strm")
            )
        repointed = 0
        for task in self.pipeline.store.tasks_for_media(tmdb_id):
            if str(task.get("cloud_path") or "") not in gone:
                continue
            if not dry_run:
                self.pipeline.store.transition(
                    task["id"], TaskState(task["state"]), "organize", detail, dict(fields),
                )
            repointed += 1
        return repointed

    async def _temp_organize(self, job: Dict[str, Any]) -> None:
        """把 115 临时目录里剩下的东西整理掉，最后再删空文件夹。

        整包分享是这里所有遗留物的来源：一个包收进来三十个文件，只有被任务挑中
        的那一个走完了整理，其余的没有任何人再看它们一眼。线上因此攒下 295GB
        文件和零个空目录——原来只删空目录的清理等于空跑。

        五步：盘点整棵树；跳过还有主的；按文件名认领订阅与集号；能认出来的交给
        整理去比一比（残留更好就顶替入库，不占优就删掉，库里缺就补进去），认不
        出的视频和字幕留下并报告，其余杂项进回收站；最后扫掉空目录。

        删除走的是 115 自己的回收站，判断错了还能整体还原。

        ``mode == "preview"`` 是预演：认领、集号、去重判定原样跑一遍，但一个
        字节都不写——不删、不改名、不搬、不建目录、不改任务、不排后续作业。
        判定用的是同一段代码（``organize_task_file(dry_run=True)``），所以预演
        报的和执行做的不会是两回事。
        """

        config = self.pipeline.config
        # 预览与执行共用一个 kind，靠 mode 分开——和 strm_generate 一样。
        preview = str(job.get("mode") or "") == "preview"
        root = str(getattr(config, "tempDir", "") or "").strip().rstrip("/")
        if not root:
            raise RuntimeError("请先在配置中心填写 115 临时目录")
        target_dir = str(getattr(config, "targetDir", "") or "").strip()
        if not target_dir:
            raise RuntimeError("请先在配置中心填写云端媒体目录")
        local_root = Path(str(getattr(config, "localMediaRoot", "") or ""))
        _, client = self.pipeline._default_drive()
        root_id = await client.get_dir_id(root)

        # ---- 盘点 ----
        async def on_directory(visited: int, path: str) -> None:
            self._checkpoint(job["id"])
            if visited % 5 == 0:
                self.store.progress(
                    job["id"], "scan", f"已读取 {visited} 个临时目录",
                    visited, None, indeterminate=True,
                )
            await asyncio.sleep(0)

        self.store.progress(
            job["id"], "scan", f"正在盘点 {root}", 0, None, indeterminate=True,
        )
        entries = await walk_cloud_entries(
            client, root, on_directory=on_directory,
            max_directories=self.TEMP_CLEANUP_MAX_DIRECTORIES,
        )

        reserved_dirs, reserved_ids = self._temp_reserved()
        subscriptions = [
            dict(item) for item in self.pipeline.subscription_repo.fetch_all(True)
        ]
        seasons_by_tmdb, max_episode_by_tmdb = self._temp_episode_space(subscriptions)

        tally = {
            "organized": 0, "deduped": 0, "dropped": 0,
            "reserved": 0, "repointed": 0,
        }
        unknown: List[str] = []
        sidecars: List[str] = []
        touched: Dict[str, Dict[str, Any]] = {}
        errors = 0
        writes = 0
        budget_reached = False

        self.store.progress(
            job["id"], "organize", f"临时目录里有 {len(entries)} 个文件待处理",
            0, len(entries) or 1, indeterminate=False,
        )
        for index, entry in enumerate(entries, 1):
            self._checkpoint(job["id"])
            if writes >= self.TEMP_ORGANIZE_MAX_WRITES:
                budget_reached = True
                break
            path = str(entry.path)
            if entry.id in reserved_ids or any(
                path.startswith(directory + "/") for directory in reserved_dirs
            ):
                tally["reserved"] += 1
                continue
            suffix = Path(entry.name).suffix.lower()
            if suffix not in VIDEO_EXTENSIONS:
                if suffix in self.TEMP_SIDECAR_EXTENSIONS:
                    sidecars.append(path)
                    continue
                if not preview:
                    try:
                        await client.delete_file_id(entry.id, entry.parent_id)
                    except (Pan115CircuitOpenError, Pan115CredentialError,
                            _CancelledAtCheckpoint):
                        raise
                    except Exception:
                        logger.exception("Dropping temp file %s failed", path)
                        errors += 1
                        continue
                    writes += 1
                tally["dropped"] += 1
                continue

            subscription = self._temp_claim(entry.name, subscriptions)
            if not subscription:
                unknown.append(path)
                continue
            tmdb_id = int(subscription["tmdb_id"])
            movie = subscription.get("kind") == "movie"
            season: Optional[int] = None
            episode: Optional[int] = None
            if movie:
                if is_movie_extra(entry.name):
                    # 预告和样片不是这部电影，既不该顶替库里的正片，也不该在库里
                    # 空着的时候被当成正片搬进去。
                    unknown.append(path)
                    continue
            else:
                found = EpisodeFileMatcher.identify(
                    "/".join(path.split("/")[-2:]),
                    sorted(seasons_by_tmdb.get(tmdb_id, {1})),
                    max_episode_by_tmdb.get(tmdb_id, 200),
                )
                if not found:
                    unknown.append(path)
                    continue
                season, episode = found

            task = {
                "title": subscription.get("title"),
                "tmdb_id": tmdb_id,
                "media_kind": "movie" if movie else "tv",
                "season": season,
                "episode": episode,
            }
            metadata = {
                "title": subscription.get("title"),
                "release_date": subscription.get("release_date"),
                "first_air_date": subscription.get("first_air_date"),
                "tmdb_id": tmdb_id,
            }
            category = self.pipeline._category(subscription)
            try:
                identity = identity_title(task, metadata)
            except ValueError:
                unknown.append(path)
                continue
            try:
                result = await self.pipeline.organizer.organize_task_file(
                    client, entry, task, category, target_dir,
                    metadata=metadata, rule=config.organizeDedupeRule,
                    dry_run=preview,
                )
            except (Pan115CircuitOpenError, Pan115CredentialError, _CancelledAtCheckpoint):
                raise
            except Exception:
                logger.exception("Organizing leftover %s failed", path)
                errors += 1
                continue

            removed = [str(item) for item in (result.get("removed") or [])]
            if not preview:
                # 删掉的可能不止本次这一份：库里同集的其他副本也在里面，它们的
                # STRM 和 NFO 一起失效。
                self.pipeline._remove_local_strm(removed)
            kept_existing = bool(result.get("keptExisting"))
            if not preview:
                writes += len(removed) + (0 if kept_existing else 2)
            if kept_existing:
                tally["deduped"] += 1
            else:
                tally["organized"] += 1
                touched.setdefault(f"{category}/{identity}", {
                    "tmdbId": tmdb_id,
                    "kind": "movie" if movie else "tv",
                    "dir": str(local_root / category / identity),
                })
            basis = "画质" if config.organizeDedupeRule == "quality" else "体积"
            lines = decision_lines(result.get("decision"))
            tally["repointed"] += self._temp_repoint_tasks(
                tmdb_id, removed, str(result["cloudPath"]),
                result.get("cloudFileId") or entry.id,
                result.get("pickcode") or entry.pickcode,
                "\n".join([
                    f"整理临时目录：同集只留{basis}更优的一份，任务已改指该文件",
                    *lines,
                ]),
                dry_run=preview,
            )
            if lines:
                # 每一次去重都单独记一条，不只是累加计数：这一步删了文件，而删
                # 完之后能查的只有事件——两边分别是什么、谁赢了、凭哪一条赢的，
                # 不写在这里就再也拼不回来。
                self.store.progress(
                    job["id"], "organize",
                    "\n".join([
                        f"{'预演 · ' if preview else ''}同集去重 {identity}", *lines,
                    ]),
                    index, len(entries),
                )
            elif index % 5 == 0 or not kept_existing:
                self.store.progress(
                    job["id"], "organize",
                    f"已处理 {index}/{len(entries)} 个文件",
                    index, len(entries),
                )

        # ---- 空目录清扫 ----
        # 预演不扫：目录是在文件搬走之后才变空的，这会儿去数只会数出 0，
        # 报一个「将删除 0 个空文件夹」比不报更容易让人误会。
        swept = 0
        if not preview:
            swept, sweep_errors = await self._temp_sweep(job, client, root, root_id)
            errors += sweep_errors

        # ---- 报告 ----
        if unknown:
            self.store.progress(
                job["id"], "organize",
                "认不出归属、已原样保留的视频："
                + "、".join(
                    Path(name).name
                    for name in unknown[: self.TEMP_ORGANIZE_REPORT_LIMIT]
                )
                + ("…" if len(unknown) > self.TEMP_ORGANIZE_REPORT_LIMIT else ""),
            )
        if sidecars:
            self.store.progress(
                job["id"], "organize",
                "整理不搬字幕，以下字幕已原样保留："
                + "、".join(
                    Path(name).name
                    for name in sidecars[: self.TEMP_ORGANIZE_REPORT_LIMIT]
                )
                + ("…" if len(sidecars) > self.TEMP_ORGANIZE_REPORT_LIMIT else ""),
            )
        self.store.update_metadata(job["id"], {
            **_json(job["metadata_json"]),
            "unknownFiles": unknown[:200],
            "keptSidecars": sidecars[:200],
            "tally": tally,
        })

        # ---- 后续作业 ----
        # 预演不排：补 STRM、刮削、同步 Emby 都是真写盘，而预演里那些文件
        # 一个也没搬进去。
        follow_ups = [] if preview else sorted(touched.items())
        for subpath, info in follow_ups:
            follow = self.enqueue_strm_generate(
                source="temp_organize", mode="apply", subpath=subpath,
            )
            self.store.relate(
                job["id"], "job_run", follow["jobId"], "related", f"补建 {subpath} 的 STRM",
            )
            scrape = self.enqueue_metadata_scrape(
                tmdb_id=info["tmdbId"], kind=info["kind"],
                media_dir=info["dir"], source="temp_organize",
            )
            self.store.relate(
                job["id"], "job_run", scrape["jobId"], "related", f"刮削 {subpath}",
            )
        if touched and not preview:
            sync = self.enqueue_emby_sync("temp_organize", force=True)
            self.store.relate(
                job["id"], "job_run", sync["jobId"], "related", "同步 Emby 媒体库",
            )

        if preview:
            summary = (
                f"预演：将入库 {tally['organized']} 个，"
                f"库里已有同集将删除 {tally['deduped']} 个，"
                f"杂项将删除 {tally['dropped']} 个，"
                f"保留 {len(unknown)} 个认不出的视频、{len(sidecars)} 个字幕"
            )
            if tally["reserved"]:
                summary += f"；{tally['reserved']} 个文件仍有任务在用，会跳过"
            if tally["repointed"]:
                summary += f"；{tally['repointed']} 个任务的指向会跟着改"
            summary += "。本次没有动过任何文件，空文件夹要等文件真的搬走之后才数得出来"
        else:
            summary = (
                f"入库 {tally['organized']} 个，"
                f"库里已有同集删除 {tally['deduped']} 个，"
                f"杂项删除 {tally['dropped']} 个，"
                f"保留 {len(unknown)} 个认不出的视频、{len(sidecars)} 个字幕，"
                f"删除 {swept} 个空文件夹"
            )
            if tally["reserved"]:
                summary += f"；{tally['reserved']} 个文件仍有任务在用，已跳过"
            if tally["repointed"]:
                summary += f"；{tally['repointed']} 个任务已改指新文件"
            if budget_reached:
                summary += f"（写操作达到 {self.TEMP_ORGANIZE_MAX_WRITES} 次上限，本次未走完）"
        self.store.progress(
            job["id"], "organize", summary, len(entries), len(entries) or 1,
        )
        if errors:
            raise RuntimeError(f"{errors} 个文件或目录处理失败")

    def _temp_episode_space(
        self, subscriptions: Sequence[Dict[str, Any]]
    ) -> Tuple[Dict[int, Set[int]], Dict[int, int]]:
        """每部作品的候选季号与集号上限，全部从本地已有的东西读出来。

        订阅自己的季、任务表里出现过的季、媒体库本地目录下的 ``Season N``——三处
        合起来就是这部剧可能的季。集号上限只是给 ``identify`` 划一个候选范围，
        用已知最大集数加 50 兜一层余量；下限 200 是为了让一部还没建过任务的长番
        也认得出集号，同时正好落在 ``240/360/480`` 这些假集号之下。
        """

        seasons: Dict[int, Set[int]] = {}
        max_episode: Dict[int, int] = {}
        for row in self.conn.execute(
            """SELECT tmdb_id, season, MAX(episode) AS max_episode
                 FROM pipeline_task WHERE tmdb_id IS NOT NULL
                GROUP BY tmdb_id, season"""
        ).fetchall():
            key = int(row["tmdb_id"])
            seasons.setdefault(key, set()).add(int(row["season"] or 1))
            max_episode[key] = max(
                max_episode.get(key, 0), int(row["max_episode"] or 0)
            )
        local_root = Path(str(getattr(self.pipeline.config, "localMediaRoot", "") or ""))
        for subscription in subscriptions:
            raw = subscription.get("tmdb_id")
            if raw is None:
                continue
            key = int(raw)
            seasons.setdefault(key, set()).add(int(subscription.get("season") or 1))
            try:
                identity = identity_title(
                    {"title": subscription.get("title"), "tmdb_id": key},
                    {
                        "title": subscription.get("title"),
                        "release_date": subscription.get("release_date"),
                        "first_air_date": subscription.get("first_air_date"),
                        "tmdb_id": key,
                    },
                )
            except ValueError:
                continue
            folder = local_root / self.pipeline._category(subscription) / identity
            if not folder.is_dir():
                continue
            for child in folder.iterdir():
                match = self._SEASON_DIR_RE.match(child.name)
                if child.is_dir() and match:
                    seasons[key].add(int(match.group(1)))
        return seasons, {
            key: min(2000, max(value + 50, 200)) for key, value in max_episode.items()
        }

    async def _temp_sweep(
        self, job: Dict[str, Any], client: Any, root: str, root_id: str
    ) -> Tuple[int, int]:
        """Drop the 115 temp directories that 整理 emptied out.

        Every receive lands in its own folder -- 115 makes one for an offline
        download, and we make one per series for a share (see
        ``PipelineEngine._transfer_target_dir``).  整理 moves the file into the
        library and the folder stays behind forever; nothing ever removed them.
        They are not merely untidy: ``_snapshot_temp`` walks at most 20
        directories, so a temp root that keeps growing eventually stops finding
        the files a transfer just received.

        A directory goes only when its own listing is empty and every child was
        emptied first, and only when 115 really answered -- ``strict`` makes a
        failed listing raise instead of reading as "nothing in here".  Deletion
        is 115's own 回收站, so a wrong call stays reversible.
        """

        removed: List[str] = []
        state = {"kept": 0, "errors": 0, "visited": 0}

        async def sweep(path: str, dir_id: str, depth: int) -> bool:
            """Whether ``path`` holds nothing once its children are handled."""

            self._checkpoint(job["id"])
            state["visited"] += 1
            if state["visited"] > self.TEMP_CLEANUP_MAX_DIRECTORIES:
                return False
            if depth > self.TEMP_CLEANUP_MAX_DEPTH:
                return False
            empty = True
            for item in await client.list(path, strict=True):
                if not item.is_directory:
                    empty = False
                    continue
                try:
                    if not await sweep(item.path, item.id, depth + 1):
                        empty = False
                        state["kept"] += 1
                        continue
                    await client.delete_file_id(item.id, dir_id)
                    removed.append(item.path)
                    self.store.progress(
                        job["id"], "system", f"已删除 {len(removed)} 个空文件夹",
                        len(removed), len(removed) + state["kept"],
                    )
                except (Pan115CircuitOpenError, Pan115CredentialError, _CancelledAtCheckpoint):
                    raise
                except Exception:
                    logger.exception("Cleaning 115 temp directory %s failed", item.path)
                    state["errors"] += 1
                    empty = False
            return empty

        # The root itself is configuration, not leftovers -- it stays whatever
        # it holds.  A listing failure here fails the job: a sweep that cannot
        # read the directory it sweeps has nothing to report.
        await sweep(root, root_id, 0)
        return len(removed), state["errors"]

    # 一天问一次够了：一部剧从连载变完结不是分钟级的事。留 12 小时而不是 24，
    # 是为了让一次手动同步能在当天第二次真的问到 TMDB，而不是空跑一轮。
    SERIES_STATUS_MAX_AGE = timedelta(hours=12)

    async def _series_status(self, job: Dict[str, Any]) -> None:
        """把媒体库里每部剧的 TMDB 播出状态读回来。

        媒体库的完整度只对订阅中的剧算得出来——没有订阅就没人替它数集数。可货架
        上大多数剧并没有订阅，于是它们全挤在同一个「已入库」上。「这部剧播完没
        有」是另一个问题，TMDB 答得了，而且对订阅与否一视同仁，所以这里按 Emby
        快照取全量剧集，不看订阅。

        单部失败只记一笔继续走：一部剧在 TMDB 上查不到，不该让另外二十几部的状
        态跟着过期。一部都没成功才算这次作业失败——那通常意味着 TMDB 根本不通。
        """
        tmdb = self.pipeline.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        snapshots = self.pipeline.snapshots
        targets = snapshots.series_status_refresh_targets(self.SERIES_STATUS_MAX_AGE)
        total = len(targets)
        self.store.progress(
            job["id"], "fetch", f"{total} 部剧集待更新播出状态", 0, total or 1,
        )
        updated = 0
        errors = 0
        for index, target in enumerate(targets, 1):
            self._checkpoint(job["id"])
            try:
                details = await tmdb.media_details("tv", target["tmdbId"])
                snapshots.record_series_status(
                    target["tmdbId"], details.get("status"),
                )
                updated += 1
            except Exception:
                logger.exception(
                    "Reading TMDB airing status for %s failed", target["tmdbId"],
                )
                errors += 1
            self.store.progress(
                job["id"], "fetch", f"已读取 {target['title']}", index, total,
            )
            await asyncio.sleep(0)
        done = f"更新 {updated} 部剧集的播出状态"
        if errors:
            done += f"，{errors} 部读取失败"
        self.store.progress(job["id"], "fetch", done, total, total or 1)
        if errors and not updated:
            raise RuntimeError(f"{errors} 部剧集的播出状态都没读回来")

    async def _metadata_scrape(self, job: Dict[str, Any]) -> None:
        """Write the Emby sidecar metadata for one folder, or for every folder.

        Emby only scrapes an item once; when that first attempt misses, nothing
        ever retries it and the item stays blank forever.  Producing the NFO
        and artwork ourselves — from the TMDB id we already matched during
        ingest — removes that one-shot dependency entirely.
        """
        config = self.pipeline.config
        tmdb = self.pipeline.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        root = Path(str(getattr(config, "localMediaRoot", "") or "").strip())
        if not root.is_dir():
            raise RuntimeError("媒体库本地根目录不存在")

        metadata = _json(job["metadata_json"])
        force = bool(metadata.get("force"))
        if metadata.get("tmdbId") is not None:
            tmdb_id = int(metadata["tmdbId"])
            media_dir = str(metadata.get("dir") or "")
            if media_dir:
                targets = [{
                    "tmdbId": tmdb_id,
                    "kind": str(metadata.get("kind") or "tv"),
                    "dir": media_dir,
                }]
            else:
                # A re-scrape asked for from the library page knows the TMDB id
                # but not the path; the folder name carries the id, so the same
                # scan that drives the sweep resolves it.
                targets = [
                    item for item in self._scrape_targets(root)
                    if item["tmdbId"] == tmdb_id
                ]
                if not targets:
                    raise RuntimeError("媒体库本地目录中没有该 TMDB 条目")
        else:
            targets = self._scrape_targets(root)

        total = len(targets)
        self.store.progress(
            job["id"], "emby", f"共 {total} 个条目待刮削", 0, total,
        )

        def report(index: int, _total: int) -> None:
            if index % 10 == 0 or index == total:
                self.store.progress(
                    job["id"], "emby", f"已刮削 {index}/{total} 个条目", index, total,
                )

        # _checkpoint honours a cancel request; call it once up front because
        # scrape_many owns the loop and must not import job-center internals.
        self._checkpoint(job["id"])
        summary = await scrape_many(
            MetadataScraper(tmdb), targets, root, force=force, on_progress=report,
        )
        await self._refresh_after_scrape(
            metadata.get("embyItemId"), summary["changed"], targets, force=force,
        )
        done = f"更新 {summary['written']} 个，跳过 {summary['skipped']} 个"
        # Say it only when it happened: a clean library would otherwise read
        # "清理 0 个" on every sweep.
        if summary["removed"]:
            done += f"，清理失效元数据 {summary['removed']} 个"
        self.store.progress(job["id"], "emby", done, total, total)
        if summary["errors"]:
            raise RuntimeError(f"{summary['errors']} 个条目刮削失败")

    async def _refresh_after_scrape(
        self,
        emby_item_id: Optional[str],
        changed: Sequence[Dict[str, Any]] = (),
        handled: Sequence[Dict[str, Any]] = (),
        *,
        force: bool = False,
    ) -> None:
        """Tell Emby to re-read the sidecars we just wrote.

        Emby's file watcher notices the write on its own, but it only queues a
        validation pass; the metadata modes below are what make it actually
        re-read the NFO and pick up the artwork.  A failure here loses nothing
        that is already on disk, so it never fails the scrape.
        """
        mappings = self.pipeline.snapshots.mappings()
        if emby_item_id and force and mappings:
            # A single item asked for by hand is the one case worth the
            # heavy modes: an item whose stored image record points at a file
            # that no longer exists only recovers when the record is replaced.
            # Scoped to that item, never to a whole library.
            await self._refresh_library(
                mappings[0]["server_id"], str(emby_item_id),
                metadata_mode="FullRefresh", image_mode="FullRefresh",
                recursive=True, replace_metadata=True, replace_images=True,
            )
            return
        seen = set()
        for mapping in mappings:
            key = (mapping["server_id"], mapping["library_id"])
            if key in seen:
                continue
            seen.add(key)
            await self._refresh_library(
                mapping["server_id"], mapping["library_id"],
                metadata_mode="Default", image_mode="Default", recursive=True,
            )
        await self._replace_stale_emby_metadata(changed, handled)

    async def _replace_stale_emby_metadata(
        self, changed: Sequence[Dict[str, Any]], handled: Sequence[Dict[str, Any]],
    ) -> None:
        """Force Emby to drop what it guessed in favour of the NFO beside it.

        The library pass above asks only for what is *missing*, which is the
        right default -- but an item Emby already named after its own file has
        nothing missing, so that pass leaves the filename showing forever.  Two
        kinds of item need the stronger mode, and both are scoped to a single
        series or movie so nothing else in the library is touched:

        * one whose sidecars we just wrote, since the item may predate them;
        * one whose episode titles are still verbatim copies of their filenames,
          which is how a scrape that lost the race with Emby's own indexing
          repairs itself on the next run.
        """
        targets: Dict[Tuple[str, str], None] = {}
        for entry in changed:
            item = self.pipeline.snapshots.media_by_tmdb(
                int(entry["tmdbId"]), str(entry.get("kind") or "") or None,
            )
            if item:
                targets[(item["server_id"], str(item["emby_item_id"]))] = None
        stale = self.pipeline.snapshots.series_named_after_files(
            [int(entry["tmdbId"]) for entry in handled]
        )
        for entry in stale:
            targets[(entry["server_id"], str(entry["item_id"]))] = None
        for server_id, item_id in targets:
            await self._refresh_library(
                server_id, item_id,
                metadata_mode="FullRefresh", image_mode="Default",
                recursive=True, replace_metadata=True,
            )

    async def _refresh_library(self, server_id: str, target_id: str, **options: Any) -> None:
        try:
            await self.pipeline.library_sync.refresh(server_id, target_id, **options)
        except Exception as exc:
            logger.warning("Refreshing Emby target %s failed: %s", target_id, exc)

    async def _share_cherry_pick(self, job: Dict[str, Any]) -> None:
        """Read one hand-pasted pack and lay the missing episodes against it.

        A 115 read is rate limited to one request a second per account, so a
        deep pack costs minutes of wall clock; that is why this is a job with
        progress rather than a request that blocks.  The walk stops at its own
        limits and says so -- a partial answer someone can see the edge of is
        better than a request that never returns.
        """

        metadata = _json(job["metadata_json"])
        url = str(metadata.get("url") or "").strip()
        subscription_id = str(job["target_id"] or "")
        if not url:
            raise _JobExecutionError("share_url_missing", "没有提供分享链接")
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if not subscription:
            raise KeyError("订阅不存在")
        gaps = self.pipeline.manual_pack_gaps(subscription_id)
        if not gaps:
            raise _JobExecutionError(
                "no_waiting_episodes", "这部作品当前没有等待资源的集，不需要补集"
            )
        titles = self.pipeline._titles(subscription)
        _, client = self.pipeline._default_drive()
        self.store.progress(
            job["id"], "scan", "正在读取分享目录", 0, None, indeterminate=True,
        )

        def report(visited: int, queued: int) -> None:
            self._checkpoint(job["id"])
            self.store.progress(
                job["id"], "scan",
                f"已读取 {visited} 个目录，还有 {queued} 个待读",
                visited, None, indeterminate=True,
            )

        try:
            walk = await client.walk_share(
                url,
                names_work=lambda name: names_work(name, titles),
                on_progress=report,
            )
        except Pan115AccessCodeError as exc:
            raise _JobExecutionError("access_code_invalid", str(exc)) from exc
        except Pan115ShareInvalidError as exc:
            raise _JobExecutionError(
                getattr(exc, "code", "share_invalid"), str(exc)
            ) from exc
        except Pan115ShareUncertainError as exc:
            raise _JobExecutionError("share_uncertain", str(exc)) from exc

        # 包里的文件名按发布组的季号写，缺集按 TMDB 的季号写。已生效的对照是
        # 两者之间唯一的桥：不递进去，一部靠对照才搜得到源的剧扫出来必然是
        # 「一集都没对上」，而那句话读起来像「这个包没用」。
        aliases = (
            self.pipeline.season_aliases.applied_map(int(subscription["tmdb_id"]))
            if subscription.get("kind") == "tv" else {}
        )
        rows = build_preview(walk["files"], gaps, titles, aliases)
        matched = [row for row in rows if row["status"] == "matched"]
        unknown = [row for row in rows if row["status"] == "season_unknown"]
        self.store.progress(
            job["id"], "scan",
            f"读完 {walk['directoriesVisited']} 个目录，"
            f"{len(gaps)} 个缺集里对上了 {len(matched)} 集",
            walk["directoriesVisited"], walk["directoriesVisited"],
            indeterminate=False,
        )
        self.store.update_metadata(job["id"], {
            **metadata,
            "preview": {
                "url": url,
                "subscriptionId": subscription_id,
                "rows": rows,
                "wantedCount": len(gaps),
                "matchedCount": len(matched),
                "seasonUnknownCount": len(unknown),
                "fileCount": len(walk["files"]),
                "directoriesVisited": walk["directoriesVisited"],
                "truncated": walk["truncated"],
                "truncatedNote": SHARE_WALK_NOTES.get(walk["truncated"] or ""),
            },
        })

    async def _resource_link_check(self, job: Dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        resource_ids = list(metadata.get("resourceIds") or [])
        targets = self.pipeline.resources.resources_for_check(resource_ids)
        unique = {
            target["health_url_hash"]: target
            for target in targets if target.get("origin_id")
        }
        ordered = list(unique.values())
        if metadata.get("force") and ordered:
            marks = ",".join("?" for _ in ordered)
            with self.conn:
                self.conn.execute(
                    f"""DELETE FROM resource_link_health
                        WHERE url_hash IN ({marks})""",
                    [target["health_url_hash"] for target in ordered],
                )
        total = len(ordered)
        self.store.progress(
            job["id"], "link_check", "准备检测资源链接", 0, total,
            indeterminate=False,
        )
        try:
            for offset in range(0, total, 100):
                self._checkpoint(job["id"])
                chunk = ordered[offset:offset + 100]
                await self.pipeline._pansou_check([
                    {
                        "url": target["share_url"],
                        "_access_code": target.get("access_code"),
                        "url_hash": target["health_url_hash"],
                    }
                    for target in chunk
                ])
                current = min(offset + len(chunk), total)
                self.store.progress(
                    job["id"], "link_check",
                    f"已检测 {current}/{total} 个链接",
                    current, total, indeterminate=False,
                )
        except PansouSearchError as exc:
            self._defer_pansou(job, exc)
        seen_resources = set()
        for target in ordered:
            resource_id = target["resource_id"]
            if resource_id in seen_resources:
                continue
            seen_resources.add(resource_id)
            self.pipeline.resources.add_validation_event(
                resource_id, "pansou_check", "completed",
                detail="PanSou 链接检测完成", job_id=job["id"],
            )
            self.store.relate(
                job["id"], "resource_item", resource_id, "related", "资源链接"
            )

    _MAX_SIBLINGS = 8

    async def _discover_tmdb_siblings(
        self, job: Dict[str, Any], subscription: Dict[str, Any], tmdb_id: int
    ) -> int:
        """按订阅的名字搜 TMDB，把同一部剧的其它条目记进名单。

        TMDB 的目录本身就把这些国漫拆成了好几条，而发布组的帖子里从来不写这些号。
        搜出来的先一律 ``blocked``——发现一个兄弟不等于授权它往订阅里塞集号，
        放行是人在订阅详情页的「更多 → 剧集映射」里点的。

        搜不到换了主名的那种（《斩神 第2季》之于《斩神之凡尘神域》）也不奇怪：
        订阅的 ``aliases`` 里加个短名重探，或者在界面上直接粘 TMDB ID。
        """

        tmdb = self.pipeline.tmdb
        if not tmdb:
            return 0
        # 分类那一头判「这条资源是不是在说兄弟」用的就是这几个名字，搜的口径
        # 必须和它一致，否则名单里的东西拦不住真正会被吸进来的标题。
        titles = self.pipeline.resources._subscription_titles(subscription)
        seen: Dict[int, Dict[str, Any]] = {}
        for title in titles:
            for candidate in await tmdb.search_tv(title):
                sibling_id = int(candidate.id)
                if sibling_id == tmdb_id or sibling_id in seen:
                    continue
                relation = sibling_relation(
                    titles, candidate.title, candidate.original_title
                )
                if relation is None:
                    continue
                seen[sibling_id] = {
                    "sibling_tmdb_id": sibling_id,
                    "title": candidate.title,
                    "original_title": candidate.original_title,
                    "first_air_date": candidate.first_air_date,
                    # 搜索这一路白给的海报。三条同名的《一念永恒》摆在弹窗里，
                    # 除了海报没有任何东西能一眼把它们分开——顺手存下，零额外请求。
                    "poster_path": candidate.poster_path,
                    "marker": family_marker(candidate.title)
                    or family_marker(candidate.original_title or ""),
                    "state": "duplicate" if relation == "duplicate" else "blocked",
                }
            await asyncio.sleep(0)
        if seen:
            SiblingStore(self.conn).upsert_many(tmdb_id, list(seen.values()))
        await self._fill_sibling_seasons(job, tmdb_id)
        self.store.progress(
            job["id"], "tmdb", f"同族条目 {len(seen)} 条", 0, len(seen) or 1,
        )
        return len(seen)

    async def _fill_sibling_seasons(
        self, job: Dict[str, Any], tmdb_id: int
    ) -> None:
        """给名单里还没有季集结构的条目各补一次 ``media_details``。

        搜索那一路给得出海报，给不出「共几季、每季多少集」——而弹窗里两行摆在
        一起能不能看出编号差异，全靠这一列：``S01E52/S02E54/S03E59/S04E35`` 挨着
        本订阅的 ``S01E200``，「发布组第 3 季就是本订阅第 107 集起」这句话自己
        就跳出来了。

        一轮最多补 ``_MAX_SIBLINGS`` 条，拉不动的下一轮再来：这是界面上的说明
        文字，不值得为它拖垮整轮探测。
        """

        tmdb = self.pipeline.tmdb
        if not tmdb:
            return
        store = SiblingStore(self.conn)
        pending = [
            row for row in store.list_for(tmdb_id) if not row.get("seasons_json")
        ][: self._MAX_SIBLINGS]
        for row in pending:
            self._checkpoint(job["id"])
            sibling_id = int(row["sibling_tmdb_id"])
            try:
                details = await tmdb.media_details("tv", sibling_id)
            except Exception as error:  # noqa: BLE001 - 补说明文字，拉不动就算了
                logger.warning(
                    "同族条目 %s 的季集结构没取到：%s", sibling_id, repr(error)
                )
                continue
            store.set_seasons(tmdb_id, sibling_id, details.get("seasons") or [])
            await asyncio.sleep(0)

    async def _sibling_candidates(
        self, job: Dict[str, Any], tmdb_id: int, air_dates: Dict[Tuple[int, int], str]
    ) -> List[AliasCandidate]:
        """同族条目的播出日期，对撞成「发布组集号 → 本号坐标」的候选。

        只挑得出来的那几条（见 :meth:`SiblingStore.date_sources`）——搜回来的名单
        里大半是「素手遮天」这种撞名的别的剧，当黑名单有用，当日期表是噪音。
        挑中的和它是不是 ``blocked`` 无关：「默认不绑」管的是资源标题，和这里拿
        日期算偏移是两件事。
        """

        tmdb = self.pipeline.tmdb
        if not tmdb or not air_dates:
            return []
        rows = SiblingStore(self.conn).date_sources(tmdb_id, self._MAX_SIBLINGS)
        candidates: List[AliasCandidate] = []
        for index, row in enumerate(rows, 1):
            self._checkpoint(job["id"])
            sibling_id = int(row["sibling_tmdb_id"])
            try:
                details = await tmdb.media_details("tv", sibling_id)
                episodes: List[Dict[str, Any]] = []
                for season in sorted(
                    int(item["season"]) for item in details.get("seasons") or []
                ) or [1]:
                    episodes.extend(await tmdb.season_episodes(sibling_id, season))
            except Exception as error:  # noqa: BLE001 - 一个兄弟拉不动不该拖垮整轮
                logger.warning(
                    "同族条目 %s 的播出日期没取到：%s", sibling_id, repr(error)
                )
                continue
            candidates.extend(
                sibling_candidates(
                    episodes, air_dates, str(row["title"] or ""), sibling_id
                )
            )
            self.store.progress(
                job["id"], "tmdb", f"已读同族条目《{row['title']}》", index, len(rows),
            )
            await asyncio.sleep(0)
        return candidates

    def _alias_took_effect(self, subscription: Dict[str, Any]) -> Tuple[int, int]:
        """对照刚生效（或刚被新证据撤回），资源库和等资源的任务当轮就跟上。

        从前这个作业只写判定、不碰 ``applied_at``，所以什么都不用做。现在判得死的
        当场生效，覆盖跟着变，那批任务等的就是这一下——没有理由让人再干等一个调度
        周期。

        ``season`` 传 ``None``：对照里那个季号是**资源方**写的，和
        ``pipeline_task.season``（TMDB 坐标）不是一套编号，拿它去过滤一条都唤不醒。
        WHERE 只认 ``waiting_resource``，``failed`` 的任务一条不动。
        """

        self.pipeline.resources.classify_for_subscription(subscription)
        woken = self.pipeline.store.wake_waiting_resources(
            int(subscription["tmdb_id"]), "tv",
        )
        refreshed = self.pipeline.refresh_awaiting_selection_candidates(subscription)
        return woken, refreshed

    async def _season_alias_probe(self, job: Dict[str, Any]) -> None:
        """发布组说的那个季号，在 TMDB 上是第几季第几集起。分两步。

        **先用本订阅的剧集组。** 剧集组是 TMDB 条目自己带的第二套编号，整部剧只认
        一个、整组照用：《一念永恒》唯一的「分季」组把 200 集切成四篇，发布组的
        S03 就是质子篇。只有一个非空组就直接用；好几个时按资源发布日期挑那个逐条
        对得上的，挑不出来就不用（``choose_group``）。人可以换组或关掉。

        **剧集组管不到的，再交给后备**：两种规律（季标签只是装饰、全剧连续编号）和
        同族条目，**判据是日期**——把资源里最大的集号按候选翻成 TMDB 集号，看播出
        日期与资源发布日期差几天。这一步不再把剧集组拆成段逐季挑，否则又会拼出
        「第 2 季用这个组、第 3 季用那个组」。

        一个发布组季号算出来可能是好几段：发布组把整部剧当第一季、集号一路连续
        排下去时，第 1–15 集在 TMDB 第 1 季，第 16 集起就是第 2 季了。

        判得死的**当场生效**——那一档的定义就是「没有第二个说得通的方案」，再要人
        点一次确认，等于把已经做出的判断作废。判不死的记成「没能算出映射」，覆盖一
        个字节不动，出口只有重新映射。
        """

        tmdb = self.pipeline.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        subscription_id = str(_json(job["metadata_json"]).get("subscriptionId") or "")
        subscription = next(
            (
                item for item in self.pipeline.subscription_repo.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if not subscription or str(subscription.get("kind") or "tv") != "tv":
            self.store.finish(job["id"], "succeeded", "订阅不存在或不是剧集，未做对照")
            return
        tmdb_id = int(subscription["tmdb_id"])
        sibling_tmdb_id = int(_json(job["metadata_json"]).get("siblingTmdbId") or 0)
        if sibling_tmdb_id:
            await self._map_from_sibling(job, subscription, tmdb_id, sibling_tmdb_id)
            return
        aliases = SeasonAliasStore(self.conn)
        # 人点的「重新探测」只让着人的决定：机器自己生效过的季号照样重判，新证据
        # 推翻了它就跟着改或撤回——让着它，判错的那条就再也没有出口。分类循环排
        # 的自动探测只补还没对上的季号：它一天一轮，不该每轮都把判死的结论再掀开。
        manual = str(job.get("source") or "") == "manual"

        def settled() -> set:
            return {
                int(row["publisher_season"]) for row in aliases.list_for(tmdb_id)
                if row["applied_by"] == "user" or row["state"] == "rejected"
                or (row["applied_at"] and not manual)
            }

        # 同族名单在没有季号错位的剧上也要建——它同时是「已知兄弟」的黑名单，
        # 分类那一头等着用，所以放在下面的早退之前。
        found = await self._discover_tmdb_siblings(job, subscription, tmdb_id)
        reach = self.pipeline.resources.declared_season_reach(subscription)
        details = await tmdb.media_details("tv", tmdb_id)
        season_lengths = [
            (int(item["season"]), int(item.get("episodeCount") or 0))
            for item in sorted(
                details.get("seasons") or [], key=lambda item: int(item["season"])
            )
        ]
        tmdb_seasons = {season for season, _ in season_lengths}
        length_by_season = dict(season_lengths)
        # 两套编号并存有两个特征，各管一种写法：**季号超出 TMDB 的季数**（发布组
        # 按篇章分季，一念永恒的「质子篇」写作 S03），**集号超出 TMDB 该季的长度**
        # （发布组把整部剧当第一季，S01E107 一路排下去）。两者都不占的剧，季号本来
        # 就对得上，没什么可翻译的。
        needing = sorted(
            season for season in reach
            if (season > 1 and season not in tmdb_seasons)
            or (
                length_by_season.get(season)
                and reach[season] > length_by_season[season]
            )
        )
        # 自动探测只看还没人处理、也还没对上的季号；人点的重新探测连本订阅剧集组
        # 管到的季号一起过一遍——换了组、或者人映射过的同族条目落点和剧集组一致，
        # 都要在这一轮理顺，护栏交给 ``record``。
        if not (needing if manual else [s for s in needing if s not in settled()]):
            self.store.finish(
                job["id"], "succeeded",
                f"发现 {found} 个同族条目，资源里的季号不需要对照" if found
                else "资源里的季号不需要对照",
            )
            return
        self.store.progress(
            job["id"], "tmdb", f"{len(needing)} 个资源季号待对照", 0, len(needing),
        )
        groups: List[Dict[str, Any]] = []
        for record in await tmdb.episode_groups(tmdb_id):
            if record["groupCount"] <= 0:
                continue
            groups.append({**record, "segments": await tmdb.episode_group(record["id"])})
        groups = usable_groups(groups)
        rules = AliasRuleStore(self.conn)
        rules.save_groups(tmdb_id, groups)
        air_dates: Dict[Tuple[int, int], str] = {}
        for season in sorted(tmdb_seasons or {1}):
            for episode in await tmdb.season_episodes(tmdb_id, season):
                if episode.get("air_date"):
                    air_dates[(int(episode["season"]), int(episode["episode"]))] = str(
                        episode["air_date"]
                    )
        evidence = {
            season: self.pipeline.resources.alias_evidence(subscription, season)
            for season in needing
        }
        group, reason, chosen_by = self._alias_group(
            tmdb_id, rules, groups, needing, evidence, air_dates, manual,
        )
        # 比的是整张生效表，不只是季号：重判可能只改了偏移，季号集合纹丝不动。
        before = aliases.applied_map(tmdb_id)
        if manual:
            # 本订阅剧集组派生的别名，和现在认的组说法不一样的先撤下：换了组、关掉
            # 了、TMDB 改了组。人映射过又恰好一致的同族条目，``release`` 还给它。
            for season in sorted({
                int(row["publisher_season"]) for row in aliases.list_for(tmdb_id)
                if row["source"] == "tmdb_group" and not row["source_tmdb_id"]
                and row["state"] != "rejected"
            }):
                current = group_candidate(group, season) if group else None
                rows = aliases.segments_for(tmdb_id, season)
                if current is None or rows_landing(rows) != candidate_landing(current):
                    # ``release`` 不看 applied_by：剧集组是整条规则，规则换了，按旧规则
                    # 写的行就没有依据了——人要保留，是去选回那个组。
                    aliases.release(tmdb_id, season)
        # 第一步：本订阅的剧集组。它是这部剧自己的第二套编号，管得到的季号直接照它
        # 翻，不用日期去挑——挑的那一步在选组的时候已经做过了。
        covered: set = set()
        translated = 0
        for season in needing if manual else [s for s in needing if s not in settled()]:
            candidate = group_candidate(group, season) if group else None
            if candidate is None or identity_mapping(season, candidate):
                continue
            self._checkpoint(job["id"])
            # 剧集组管得到的季号不再交给后备去判，哪怕 ``record`` 让着人的决定没写：
            # 人否决过、或映射到了落点不同的同族条目，那就是人的答案。
            covered.add(season)
            scored = score_candidates([candidate], evidence[season], air_dates)
            rows = aliases.record(tmdb_id, season, {
                "candidate": candidate,
                "state": "active",
                "reason": reason,
                "groupId": str(group["id"]) if group else None,
                "matches": scored[0]["matches"] if scored else [],
                "alternatives": [],
            }, source="tmdb_group", applied_by=chosen_by)
            if rows and not rows[0]["source_tmdb_id"] and all(
                row["state"] == "active" and row["applied_at"] for row in rows
            ):
                translated += 1
        # 第二步：剧集组管不到的，交给两种规律和同族条目，按日期判。
        targets = [s for s in needing if s not in covered and s not in settled()]
        siblings = (
            await self._sibling_candidates(job, tmdb_id, air_dates) if targets else []
        )
        decided = 0
        for index, season in enumerate(targets, 1):
            self._checkpoint(job["id"])
            decision = decide(
                score_candidates(
                    candidate_offsets([], season, season_lengths, siblings),
                    evidence[season], air_dates,
                )
            )
            if decision:
                aliases.record(tmdb_id, season, decision, source="pattern")
                decided += 1
            self.store.progress(
                job["id"], "tmdb", f"已对照资源第 {season} 季", index, len(targets),
            )
            await asyncio.sleep(0)
        # 生效的季号变了才重新分类：这一轮可能一条都没判死，也可能把上一轮自动生效
        # 的行按新证据撤了回来——两种都要让资源库跟着重算。
        woken = 0
        if aliases.applied_map(tmdb_id) != before:
            woken, _ = self._alias_took_effect(subscription)
        unresolved = len(targets) - decided
        parts = []
        if covered and group:
            kept = len(covered) - translated
            parts.append(
                f"按剧集组「{str(group.get('name') or '').strip()}」翻译了 {translated} 个季号"
                + (f"，{kept} 个季号你另有处理，未改" if kept else "")
            )
        elif groups and reason:
            parts.append(f"没用剧集组：{reason}")
        if targets:
            parts.append(
                f"{decided}/{len(targets)} 个资源季号算出映射并已生效"
                + (f"，{unresolved} 个没能算出" if unresolved else "")
            )
        elif not covered:
            parts.append("资源里要对照的季号都已有人处理过，未改动")
        self.store.finish(
            job["id"], "succeeded",
            "；".join(parts) + (f"；唤醒了 {woken} 个等资源的任务" if woken else ""),
        )

    def _alias_group(
        self,
        tmdb_id: int,
        rules: AliasRuleStore,
        groups: List[Dict[str, Any]],
        seasons: List[int],
        evidence: Dict[int, List[Dict[str, Any]]],
        air_dates: Dict[Tuple[int, int], str],
        manual: bool,
    ) -> Tuple[Optional[Dict[str, Any]], str, str]:
        """这一轮认哪个剧集组：（组，理由，谁定的）。

        人选过的照办，包括「不用剧集组」。机器选的，自动探测沿用上一次的——组还在
        就不重挑，免得证据多一条就换一次组；人点重新探测才重挑。
        """

        rule = rules.get(tmdb_id) or {}
        by_id = {str(group["id"]): group for group in groups}
        chosen = str(rule.get("group_id") or "")
        if rule.get("chosen_by") == "user":
            if not chosen:
                return None, str(rule.get("reason") or "你选了不用剧集组"), "user"
            if chosen in by_id:
                return by_id[chosen], str(rule.get("reason") or "你选的剧集组"), "user"
            return None, "你选的剧集组在 TMDB 上已经没有了", "user"
        if rule.get("chosen_by") == "auto" and not manual and chosen in by_id:
            return by_id[chosen], str(rule.get("reason") or ""), "auto"
        group, reason = choose_group(groups, seasons, evidence, air_dates)
        rules.choose(tmdb_id, str(group["id"]) if group else None, "auto", reason)
        return group, reason, "auto"

    async def _all_episodes(self, tmdb_id: int) -> List[Dict[str, Any]]:
        """一个 TMDB 条目的全部剧集。季号从 ``media_details`` 来，别硬猜。

        没有 ``seasons`` 的条目退回 ``[1]``——TMDB 上偶尔有只建了主条目没建季的
        记录，第 1 季照样拉得出来。
        """

        tmdb = self.pipeline.tmdb
        if not tmdb:
            return []
        details = await tmdb.media_details("tv", tmdb_id)
        rows: List[Dict[str, Any]] = []
        for season in sorted(
            int(item["season"]) for item in details.get("seasons") or []
        ) or [1]:
            rows.extend(await tmdb.season_episodes(tmdb_id, season))
            await asyncio.sleep(0)
        return rows

    async def _map_from_sibling(
        self,
        job: Dict[str, Any],
        subscription: Dict[str, Any],
        tmdb_id: int,
        sibling_tmdb_id: int,
    ) -> None:
        """人指着一个 TMDB 条目说「按它的编号来」，照办。

        自动探测要在剧集组、绝对编号、几个同族条目之间挑一个，所以得过 ``decide``
        的三道判据。这里没什么可挑的：对撞**本身不需要资源证据**——同一天播出的
        两集就是同一集，那是 TMDB 自己的两份记录在互相印证。``score_candidates``
        仍跑一次，但只当摆出来的佐证，不当判据。

        **算完直接生效。** 你点「映射到订阅」时说的就是「按它的编号来」，算完再问
        一遍「真要按它的编号来吗」，是把同一个意图拆成两次点击。

        **只让着人对别的条目做过的决定**，护栏全在 ``record``。机器判的季号、这个
        条目自己被否决过的季号，都是这一次点击要推翻的：《一念永恒》的 S03 先被判给
        了本订阅，第二天人按 331477 映射，S03 被当成「你已处理过」跳掉，从此挂在谁
        名下都改不回来。

        **落点和本订阅的别名一模一样的，不抢过来**：还记在本订阅名下，这个条目记进
        ``sameAs``，界面上说「与本订阅剧集组一致」——同一套编号，出处写本订阅自己。
        """

        tmdb = self.pipeline.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        title = self._sibling_title(subscription, sibling_tmdb_id)
        self.store.progress(job["id"], "tmdb", f"正在读《{title}》的播出日期", 0, 3)
        own_episodes = await self._all_episodes(tmdb_id)
        air_dates: Dict[Tuple[int, int], str] = {
            (int(row["season"]), int(row["episode"])): str(row["air_date"])
            for row in own_episodes if row.get("air_date")
        }
        sibling_episodes = await self._all_episodes(sibling_tmdb_id)
        self.store.progress(job["id"], "tmdb", "正在按播出日期对撞编号", 1, 3)
        pairs = sibling_season_candidates(
            sibling_episodes, air_dates, title, sibling_tmdb_id
        )
        # 恒等段不记。同族第 1 季正好落在本订阅 S01E01、偏移 0，说明这一季的编号
        # 两边本来就一样——记下来只是添一行永远不改变任何坐标的东西，还要占掉
        # 弹窗里一行位置，让人以为「这里有个映射」。
        usable = [
            (season, candidate) for season, candidate in pairs
            if not identity_mapping(season, candidate)
        ]
        if not usable:
            self.store.finish(
                job["id"], "succeeded",
                f"《{title}》的播出日期和本订阅对不上，没能算出映射" if not pairs
                else f"《{title}》的编号和本订阅本来就一致，无需映射",
            )
            return
        aliases = SeasonAliasStore(self.conn)
        recorded = same = 0
        for index, (season, candidate) in enumerate(usable, 1):
            self._checkpoint(job["id"])
            evidence = self.pipeline.resources.alias_evidence(subscription, season)
            scored = score_candidates([candidate], evidence, air_dates)
            rows = aliases.record(tmdb_id, season, {
                "candidate": candidate,
                "state": "active",
                "reason": f"人工指定按同族条目《{title}》({sibling_tmdb_id}) 的编号"
                          f"映射，播出日期逐集对撞得出",
                "matches": scored[0]["matches"] if scored else [],
                "alternatives": [],
            }, applied_by="user")
            live = bool(rows) and all(
                row["state"] == "active" and row["applied_at"] for row in rows
            )
            if live and int(rows[0]["source_tmdb_id"] or 0) == sibling_tmdb_id:
                recorded += 1
            elif (
                live and not rows[0]["source_tmdb_id"]
                and rows_landing(rows) == candidate_landing(candidate)
            ):
                same += 1
            self.store.progress(
                job["id"], "tmdb", f"已映射资源第 {season} 季", index, len(usable),
            )
            await asyncio.sleep(0)
        skipped = len(usable) - recorded - same
        woken = 0
        if recorded:
            woken, _ = self._alias_took_effect(subscription)
        self.store.finish(
            job["id"], "succeeded",
            f"已按《{title}》的编号翻译资源库，{recorded} 个季号的映射已生效"
            + (f"，唤醒了 {woken} 个等资源的任务" if woken else "")
            + (f"；{same} 个季号与本订阅的别名一致" if same else "")
            + (f"；另有 {skipped} 个季号你在别的条目上处理过，未覆盖" if skipped else ""),
        )

    async def _resource_permanent_recheck(self, job: Dict[str, Any]) -> None:
        resource_ids = list(_json(job["metadata_json"]).get("resourceIds") or [])
        rows = self.pipeline.resources.resources_for_check(
            resource_ids, permanent_only=True
        )
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["resource_id"], []).append(row)
        total = len(resource_ids)
        completed = 0
        for resource_id in resource_ids:
            self._checkpoint(job["id"])
            variants = grouped.get(resource_id, [])
            if not variants:
                completed += 1
                self.store.progress(
                    job["id"], "recheck",
                    f"已跳过 {completed}/{total} 个非永久失效资源",
                    completed, total,
                )
                continue
            candidates = []
            seen_codes = set()
            for variant in variants:
                code = variant.get("access_code") or ""
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                candidates.append(variant)
                if len(candidates) >= 3:
                    break
            with self.conn:
                marks = ",".join("?" for _ in candidates)
                if candidates:
                    self.conn.execute(
                        f"""DELETE FROM resource_link_health
                            WHERE url_hash IN ({marks})""",
                        [item["health_url_hash"] for item in candidates],
                    )
            self.store.progress(
                job["id"], "pansou_recheck",
                f"正在通过 PanSou 预检第 {completed + 1}/{total} 个资源",
                completed, total,
            )
            try:
                health = await self.pipeline._pansou_check([
                    {
                        "url": item["share_url"],
                        "_access_code": item.get("access_code"),
                        "url_hash": item["health_url_hash"],
                    }
                    for item in candidates
                ])
            except PansouSearchError as exc:
                self._defer_pansou(job, exc)
            eligible = [
                item for item in candidates
                if (
                    health.get(item["health_url_hash"], {}).get("state") == "ok"
                    or (
                        health.get(item["health_url_hash"], {}).get("state") == "locked"
                        and bool(item.get("access_code"))
                    )
                )
            ]
            if not eligible:
                self.pipeline.resources.record_recheck(
                    resource_id, "pansou_blocked",
                    "PanSou 未确认链接可用，未请求 115", job["id"],
                )
                completed += 1
                self.store.progress(
                    job["id"], "pansou_recheck",
                    f"已复核 {completed}/{total} 个资源",
                    completed, total,
                )
                continue
            _, client = self.pipeline._default_drive()
            restored = False
            explicit_invalid: Optional[Pan115ShareInvalidError] = None
            for candidate in eligible:
                self._checkpoint(job["id"])
                self.store.progress(
                    job["id"], "pan115_recheck",
                    "PanSou 已通过，正在执行 115 只读验证",
                    completed, total,
                )
                try:
                    await client.validate_share(candidate["health_url"])
                    self.pipeline.resources.restore_share(
                        resource_id, "115 只读验证确认分享可访问", job["id"]
                    )
                    restored = True
                    break
                except Pan115AccessCodeError as exc:
                    if candidate.get("origin_id"):
                        self.pipeline.resources.mark_origin_access_error(
                            candidate["origin_id"], str(exc)
                        )
                    self.pipeline.resources.record_recheck(
                        resource_id, "access_code_invalid", str(exc), job["id"],
                        candidate.get("origin_id"),
                    )
                except Pan115ShareInvalidError as exc:
                    explicit_invalid = exc
                    break
                except Pan115ShareUncertainError as exc:
                    self.pipeline.resources.record_recheck(
                        resource_id, "uncertain", str(exc), job["id"],
                        candidate.get("origin_id"),
                    )
                except Pan115CircuitOpenError as exc:
                    self.store.finish(
                        job["id"], "waiting_retry", "115 风控保护开启，稍后继续复核",
                        failure_code="pan115_circuit_open",
                        failure_detail=str(exc),
                        next_run_at=iso(
                            utcnow() + timedelta(seconds=exc.retry_after)
                        ),
                    )
                    raise _JobDeferred() from exc
                except Pan115CredentialError:
                    self.pipeline.resources.record_recheck(
                        resource_id, "credential_invalid",
                        "115 凭证失效，未改写永久状态", job["id"],
                    )
                    raise
            if explicit_invalid:
                self.pipeline.resources.mark_share_invalid(
                    variants[0]["share_hash"], explicit_invalid.code,
                    str(explicit_invalid), source="pan115_recheck",
                    job_id=job["id"],
                )
            elif not restored:
                self.pipeline.resources.record_recheck(
                    resource_id, "not_restored",
                    "没有来源通过 115 只读验证，保留永久状态", job["id"],
                )
            self.store.relate(
                job["id"], "resource_item", resource_id, "related", "永久失效资源"
            )
            completed += 1
            self.store.progress(
                job["id"], "pan115_recheck",
                f"已复核 {completed}/{total} 个资源",
                completed, total,
            )

    def _record_resource_refresh(self, subscription_id: str, **values: Any) -> None:
        """Keep legacy unit-test pipelines and optional integrations compatible."""

        recorder = getattr(self.pipeline, "record_resource_refresh", None)
        if callable(recorder):
            recorder(subscription_id, **values)

    def _defer_pansou(
        self, job: Dict[str, Any], exc: PansouSearchError
    ) -> None:
        attempt = int(self.store.get(job["id"]).get("attempt_count") or 1)
        if attempt > 2 or (
            exc.status_code is not None and exc.status_code not in {429, 502, 503, 504}
        ):
            raise exc
        delay = int(exc.retry_after or (300 if attempt == 1 else 1800))
        self.store.finish(
            job["id"], "waiting_retry", "PanSou 暂时不可用，作业稍后重试",
            failure_code="pansou_retry",
            failure_detail=str(exc),
            next_run_at=iso(utcnow() + timedelta(seconds=max(60, delay))),
        )
        raise _JobDeferred()

    def _checkpoint(self, job_id: str) -> None:
        if self.store.cancelled(job_id):
            self.store.finish(job_id, "cancelled", "作业已在安全检查点停止")
            raise _CancelledAtCheckpoint()

    def _recent_resource_jobs(self, since: Optional[str]) -> List[str]:
        if since:
            rows = self.conn.execute(
                "SELECT id FROM resource_fetch_job WHERE created_at >= ?",
                (since,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT id FROM resource_fetch_job"
            ).fetchall()
        return [row["id"] for row in rows]

    @staticmethod
    def _pipeline_title(task: Dict[str, Any]) -> str:
        if task.get("media_kind") == "movie":
            return task["title"]
        return (
            f"{task['title']} S{int(task.get('season') or 0):02d}"
            f"E{int(task.get('episode') or 0):02d}"
        )

    @staticmethod
    def _public(result: Dict[str, Any]) -> Dict[str, Any]:
        job = result["job"]
        return {
            "jobId": job["id"],
            "state": job["state"],
            "deduplicated": result["deduplicated"],
        }


