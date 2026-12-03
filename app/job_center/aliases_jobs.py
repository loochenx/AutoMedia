"""AliasJobs: execution over explicit queue and service capabilities."""

from __future__ import annotations
import sqlite3
from typing import Callable, TYPE_CHECKING
from app.db import SubscriptionRepo
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.services.season_alias import SeasonAliasStore
from app.services.tmdb import TMDBClient
from app.episode_store import EpisodeCache
from app.services.episode_eligibility import EpisodeEligibility
from app.services.episode_evidence import ALIAS_POLICY_VERSION, rule_digest
from app.job_center.store import JobStore
if TYPE_CHECKING:
    pass


from dataclasses import dataclass
import asyncio
from typing import Any, Dict, List, Optional, Tuple

from app.services.season_alias import (
    AliasCandidate,
    AliasRuleStore,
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

from .constants import (
    _json,
    logger,
)


@dataclass(frozen=True)
class AliasJobsDependencies:
    checkpoint: Callable[[str], None]
    conn: sqlite3.Connection
    jobs: JobStore
    max_siblings: int
    refresh_awaiting_selection_candidates: Callable[..., int]
    resources: ResourceCatalog
    subscriptions: SubscriptionRepo
    task_store: PipelineStore
    tmdb: TMDBClient | None


class AliasJobs:
    def __init__(self, dependencies: AliasJobsDependencies):
        self.dependencies = dependencies

    def sibling_title(
        self, subscription: Optional[Dict[str, Any]], sibling_tmdb_id: int
    ) -> str:
        """作业标题里那个书名号。名单里查不到就退回 TMDB ID——标题是给人看的，
        为它多打一次 TMDB 不值当。"""

        if not subscription:
            return str(sibling_tmdb_id)
        rows = SiblingStore(self.dependencies.conn).list_for(int(subscription["tmdb_id"]))
        for row in rows:
            if int(row["sibling_tmdb_id"]) == int(sibling_tmdb_id):
                return str(row["title"] or sibling_tmdb_id)
        return str(sibling_tmdb_id)

    async def discover_tmdb_siblings(
        self, job: Dict[str, Any], subscription: Dict[str, Any], tmdb_id: int
    ) -> int:
        """按订阅的名字搜 TMDB，把同一部剧的其它条目记进名单。

        TMDB 的目录本身就把这些国漫拆成了好几条，而发布组的帖子里从来不写这些号。
        搜出来的先一律 ``blocked``——发现一个兄弟不等于授权它往订阅里塞集号，
        放行是人在订阅详情页的「更多 → 剧集映射」里点的。

        搜不到换了主名的那种（《斩神 第2季》之于《斩神之凡尘神域》）也不奇怪：
        订阅的 ``aliases`` 里加个短名重探，或者在界面上直接粘 TMDB ID。
        """

        tmdb = self.dependencies.tmdb
        if not tmdb:
            return 0
        # 分类那一头判「这条资源是不是在说兄弟」用的就是这几个名字，搜的口径
        # 必须和它一致，否则名单里的东西拦不住真正会被吸进来的标题。
        titles = self.dependencies.resources._subscription_titles(subscription)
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
            SiblingStore(self.dependencies.conn).upsert_many(tmdb_id, list(seen.values()))
        await self.fill_sibling_seasons(job, tmdb_id)
        self.dependencies.jobs.progress(
            job["id"], "tmdb", f"同族条目 {len(seen)} 条", 0, len(seen) or 1,
        )
        return len(seen)

    async def fill_sibling_seasons(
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

        tmdb = self.dependencies.tmdb
        if not tmdb:
            return
        store = SiblingStore(self.dependencies.conn)
        pending = [
            row for row in store.list_for(tmdb_id) if not row.get("seasons_json")
        ][: self.dependencies.max_siblings]
        for row in pending:
            self.dependencies.checkpoint(job["id"])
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

    async def sibling_candidates(
        self, job: Dict[str, Any], tmdb_id: int, air_dates: Dict[Tuple[int, int], str]
    ) -> List[AliasCandidate]:
        """同族条目的播出日期，对撞成「发布组集号 → 本号坐标」的候选。

        只挑得出来的那几条（见 :meth:`SiblingStore.date_sources`）——搜回来的名单
        里大半是「素手遮天」这种撞名的别的剧，当黑名单有用，当日期表是噪音。
        挑中的和它是不是 ``blocked`` 无关：「默认不绑」管的是资源标题，和这里拿
        日期算偏移是两件事。
        """

        tmdb = self.dependencies.tmdb
        if not tmdb or not air_dates:
            return []
        rows = SiblingStore(self.dependencies.conn).date_sources(tmdb_id, self.dependencies.max_siblings)
        candidates: List[AliasCandidate] = []
        for index, row in enumerate(rows, 1):
            self.dependencies.checkpoint(job["id"])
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
            self.dependencies.jobs.progress(
                job["id"], "tmdb", f"已读同族条目《{row['title']}》", index, len(rows),
            )
            await asyncio.sleep(0)
        return candidates

    def alias_took_effect(self, subscription: Dict[str, Any]) -> Tuple[int, int]:
        """对照刚生效（或刚被新证据撤回），资源库和等资源的任务当轮就跟上。

        从前这个作业只写判定、不碰 ``applied_at``，所以什么都不用做。现在判得死的
        当场生效，覆盖跟着变，那批任务等的就是这一下——没有理由让人再干等一个调度
        周期。

        ``season`` 传 ``None``：对照里那个季号是**资源方**写的，和
        ``pipeline_task.season``（TMDB 坐标）不是一套编号，拿它去过滤一条都唤不醒。
        WHERE 只认 ``waiting_resource``，``failed`` 的任务一条不动。
        """

        self.dependencies.resources.classify_subscription_work(subscription)
        woken = self.dependencies.task_store.wake_waiting_resources(
            int(subscription["tmdb_id"]), "tv",
        )
        refreshed = self.dependencies.refresh_awaiting_selection_candidates(subscription)
        return woken, refreshed

    async def season_alias_probe(self, job: Dict[str, Any]) -> None:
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

        tmdb = self.dependencies.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        subscription_id = str(_json(job["metadata_json"]).get("subscriptionId") or "")
        subscription = next(
            (
                item for item in self.dependencies.subscriptions.fetch_all(True)
                if item["id"] == subscription_id
            ),
            None,
        )
        if not subscription or str(subscription.get("kind") or "tv") != "tv":
            self.dependencies.jobs.finish(job["id"], "succeeded", "订阅不存在或不是剧集，未做对照")
            return
        tmdb_id = int(subscription["tmdb_id"])
        sibling_tmdb_id = int(_json(job["metadata_json"]).get("siblingTmdbId") or 0)
        if sibling_tmdb_id:
            await self.map_from_sibling(job, subscription, tmdb_id, sibling_tmdb_id)
            return
        aliases = SeasonAliasStore(self.dependencies.conn)
        # 人点的「重新探测」只让着人的决定：机器自己生效过的季号照样重判，新证据
        # 推翻了它就跟着改或撤回——让着它，判错的那条就再也没有出口。分类循环排
        # 的自动探测只补还没对上的季号：它一天一轮，不该每轮都把判死的结论再掀开。
        manual = str(job.get("source") or "") == "manual"
        evidence: Dict[int, List[Dict[str, Any]]] = {}

        def digest(season: int) -> str:
            if season not in evidence:
                evidence[season] = self.dependencies.resources.alias_evidence(subscription, season)
            return rule_digest(self.dependencies.conn, tmdb_id, evidence[season])

        def settled() -> set:
            return {
                int(row["publisher_season"]) for row in aliases.list_for(tmdb_id)
                if row["applied_by"] == "user" or row["state"] == "rejected"
                or (not manual and _json(row.get("evidence_json")).get("policyVersion") == ALIAS_POLICY_VERSION
                    and _json(row.get("evidence_json")).get("inputDigest") == digest(int(row["publisher_season"])))
            }

        # 同族名单在没有季号错位的剧上也要建——它同时是「已知兄弟」的黑名单，
        # 分类那一头等着用，所以放在下面的早退之前。
        found = await self.discover_tmdb_siblings(job, subscription, tmdb_id)
        reach = self.dependencies.resources.declared_season_reach(subscription)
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
        needing = sorted({
            season for season in reach
            if (season > 1 and season not in tmdb_seasons)
            or (
                length_by_season.get(season)
                and reach[season] > length_by_season[season]
            )
        } | {int(row["publisher_season"]) for row in aliases.list_for(tmdb_id)
             if row["state"] == "active" and row["applied_by"] != "user"})
        # 自动探测只看还没人处理、也还没对上的季号；人点的重新探测连本订阅剧集组
        # 管到的季号一起过一遍——换了组、或者人映射过的同族条目落点和剧集组一致，
        # 都要在这一轮理顺，护栏交给 ``record``。
        if not (needing if manual else [s for s in needing if s not in settled()]):
            self.dependencies.jobs.finish(
                job["id"], "succeeded",
                f"发现 {found} 个同族条目，资源里的季号不需要对照" if found
                else "资源里的季号不需要对照",
            )
            return
        self.dependencies.jobs.progress(
            job["id"], "tmdb", f"{len(needing)} 个资源季号待对照", 0, len(needing),
        )
        groups: List[Dict[str, Any]] = []
        for record in await tmdb.episode_groups(tmdb_id):
            if record["groupCount"] <= 0:
                continue
            groups.append({**record, "segments": await tmdb.episode_group(record["id"])})
        groups = usable_groups(groups)
        rules = AliasRuleStore(self.dependencies.conn)
        rules.save_groups(tmdb_id, groups)
        air_dates: Dict[Tuple[int, int], str] = {}
        for season in sorted(tmdb_seasons or {1}):
            episodes = await tmdb.season_episodes(tmdb_id, season)
            EpisodeCache(self.dependencies.conn).replace_tmdb_episodes(tmdb_id, episodes)
            for episode in episodes:
                if episode.get("air_date"):
                    air_dates[(int(episode["season"]), int(episode["episode"]))] = str(
                        episode["air_date"]
                    )
        EpisodeEligibility(self.dependencies.conn).reconcile(subscription["id"])
        evidence = {
            season: self.dependencies.resources.alias_evidence(subscription, season)
            for season in needing
        }
        group, reason, chosen_by = self.alias_group(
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
            self.dependencies.checkpoint(job["id"])
            # 剧集组管得到的季号不再交给后备去判，哪怕 ``record`` 让着人的决定没写：
            # 人否决过、或映射到了落点不同的同族条目，那就是人的答案。
            scored = score_candidates([candidate], evidence[season], air_dates)
            if chosen_by != "user":
                qualified = decide(scored)
                if not qualified or qualified["state"] != "active":
                    continue
            covered.add(season)
            rows = aliases.record(tmdb_id, season, {
                "inputDigest": digest(season),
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
            await self.sibling_candidates(job, tmdb_id, air_dates) if targets else []
        )
        decided = 0
        for index, season in enumerate(targets, 1):
            self.dependencies.checkpoint(job["id"])
            decision = decide(
                score_candidates(
                    candidate_offsets([], season, season_lengths, siblings),
                    evidence[season], air_dates,
                )
            )
            if decision:
                decision["inputDigest"] = digest(season)
                rows = aliases.record(tmdb_id, season, decision, source="pattern")
                decided += int(bool(rows) and all(row["state"] == "active" for row in rows))
            else:
                aliases.release(tmdb_id, season)
            self.dependencies.jobs.progress(
                job["id"], "tmdb", f"已对照资源第 {season} 季", index, len(targets),
            )
            await asyncio.sleep(0)
        # 生效的季号变了才重新分类：这一轮可能一条都没判死，也可能把上一轮自动生效
        # 的行按新证据撤了回来——两种都要让资源库跟着重算。
        woken = 0
        if aliases.applied_map(tmdb_id) != before:
            woken, _ = self.alias_took_effect(subscription)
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
        self.dependencies.jobs.finish(
            job["id"], "succeeded",
            "；".join(parts) + (f"；唤醒了 {woken} 个等资源的任务" if woken else ""),
        )

    def alias_group(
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

    async def all_episodes(self, tmdb_id: int) -> List[Dict[str, Any]]:
        """一个 TMDB 条目的全部剧集。季号从 ``media_details`` 来，别硬猜。

        没有 ``seasons`` 的条目退回 ``[1]``——TMDB 上偶尔有只建了主条目没建季的
        记录，第 1 季照样拉得出来。
        """

        tmdb = self.dependencies.tmdb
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

    async def map_from_sibling(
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

        tmdb = self.dependencies.tmdb
        if not tmdb:
            raise RuntimeError("请先在配置中心填写 TMDB API Key")
        title = self.sibling_title(subscription, sibling_tmdb_id)
        self.dependencies.jobs.progress(job["id"], "tmdb", f"正在读《{title}》的播出日期", 0, 3)
        own_episodes = await self.all_episodes(tmdb_id)
        air_dates: Dict[Tuple[int, int], str] = {
            (int(row["season"]), int(row["episode"])): str(row["air_date"])
            for row in own_episodes if row.get("air_date")
        }
        sibling_episodes = await self.all_episodes(sibling_tmdb_id)
        self.dependencies.jobs.progress(job["id"], "tmdb", "正在按播出日期对撞编号", 1, 3)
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
            self.dependencies.jobs.finish(
                job["id"], "succeeded",
                f"《{title}》的播出日期和本订阅对不上，没能算出映射" if not pairs
                else f"《{title}》的编号和本订阅本来就一致，无需映射",
            )
            return
        aliases = SeasonAliasStore(self.dependencies.conn)
        recorded = same = 0
        for index, (season, candidate) in enumerate(usable, 1):
            self.dependencies.checkpoint(job["id"])
            evidence = self.dependencies.resources.alias_evidence(subscription, season)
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
            self.dependencies.jobs.progress(
                job["id"], "tmdb", f"已映射资源第 {season} 季", index, len(usable),
            )
            await asyncio.sleep(0)
        skipped = len(usable) - recorded - same
        woken = 0
        if recorded:
            woken, _ = self.alias_took_effect(subscription)
        self.dependencies.jobs.finish(
            job["id"], "succeeded",
            f"已按《{title}》的编号翻译资源库，{recorded} 个季号的映射已生效"
            + (f"，唤醒了 {woken} 个等资源的任务" if woken else "")
            + (f"；{same} 个季号与本订阅的别名一致" if same else "")
            + (f"；另有 {skipped} 个季号你在别的条目上处理过，未覆盖" if skipped else ""),
        )
