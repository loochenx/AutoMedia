"""One resource lane, shared PanSou and Telegram locks, no transfer commands."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from app.domain import subscription_titles
from app.pipeline_store import iso, utcnow
from app.repositories import write_transaction
from app.services.gap_activity import (
    CHANNEL_HITS, LEGACY_CHANNEL_HITS, record_search_result, save_search_request, save_search_scope, search_relations, search_request,
)
from app.services.episode_gap_query import verified_gap_ids
from app.services.episode_gaps import Evidence, age_days, enabled, has_due, save_round, searchable_tasks
from app.services.external_sources import ExternalSourceError, enabled_sources, fetch_source
from app.services.gap_insights import alternate_numbers
from app.services.library_inventory import InventoryUnavailable
from app.services.telegram_history import search_history

from .gap_review import enqueue_review, review_transfer

if TYPE_CHECKING:
    from .center import JobCenter


_SKIPPED = "库存或任务条件已变化，本轮未检索"
_UNCONFIGURED = "未配置可用来源"
_PARTIAL = "部分渠道未完成检索，等待重试"
_EMPTY = "本轮未找到资源"


def _search_summary(results: set[str | None]) -> tuple[str, str]:
    if not results or results <= {_SKIPPED, None}:
        return "gap_skipped", "本轮未检索"
    if results == {_UNCONFIGURED}:
        return "gap_unconfigured", _UNCONFIGURED
    if results.intersection({None, _PARTIAL, "部分渠道未完成检索", _UNCONFIGURED, _SKIPPED}):
        return "gap_partial", "部分检索未完成"
    if results == {_EMPTY}:
        return "gap_empty", _EMPTY
    if results.intersection({CHANNEL_HITS, LEGACY_CHANNEL_HITS}):
        return "gap_hits", CHANNEL_HITS
    return "gap_finished", "本轮检索已结束"


def due_feeds(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    return [s for s in enabled_sources(conn, "rss") if not s["next_run_at"] or s["next_run_at"] <= iso(now)]


class GapJobs:
    def __init__(self, center: JobCenter):
        self.center = center
        self.conn = center.conn
        self.pipeline = center.pipeline

    def automatic(self) -> bool:
        return self.pipeline.config.resourcePrewarmScope != "disabled" and enabled(self.conn)

    def enqueue_due(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        if due_feeds(self.conn, now):
            self.center.store.enqueue(module="resources", kind="resource_feed_sync", title="订阅源更新",
                                      source="scheduled", target_type="feed", target_id="all", priority=65)
        if self.automatic():
            if has_due(self.conn, now):
                self.enqueue(None, False, "scheduled")
            enqueue_review(self, now)

    async def review(self, job: dict) -> None:
        await review_transfer(self, job)

    def enqueue(self, task_ids: list[str] | None, deep: bool, source: str,
                *, request: tuple[str, str] | None = None) -> str:
        ids = sorted(set(task_ids or []))
        key = hashlib.sha256(json.dumps(ids).encode()).hexdigest() if ids else "all"
        with write_transaction(self.conn):
            if request and (saved := search_request(self.conn, request[0])):
                if saved["fingerprint"] != request[1]:
                    raise ValueError("此补搜请求已绑定到其他分集")
                return str(saved["jobId"])
            active = search_relations(self.conn, ids, active_only=True)
            existing = {row["id"] for row in active.values()}
            if active:
                if len(active) == len(ids) and len(existing) == 1:
                    job_id = next(iter(existing))
                    if request:
                        save_search_request(self.conn, job_id, request, len(ids), iso())
                    return job_id
                raise ValueError("所选分集中已有补搜在执行，请等本轮结束")
            result = self.center.store.enqueue(
                module="resources", kind="episode_gap_search", title="缺集补搜", source=source,
                target_type="episode_gaps", target_id=key, mode="deep" if deep else "normal",
                metadata={"taskIds": ids, "deep": deep}, priority=25 if source == "manual" else 75,
                progress_unit="订阅", commit=False)
            job_id = str(result["job"]["id"])
            save_search_scope(self.conn, job_id, ids, iso())
            if request:
                save_search_request(self.conn, job_id, request, len(ids), iso())
            return job_id

    async def feeds(self, job: dict) -> None:
        sources = due_feeds(self.conn, utcnow())
        failed = 0
        for i, src in enumerate(sources[:10], 1):
            evidence = await self.fetch(job, src, None)
            failed += int(not evidence.complete)
            self.center.store.progress(job["id"], "feed", f"已检查 {i} 个来源，{failed} 个待重试", i, len(sources))

    async def fetch(self, job: dict, src: dict, title: str | None) -> Evidence:
        def check() -> None:
            self.center._checkpoint(job["id"])
        check()
        scope = "全剧" if title else "订阅更新"
        try:
            n = await fetch_source(self.conn, src["id"], query=title, proxy=self.pipeline.config.httpProxy,
                                   checkpoint=check, catalog=self.pipeline.resources)
        except ExternalSourceError as exc:
            return Evidence(src["name"], title or "", scope, 0, str(exc), False, exc.retry_at)
        if n:
            self.pipeline.classify_collected_resources()
        return Evidence(src["name"], title or "", scope, n, "已检索")

    async def pansou(self, job: dict, title: str, season: int, deep: bool) -> Evidence:
        catalog = self.pipeline.resources
        scope = "深度搜索" if deep else "全剧"
        limited = self.conn.execute("""SELECT MAX(expires_at) FROM resource_query WHERE provider='pansou'
            AND error_code='rate_limited' AND expires_at>?""", (iso(),)).fetchone()[0]
        if limited:
            return Evidence("PanSou", title, scope, 0, "限流，稍后重试", False, limited)
        result = catalog.schedule_fetch("pansou", title, "tv", season, priority=25,
                                        reason="gap_deep" if deep else "gap_search")
        if result["jobId"]:
            for _ in range(20):
                self.center._checkpoint(job["id"])
                await self.pipeline.process_resource_fetch()
                state = self.conn.execute("SELECT state FROM resource_fetch_job WHERE id=?",
                                          (result["jobId"],)).fetchone()
                if state and state[0] == "completed":
                    break
                await asyncio.sleep(0.2)
            else:
                return Evidence("PanSou", title, scope, 0, "查询仍在排队", False)
        row = catalog.query("pansou", title, "tv", season)
        if not row or row["error_code"]:
            code = row["error_code"] if row else None
            reason = {
                "invalid_response": "返回格式异常，稍后重试",
                "provider_error": "服务返回错误，稍后重试",
                "rate_limited": "限流，稍后重试",
            }.get(code or "", "查询失败，等待重试")
            return Evidence("PanSou", title, scope, 0, reason, False, row["expires_at"] if row else None,
                            queried=not result["cached"] and code != "rate_limited")
        label = "缓存有效" if result["cached"] else "已检索"
        if not row["result_count"]:
            label = "缓存无结果" if result["cached"] else "未找到资源"
        return Evidence("PanSou", title, scope, row["result_count"], label, queried=not result["cached"])

    async def discover(self, job: dict, sub: dict, task: dict, deep: bool) -> list[Evidence]:
        attempt = task["gap_attempts"] or 0
        age = age_days(task, utcnow())
        deep = deep or age >= 3
        titles = subscription_titles(sub)[:8]
        if not titles:
            return []
        # Rotate aliases across attempts, share the result across seasons.
        index = attempt % len(titles)
        title = titles[index]
        facts = []
        if self.pipeline.config.pansouAPIAddress:
            queries = titles[index:] + titles[:index] if deep else [title]
            if deep and (numbers := alternate_numbers(self.conn, task)):
                queries = [*queries[:7], f"{title} {numbers[attempt % len(numbers)]}"]
            for query in queries:
                facts.append(await self.pansou(job, query, sub.get("season") or 0, deep))
                if not facts[-1].complete:
                    break
        # Least recently checked first. A slow or throttled provider cannot
        # consume the whole resources lane on a large installation.
        sources = enabled_sources(self.conn, "torznab")
        available = [s for s in sources if not s["next_run_at"] or s["next_run_at"] <= iso()]
        for src in available[:4]:
            facts.append(await self.fetch(job, src, title))
        for src in sources:
            if src not in available[:4]:
                facts.append(Evidence(src["name"], title, "全剧", 0, "等待重试" if src["error_code"] else "等待轮询",
                                      False, src["next_run_at"]))
        for src in enabled_sources(self.conn, "rss"):
            ok = bool(src["last_success_at"] and not src["error_code"])
            facts.append(Evidence(src["name"], title, "本地订阅索引", 0,
                                  "已检查索引" if ok else "等待同步", ok, src["next_run_at"]))
        days = None if age >= 7 or job["mode"] == "deep" else 365 if deep else 90
        if self.conn.execute("SELECT 1 FROM telegram_channel WHERE enabled=1 LIMIT 1").fetchone():
            async with self.center._telegram_lock:
                history = await search_history(self.center.telegram, title, days=days, budget=2,
                                               checkpoint=lambda: self.center._checkpoint(job["id"]))
            if history.hits:
                self.pipeline.classify_collected_resources()
            if history.enabled:
                status = "已检索" if history.complete else "等待继续检索"
                facts.append(Evidence("Telegram", title, f"近 {days} 天" if days else "全部历史",
                                      history.hits, status, history.complete, history.retry_at))
        return facts

    async def search(self, job: dict) -> None:
        manual = job["source"] == "manual"
        if not manual and not self.automatic():
            return
        meta = json.loads(job["metadata_json"])
        tasks = searchable_tasks(self.conn, meta["taskIds"] or None, due=None if manual else utcnow())
        groups: dict[str, list[dict]] = defaultdict(list)
        for task in tasks:
            groups[task["subscription_id"]].append(task)
        for i, (sid, group) in enumerate(groups.items(), 1):
            self.center._checkpoint(job["id"])
            if i > 2:
                if manual:
                    # Continue the same job without monopolizing the lane.
                    remaining = [t["id"] for batch in list(groups.values())[2:] for t in batch]
                    self.center.store.update_metadata(job["id"], {**meta, "taskIds": remaining})
                    self.center.store.finish(job["id"], "waiting_retry", "下一批订阅等待补搜",
                                             next_run_at=iso(utcnow() + timedelta(seconds=5)))
                    return
                break
            if not manual and not self.automatic():
                break
            sub = self.pipeline.subscription_repo.get(sid)
            if not sub:
                continue
            # Reclassify locally first, including sources collected before a crash.
            self.pipeline.resource_prewarm_queries(sub)
            current = searchable_tasks(self.conn, [t["id"] for t in group])
            try:
                ids = verified_gap_ids(self.conn, self.pipeline.snapshots, current)
            except InventoryUnavailable as exc:
                # Release the lane. Re-read eligibility and inventory when the
                # job resumes, keeping only unfinished manual selections.
                if manual and i > 1:
                    remaining = [t["id"] for batch in list(groups.values())[i - 1:] for t in batch]
                    self.center.store.update_metadata(job["id"], {**meta, "taskIds": remaining})
                transient = exc.reason in {"scan_in_progress", "identity_backfill_pending"}
                delay = timedelta(seconds=30) if transient else timedelta(minutes=15)
                self.center.store.finish(job["id"], "waiting_retry", str(exc),
                                         next_run_at=iso(utcnow() + delay))
                return
            save_round(self.conn, [t for t in current if t["id"] not in ids], [], blocked=True)
            selected = [t for t in current if t["id"] in ids]
            if selected and not manual:
                with write_transaction(self.conn):
                    owned = search_relations(self.conn, [t["id"] for t in selected], active_only=True)
                    selected = [t for t in selected if t["id"] not in owned]
                    save_search_scope(self.conn, job["id"], [t["id"] for t in selected], iso())
            skipped = set(t["id"] for t in group) - {t["id"] for t in selected}
            if manual and skipped:
                with write_transaction(self.conn):
                    record_search_result(self.conn, job["id"], sorted(skipped), _SKIPPED)
            if selected:
                index = (selected[0]["gap_attempts"] or 0) % len(selected)
                facts = await self.discover(job, sub, selected[index], meta["deep"])
                self.center._checkpoint(job["id"])
                outcome = (_UNCONFIGURED if not facts else _PARTIAL if not all(f.complete for f in facts)
                           else CHANNEL_HITS if any(f.hits for f in facts) else _EMPTY)
                with write_transaction(self.conn):
                    save_round(self.conn, selected, facts)
                    record_search_result(self.conn, job["id"], [t["id"] for t in selected], outcome)
            self.center.store.progress(job["id"], "search", f"已检查 {i} 个订阅", i, min(2, len(groups)))
        # A manual job can span multiple leases. Summarize all its saved batches,
        # not just the last two subscriptions. Completion does not imply a match.
        results = {row[0] for row in self.conn.execute(
            "SELECT DISTINCT title FROM job_relation WHERE job_id=? AND relation_type='gap_search'",
            (job["id"],),
        )}
        stage, detail = _search_summary(results)
        self.center.store.finish(job["id"], "succeeded", detail, stage=stage)
