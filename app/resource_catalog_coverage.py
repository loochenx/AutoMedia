from __future__ import annotations
from dataclasses import dataclass
from typing import Callable
import json
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.domain import (
    normalize_title,
    observed_coverage_json,
    origin_works,
)
from app.services.season_alias import SeasonAliasStore, SiblingStore, translate_groups
from app.pipeline_store import iso
from app.services.resource_coverage import ResourceCoverage
from app.services.resource_labels import (
    evidence_label as evidence_label,
)


@dataclass(frozen=True)
class ResourceCatalogCoverageDependencies:
    _origin_coverage_groups: Callable[..., Dict[str, List[Dict[str, Any]]]]


class ResourceCatalogCoverage:
    def __init__(
        self,
        conn: sqlite3.Connection,
        dependencies: ResourceCatalogCoverageDependencies,
        coverage: ResourceCoverage | None = None,
    ):
        self.conn = conn
        self.dependencies = dependencies
        self.coverage = coverage if coverage is not None else ResourceCoverage(conn)

    def ensure_media_for_subscription(self, subscription: Dict[str, Any]) -> Dict[str, Any]:
        """Register a canonical TMDB media record from an existing subscription.

        This does not make any external request.  The subscription was created
        from TMDB already, so it is the safest local source for a canonical
        identity that can be used to classify collected resources.
        """

        tmdb_id = int(subscription.get("tmdb_id") or subscription.get("tmdbId") or 0)
        media_kind = str(subscription.get("kind") or "tv")
        if not tmdb_id or media_kind not in {"movie", "tv"}:
            raise ValueError("订阅缺少可用的 TMDB 媒体身份")
        now = iso()
        existing = self.conn.execute(
            "SELECT id FROM catalog_media WHERE tmdb_id = ? AND media_kind = ?",
            (tmdb_id, media_kind),
        ).fetchone()
        media_id = existing["id"] if existing else str(uuid.uuid4())
        title = str(subscription.get("title") or "").strip()
        if not title:
            raise ValueError("订阅缺少媒体标题")
        with self.conn:
            self.conn.execute(
                """INSERT INTO catalog_media
                   (id, tmdb_id, media_kind, title, original_title,
                    normalized_title, release_date, first_air_date, poster_path,
                    source, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'subscription', ?, ?)
                   ON CONFLICT(tmdb_id, media_kind) DO UPDATE SET
                     title=excluded.title,
                     original_title=COALESCE(excluded.original_title, catalog_media.original_title),
                     normalized_title=excluded.normalized_title,
                     release_date=COALESCE(excluded.release_date, catalog_media.release_date),
                     first_air_date=COALESCE(excluded.first_air_date, catalog_media.first_air_date),
                     poster_path=COALESCE(excluded.poster_path, catalog_media.poster_path),
                     updated_at=excluded.updated_at""",
                (
                    media_id,
                    tmdb_id,
                    media_kind,
                    title,
                    subscription.get("original_title") or subscription.get("originalTitle"),
                    normalize_title(title),
                    subscription.get("release_date") or subscription.get("releaseDate"),
                    subscription.get("first_air_date") or subscription.get("firstAirDate"),
                    subscription.get("poster_path") or subscription.get("posterPath"),
                    now,
                    now,
                ),
            )
        return self.media_by_tmdb(tmdb_id, media_kind)

    def media_by_tmdb(self, tmdb_id: int, media_kind: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM catalog_media WHERE tmdb_id = ? AND media_kind = ?",
            (int(tmdb_id), media_kind),
        ).fetchone()
        if not row:
            raise KeyError(f"tmdb:{tmdb_id}:{media_kind}")
        return dict(row)

    def declared_seasons(self, subscription: Dict[str, Any]) -> Dict[int, int]:
        """这部剧的资源都声称自己是第几季，各有几份。

        判两套编号并存的两个特征之一：TMDB 只有一季而资源写着 S02、S03。另一个
        看的是集号，在 ``declared_season_reach``。
        """

        counted: Dict[int, int] = {}
        for row in self._alias_sources(subscription):
            counted[row["season"]] = counted.get(row["season"], 0) + 1
        return counted

    def declared_season_reach(self, subscription: Dict[str, Any]) -> Dict[int, int]:
        """这部剧的资源在每个发布组季号下，集号最远排到了第几集。

        「资源写着 S01E107、而 TMDB 第 1 季只有 15 集」也是两套编号并存的特征：
        发布组把整部剧当第一季，集号一路连续排下去。这个数就是用来发现它的。
        """

        reach: Dict[int, int] = {}
        for row in self._alias_sources(subscription):
            season = int(row["season"])
            top = max(row["episodes"])
            if top > reach.get(season, 0):
                reach[season] = top
        return reach

    def tmdb_season_lengths(self, tmdb_id: int) -> Dict[int, int]:
        """TMDB 各季有多少集，从本地集表读——这里绝不能打 TMDB。"""

        rows = self.conn.execute(
            """SELECT season, MAX(episode) AS reach FROM tmdb_episode_cache
                WHERE tmdb_id = ? GROUP BY season""",
            (int(tmdb_id),),
        ).fetchall()
        return {int(row["season"]): int(row["reach"] or 0) for row in rows}

    def unmapped_publisher_seasons(self, subscription: Dict[str, Any]) -> List[int]:
        """看着像两套编号、而这部剧还没有任何对照记录的那些发布组季号。

        两个特征各管一种写法：**季号超出 TMDB 的季数**（发布组按篇章分季），
        **集号超出 TMDB 该季的长度**（发布组把整部剧当第一季连续排号）。

        只是一个本地信号：``classify_for_subscription`` 在分类循环里跑，一次要
        过几百条资源，绝不能在里面打 TMDB。真正的判定由 ``season_alias_probe``
        作业做，这里只负责说「有东西要查」。
        """

        reach = self.declared_season_reach(subscription)
        if not reach:
            return []
        tmdb_id = int(subscription.get("tmdb_id") or 0)
        known = {
            int(row["publisher_season"])
            for row in self.conn.execute(
                "SELECT publisher_season FROM season_alias WHERE tmdb_id = ?",
                (tmdb_id,),
            ).fetchall()
        }
        lengths = self.tmdb_season_lengths(tmdb_id)
        targets = []
        for season, top in reach.items():
            if season in known:
                continue
            length = lengths.get(season)
            if season > 1 and length is None:
                targets.append(season)
            elif length and top > length:
                targets.append(season)
        return sorted(targets)

    def pending_publisher_seasons(self, subscription: Dict[str, Any]) -> List[int]:
        """资源声称、而本订阅**翻不动**的发布组季号。

        和 ``unmapped_publisher_seasons`` 只差一处，但差得要紧：那个看「这一季有
        没有 ``season_alias`` 行」，因为它的活是给探测作业排队——行一没就该被重新
        排上，口径不能动。这个看「翻不翻得动」，因为它的活是请人来点一下：翻译走
        的是 ``applied_map``，**算出来了没应用的对照一条都翻不动**。

        《沧元图》就卡在这两个口径的缝里：2 条对照算出来摆在那儿等人点，旧口径把
        它判成「已知，没问题」，而它第 2、3 季的资源一条都用不了。

        看着像两套编号的特征照抄旧的两个：**季号超出 TMDB 的季数**（发布组按篇章
        分季）、**集号超出 TMDB 该季的长度**（发布组把整部剧当第一季连续排号）。
        纯本地 SQL，绝不打 TMDB。
        """

        reach = self.declared_season_reach(subscription)
        if not reach:
            return []
        tmdb_id = int(subscription.get("tmdb_id") or 0)
        applied = set(SeasonAliasStore(self.conn).applied_map(tmdb_id, "tv"))
        lengths = self.tmdb_season_lengths(tmdb_id)
        targets = []
        for season, top in reach.items():
            if season in applied:
                continue
            length = lengths.get(season)
            if season > 1 and length is None:
                targets.append(season)
            elif length and top > length:
                targets.append(season)
        return sorted(targets)

    def pending_season_resource_count(
        self, subscription: Dict[str, Any], seasons: Sequence[int]
    ) -> int:
        """这几个还没对上的季号底下，一共压着多少条资源。

        口径必须和 ``pending_publisher_seasons`` 同源——两处都数 ``_alias_sources``
        认下的那些行，否则会出现「这里说有 10 条、那里说一条没有」。
        """

        wanted = {int(value) for value in seasons}
        if not wanted:
            return 0
        return len(
            {
                row["origin_id"]
                for row in self._alias_sources(subscription)
                if int(row["season"]) in wanted
            }
        )

    def alias_evidence(
        self, subscription: Dict[str, Any], publisher_season: int
    ) -> List[Dict[str, Any]]:
        """声称自己是发布组第 N 季、并且带着发布日期和集号的资源。

        日期对齐要的就是这几条：把最大的那个集号按候选偏移翻成 TMDB 集号，
        看播出日期和发布日期差几天。
        """

        return [
            row
            for row in self._alias_sources(subscription)
            if row["season"] == int(publisher_season) and row["published_at"]
        ]

    def _alias_sources(self, subscription: Dict[str, Any]) -> List[Dict[str, Any]]:
        """这部剧的资源各自声称的季集，口径与 ``classify_for_subscription`` 一致。

        混合包只取写着这部剧名字的那几段——整串的 ``structured_season`` 是首段
        那一份，拿它当证据就是拿别人的季号替这部剧作证。
        """

        titles = self._subscription_titles(subscription)
        patterns = [f"%{normalize_title(title)}%" for title in titles if normalize_title(title)]
        if not patterns:
            return []
        title_clause = " OR ".join("item.normalized_title LIKE ?" for _ in patterns)
        rows = self.conn.execute(
            f"""SELECT origin.id AS origin_id, origin.title, origin.work_title,
                       origin.structured_title, origin.structured_season,
                       origin.structured_episodes_json, origin.structured_works_json,
                       origin.published_at
                  FROM resource_item item
                  JOIN resource_origin origin ON origin.resource_id = item.id
                 WHERE item.permanent_state IS NULL AND origin.enabled = 1
                   AND origin.structured_kind = 'tv'
                   AND ({title_clause})
                 ORDER BY origin.published_at DESC LIMIT 500""",
            patterns,
        ).fetchall()
        # 同族条目的资源不能替订阅作证：《完美世界合集篇》是重剪版，它的发布
        # 日期和正片的播出日期差着十万八千里，混进来直接把日期评分带偏。
        blocking = SiblingStore(self.conn).blocking_titles(int(subscription["tmdb_id"]))
        kept = []
        for row in rows:
            source = dict(row)
            works = origin_works(source.get("structured_works_json"))
            if works:
                segments = [
                    work
                    for work in works
                    if self._title_matches(work["title"], titles)
                    and not self._sibling_blocked(work["title"], titles, blocking)
                ]
                if not segments:
                    continue
                groups = [group for work in segments for group in work["coverage"]]
            else:
                # 只认解析出来的作品名。``origin.title`` 是整条 TG 原文，简介里
                # 随口一句「创造完美世界的宏伟愿景」就足以让《人生复本》替
                # 《完美世界》的季号作证——证据要喂给一条自动判定，宁可漏也
                # 不能错。
                searchable = " ".join(
                    value
                    for value in (
                        source.get("structured_title"),
                        source.get("work_title"),
                    )
                    if value
                )
                if not self._title_matches(searchable, titles):
                    continue
                if self._sibling_blocked(searchable, titles, blocking):
                    continue
                try:
                    legacy = [
                        int(value)
                        for value in json.loads(source.get("structured_episodes_json") or "[]")
                        if int(value) > 0
                    ]
                except (TypeError, ValueError, json.JSONDecodeError):
                    legacy = []
                groups = [
                    {
                        "season": int(source.get("structured_season") or 0),
                        "episodes": legacy,
                    }
                ]
            for group in groups:
                season = int(group.get("season") or 0)
                episodes = sorted(
                    {int(value) for value in group.get("episodes") or [] if int(value) > 0}
                )
                if season <= 0 or not episodes:
                    continue
                kept.append(
                    {
                        "origin_id": source["origin_id"],
                        "title": evidence_label(source["title"]),
                        "published_at": source["published_at"],
                        "season": season,
                        "episodes": episodes,
                    }
                )
        return kept

    def classify_for_subscription(self, subscription: Dict[str, Any]) -> int:
        """Bind only locally collected, high-confidence resources to a subscription.

        The matcher is intentionally strict: title must match a subscription
        title/alias, TV resources must declare the selected season, and a
        resource without observable episode/season-pack coverage stays
        unresolved.  This is what prevents different shows from sharing a
        generic PanSou result.
        """

        media = self.ensure_media_for_subscription(subscription)
        media_kind = media["media_kind"]
        target_season = int(subscription.get("season") or 0)
        titles = self._subscription_titles(subscription)
        if not titles:
            return 0
        patterns = [f"%{normalize_title(title)}%" for title in titles if normalize_title(title)]
        if not patterns:
            return 0
        title_clause = " OR ".join("item.normalized_title LIKE ?" for _ in patterns)
        rows = self.conn.execute(
            f"""SELECT item.id AS resource_id, item.permanent_state,
                       origin.id AS origin_id, origin.title, origin.work_title,
                       origin.structured_kind, origin.structured_title,
                       origin.structured_year, origin.structured_season,
                       origin.structured_episodes_json, origin.structured_works_json,
                       origin.coverage_kind, origin.structure_confidence
                FROM resource_item item
                JOIN resource_origin origin ON origin.resource_id = item.id
                WHERE item.permanent_state IS NULL AND origin.enabled = 1
                  AND ({title_clause})
                ORDER BY origin.structure_confidence DESC, origin.trust_score DESC,
                         origin.last_seen_at DESC LIMIT 500""",
            patterns,
        ).fetchall()
        coverage_by_origin = self.dependencies._origin_coverage_groups(
            [str(row["origin_id"]) for row in rows]
        )
        # 发布组的季号和 TMDB 的不是一套编号。已经被人应用过的对照在这里生效：
        # 资源写着 S03E01，翻成 TMDB 的 S01E107 再往下比，订阅要的那一集才找得到
        # 源。没有对照就原样放行——翻译不了就保持现状。
        aliases = (
            SeasonAliasStore(self.conn).applied_map(
                int(media["tmdb_id"]),
                media_kind,
            )
            if media_kind == "tv"
            else {}
        )
        # 已知兄弟默认不绑。TMDB 把一部剧拆成好几条，而 ``_title_matches`` 是
        # 子串匹配——「完美世界合集篇」今天会被吸到《完美世界》名下，把重剪版
        # 的集号记成正片的。名单一次读出来，别在循环里查库。
        blocking = SiblingStore(self.conn).blocking_titles(int(media["tmdb_id"]))
        bound = 0
        for row in rows:
            source = dict(row)
            # 一个分享装两部剧时，标题里每一段各说各的作品和集号。整串一起比对
            # 就等于说「标题里提到了沧元图」——灵笼的第 9 集也因此算进了沧元图
            # 的覆盖。多作品资源改成逐段比，只认写着自己名字的那几段。
            works = origin_works(source.get("structured_works_json"))
            sibling: Optional[Dict[str, Any]] = None
            if works:
                segments: Optional[List[Dict[str, Any]]] = []
                for work in works:
                    if not self._title_matches(work["title"], titles):
                        continue
                    hit = self._sibling_blocked(work["title"], titles, blocking)
                    if hit:
                        sibling = sibling or hit
                        continue
                    assert segments is not None
                    segments.append(work)
            else:
                segments = None
            if segments is not None:
                if not segments:
                    self._note_sibling_skip(str(source["resource_id"]), sibling)
                    continue
            else:
                # 只认解析出来的作品名，口径和 ``_alias_sources`` 一致。
                # ``origin.title`` 是整条 TG 原文，最长 512 字，简介里随口一句
                # 「执着地追逐着创造完美世界的宏伟愿景」就足以让《人生复本》被
                # 绑到《完美世界》名下——生产库里真的绑上了。
                searchable = " ".join(
                    value
                    for value in (
                        source.get("structured_title"),
                        source.get("work_title"),
                    )
                    if value
                )
                if not self._title_matches(searchable, titles):
                    continue
                sibling = self._sibling_blocked(searchable, titles, blocking)
                if sibling:
                    self._note_sibling_skip(str(source["resource_id"]), sibling)
                    continue
            structured_kind = source.get("structured_kind")
            if media_kind == "movie":
                if structured_kind == "tv":
                    continue
                coverage = [(0, 0, "movie")]
            else:
                if segments is not None:
                    # 同一个作品名可能出现在不止一段里（``work_title`` 会被接在
                    # 标题后面一起解析），这几段的覆盖并起来才是这部作品在这个包
                    # 里拿到的集。覆盖表存的是整串合并后的那一份，不能读。
                    groups = [group for work in segments for group in work["coverage"]]
                else:
                    groups = coverage_by_origin.get(str(source["origin_id"]), [])
                    if not groups:
                        season = int(source.get("structured_season") or 0)
                        try:
                            legacy_episodes = [
                                int(value)
                                for value in json.loads(
                                    source.get("structured_episodes_json") or "[]"
                                )
                                if int(value) > 0
                            ]
                        except (TypeError, ValueError, json.JSONDecodeError):
                            legacy_episodes = []
                        if season:
                            groups = [
                                {
                                    "season": season,
                                    "episodes": legacy_episodes,
                                    "coverageKind": source.get("coverage_kind") or "episode",
                                }
                            ]
                groups = translate_groups(groups, aliases)
                selected_groups = [
                    group
                    for group in groups
                    if not target_season or int(group["season"]) == target_season
                ]
                if not selected_groups:
                    continue
                coverage = []
                for group in selected_groups:
                    season = int(group["season"])
                    episodes = [int(value) for value in group.get("episodes") or []]
                    kind = str(group.get("coverageKind") or "episode")
                    if episodes:
                        coverage.extend((season, episode, kind) for episode in episodes)
                    elif kind in {"season_pack", "season"}:
                        coverage.append((season, 0, kind))
                if not coverage:
                    continue
            confidence = min(100, max(90, int(source.get("structure_confidence") or 0)))
            self._upsert_binding(
                source["resource_id"],
                media["id"],
                "auto",
                confidence,
                "subscription_match",
                {
                    "originId": source["origin_id"],
                    "matchedTitles": titles,
                    "structuredTitle": source.get("structured_title"),
                    "structuredSeason": source.get("structured_season"),
                    **(
                        {"matchedWorks": [work["title"] for work in segments]}
                        if segments is not None
                        else {}
                    ),
                    **(
                        {
                            "aliasedSeasons": sorted(
                                {
                                    int(group["aliasedFrom"])
                                    for group in selected_groups
                                    if group.get("aliasedFrom")
                                }
                            )
                        }
                        if media_kind != "movie"
                        and any(group.get("aliasedFrom") for group in selected_groups)
                        else {}
                    ),
                },
                coverage,
            )
            bound += 1
        return bound

    def bind_resource_to_media(
        self,
        resource_id: str,
        *,
        tmdb_id: int,
        media_kind: str,
        title: str,
        original_title: Optional[str] = None,
        release_date: Optional[str] = None,
        first_air_date: Optional[str] = None,
        season: Optional[int] = None,
        episodes: Optional[Sequence[int]] = None,
        coverage_kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Confirm a resource against a canonical media chosen by an admin."""

        if media_kind not in {"movie", "tv"}:
            raise ValueError("媒体类型仅支持 movie 或 tv")
        if not self.conn.execute(
            "SELECT 1 FROM resource_item WHERE id = ?", (resource_id,)
        ).fetchone():
            raise KeyError(resource_id)
        subscription = {
            "tmdb_id": int(tmdb_id),
            "kind": media_kind,
            "title": title,
            "original_title": original_title,
            "release_date": release_date,
            "first_air_date": first_air_date,
        }
        media = self.ensure_media_for_subscription(subscription)
        if media_kind == "movie":
            coverage = [(0, 0, "movie")]
        else:
            current = self.conn.execute(
                """SELECT structured_season, structured_episodes_json, coverage_kind
                   FROM resource_origin WHERE resource_id = ?
                   ORDER BY structure_confidence DESC, trust_score DESC LIMIT 1""",
                (resource_id,),
            ).fetchone()
            resolved_season = int(season or (current["structured_season"] if current else 0) or 0)
            if not resolved_season:
                raise ValueError("剧集资源必须指定季度")
            raw_episodes = list(episodes or [])
            if not raw_episodes and current:
                try:
                    raw_episodes = json.loads(current["structured_episodes_json"] or "[]")
                except (TypeError, ValueError, json.JSONDecodeError):
                    raw_episodes = []
            numeric = sorted({int(item) for item in raw_episodes if int(item) > 0})
            kind = coverage_kind or (
                current["coverage_kind"]
                if current and current["coverage_kind"] == "season_pack"
                else (
                    "episode"
                    if numeric
                    else (current["coverage_kind"] if current else "season_pack")
                )
            )
            if kind == "episode" and not numeric:
                raise ValueError("逐集资源必须至少包含一集")
            if kind not in {"episode", "season_pack", "season"}:
                raise ValueError("不支持的覆盖范围")
            coverage = (
                [(resolved_season, episode, kind) for episode in numeric]
                if numeric
                else [(resolved_season, 0, kind)]
            )
        binding = self._upsert_binding(
            resource_id,
            media["id"],
            "confirmed",
            100,
            "manual",
            {"manual": True},
            coverage,
        )
        return {"binding": self._binding_public(binding), "media": self._media_public(media)}

    def record_observed_season(
        self,
        share_hash: str,
        observed: Dict[int, Sequence[int]],
        detail: str,
        *,
        source: str = "transfer_files",
    ) -> bool:
        """把「包里实际是第几季」写回资源库，覆盖从标题读来的那个季号。

        标题不写季号时解析会兜底记成第 1 季（``parse_resource_structure`` 的
        「更新至 N 集」分支），发布组按自己的编号切包时这个兜底就是错的：一份
        S03E01–E16 被记成 S01E01–E16，第 1 季的订阅照样选中它，转存 8.5 GB 回来
        一集也对不上，16 个任务一起 ``file_not_matched``。

        文件名是比标题硬得多的证据——那是包自己写的名字。所以这里以它为准，
        先存进 ``observed_coverage_json``，再由
        ``_apply_observed_coverage_locked`` 压到解析结果上。

        ``source`` 说的是这个名字什么时候读到的：``transfer_files`` 是转存完
        才看见，代价是一次白转存和一个没人认领的文件；``share_names`` 是转存
        **前**读分享根目录就看见了，一个字节都没花。同一条证据，早看见一步，
        省的就是那 8.5 GB。

        binding 本身不动。资源确实是这部剧，错的只是季号；把 binding 标成人工
        确认才是在谎报来源。
        """

        with self.conn:
            return self._record_observed_season_locked(
                share_hash,
                observed,
                detail,
                source=source,
            )

    def _record_observed_season_locked(
        self,
        share_hash: str,
        observed: Dict[int, Sequence[int]],
        detail: str,
        *,
        source: str = "transfer_files",
    ) -> bool:
        """``record_observed_season`` 的正文，自己不开事务。

        迁移的事务由 ``Database.run_migrations`` 持有（``apply()`` 里不能再写
        ``with conn``），存量更正要走的是这一个入口。
        """

        groups: Dict[int, Sequence[int]] = {
            int(season): sorted({int(value) for value in episodes if int(value) > 0})
            for season, episodes in observed.items()
            if int(season) > 0
        }
        if not groups:
            return False
        item = self.conn.execute(
            "SELECT id FROM resource_item WHERE share_hash = ?", (share_hash,)
        ).fetchone()
        if not item:
            return False
        resource_id = str(item["id"])
        now = iso()
        self.conn.execute(
            """UPDATE resource_origin
                  SET observed_coverage_json = ?, observed_at = ?, observed_source = ?
                WHERE resource_id = ?""",
            (observed_coverage_json(groups), now, source, resource_id),
        )
        if not self.coverage.apply_observed(resource_id):
            return False
        # 同一份包每失败一条任务就报一次，16 条任务写 16 行一模一样的话，重来一轮
        # 再写 16 行。生产库里已经攒了 32 行同样的话。同一句记一次就够了。
        seen = self.conn.execute(
            """SELECT 1 FROM resource_classification_event
                WHERE resource_id = ? AND kind = 'auto' AND detail = ? LIMIT 1""",
            (resource_id, detail),
        ).fetchone()
        if not seen:
            binding = self.conn.execute(
                "SELECT id FROM resource_media_binding WHERE resource_id = ? LIMIT 1",
                (resource_id,),
            ).fetchone()
            self.conn.execute(
                """INSERT INTO resource_classification_event
                   (id, resource_id, binding_id, kind, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()),
                    resource_id,
                    str(binding["id"]) if binding else None,
                    "auto",
                    detail,
                    now,
                ),
            )
        self._refresh_structured_profile_locked(resource_id)
        return True

    @staticmethod
    def _subscription_titles(subscription: Dict[str, Any]) -> List[str]:
        values = [
            subscription.get("title"),
            subscription.get("original_title") or subscription.get("originalTitle"),
        ]
        values.extend(str(subscription.get("aliases") or "").replace("，", ",").split(","))
        return list(
            dict.fromkeys(str(value).strip() for value in values if str(value or "").strip())
        )

    @staticmethod
    def _title_matches(value: str, titles: Sequence[str]) -> bool:
        normalized = normalize_title(value)
        return any(
            normalize_title(title) and normalize_title(title) in normalized for title in titles
        )

    def _note_sibling_skip(self, resource_id: str, sibling: Optional[Dict[str, Any]]) -> None:
        """记一句「这条没绑，因为它说的是那个兄弟」，界面上看得见。

        同一条资源每次对账都会重新走一遍这里，所以按 ``detail`` 去重——
        等资源的任务曾经因为这种复读把 ``pipeline_event`` 撑到 99.5% 全是废话。
        """

        if not sibling:
            return
        detail = (
            f"标题指向同族条目《{sibling['title']}》({sibling['tmdbId']})，未绑定；"
            f"要归入本订阅请在订阅详情页的「更多 → 剧集映射」里放行"
        )
        seen = self.conn.execute(
            """SELECT 1 FROM resource_classification_event
                WHERE resource_id = ? AND kind = 'auto' AND detail = ? LIMIT 1""",
            (resource_id, detail),
        ).fetchone()
        if seen:
            return
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_classification_event
                   (id, resource_id, binding_id, kind, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), resource_id, None, "auto", detail, iso()),
            )

    @staticmethod
    def _sibling_blocked(
        value: str, titles: Sequence[str], blocking: Sequence[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """这条标题说的其实是同族的另一个 TMDB 条目吗。

        ``_title_matches`` 是子串匹配，「完美世界合集篇」照样命中《完美世界》，
        重剪版的集号就这么记成了正片的。判别的办法是**比谁更具体**：兄弟的名字
        比命中的订阅名更长，说明标题写的是兄弟那一条，不是订阅这一部。

        「动漫|仙逆」里没有「仙逆合集篇」，不命中，照旧绑得上——名单里的名字
        必须整个出现在标题里才算数。
        """

        if not blocking:
            return None
        normalized = normalize_title(value)
        if not normalized:
            return None
        own = max(
            (
                len(candidate)
                for candidate in (normalize_title(title) for title in titles)
                if candidate and candidate in normalized
            ),
            default=0,
        )
        return next(
            (
                item
                for item in blocking
                if len(item["normalized"]) > own and item["normalized"] in normalized
            ),
            None,
        )

    def _upsert_binding(
        self,
        resource_id: str,
        media_id: str,
        match_state: str,
        confidence: int,
        match_source: str,
        evidence: Dict[str, Any],
        coverage: Sequence[Tuple[int, int, str]],
    ) -> Dict[str, Any]:
        now = iso()
        existing = self.conn.execute(
            "SELECT id FROM resource_media_binding WHERE resource_id = ? AND media_id = ?",
            (resource_id, media_id),
        ).fetchone()
        binding_id = existing["id"] if existing else str(uuid.uuid4())
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_media_binding
                   (id, resource_id, media_id, match_state, confidence,
                    match_source, evidence_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(resource_id, media_id) DO UPDATE SET
                     match_state=CASE
                       WHEN resource_media_binding.match_state = 'confirmed' THEN 'confirmed'
                       ELSE excluded.match_state END,
                     confidence=MAX(resource_media_binding.confidence, excluded.confidence),
                     match_source=excluded.match_source, evidence_json=excluded.evidence_json,
                     updated_at=excluded.updated_at""",
                (
                    binding_id,
                    resource_id,
                    media_id,
                    match_state,
                    max(0, min(int(confidence), 100)),
                    match_source,
                    json.dumps(evidence, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            if coverage:
                self.conn.execute(
                    "DELETE FROM resource_episode_coverage WHERE binding_id = ?",
                    (binding_id,),
                )
                self.conn.executemany(
                    """INSERT INTO resource_episode_coverage
                       (binding_id, season, episode, coverage_kind, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    [
                        (binding_id, int(season), int(episode), kind, now)
                        for season, episode, kind in coverage
                    ],
                )
            if existing is None or match_source == "manual":
                self.conn.execute(
                    """INSERT INTO resource_classification_event
                       (id, resource_id, binding_id, kind, detail, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid.uuid4()),
                        resource_id,
                        binding_id,
                        "manual" if match_source == "manual" else "auto",
                        f"已关联到媒体库（{match_source}）",
                        now,
                    ),
                )
            self._refresh_structured_profile_locked(resource_id)
        row = self.conn.execute(
            "SELECT * FROM resource_media_binding WHERE id = ?", (binding_id,)
        ).fetchone()
        return dict(row)

    def _refresh_structured_profile_locked(self, resource_id: str) -> None:
        origin = self.conn.execute(
            """SELECT * FROM resource_origin WHERE resource_id = ?
               ORDER BY structure_confidence DESC, trust_score DESC, last_seen_at DESC LIMIT 1""",
            (resource_id,),
        ).fetchone()
        if not origin:
            return
        binding = self.conn.execute(
            """SELECT media.media_kind FROM resource_media_binding binding
               JOIN catalog_media media ON media.id = binding.media_id
               WHERE binding.resource_id = ? AND binding.match_state IN ('auto', 'confirmed')
               ORDER BY CASE binding.match_state WHEN 'confirmed' THEN 0 ELSE 1 END,
                        binding.confidence DESC LIMIT 1""",
            (resource_id,),
        ).fetchone()
        episode_count = int(
            self.conn.execute(
                """SELECT COUNT(*) AS n FROM resource_origin_coverage
               WHERE origin_id = ? AND episode > 0""",
                (origin["id"],),
            ).fetchone()["n"]
        )
        state = (
            "matched"
            if binding
            else ("structured" if int(origin["structure_confidence"] or 0) >= 50 else "unresolved")
        )
        self.conn.execute(
            """UPDATE resource_item SET structured_kind = ?, structured_title = ?,
                   structured_year = ?, structured_season = ?,
                   structured_episode_count = ?, classification_state = ?, updated_at = ?
               WHERE id = ?""",
            (
                origin["structured_kind"] or (binding["media_kind"] if binding else None),
                origin["structured_title"],
                origin["structured_year"],
                origin["structured_season"],
                episode_count,
                state,
                iso(),
                resource_id,
            ),
        )

    @staticmethod
    def _media_public(media: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": media["id"],
            "tmdbId": int(media["tmdb_id"]),
            "mediaKind": media["media_kind"],
            "title": media["title"],
            "originalTitle": media.get("original_title"),
            "releaseDate": media.get("release_date"),
            "firstAirDate": media.get("first_air_date"),
            "posterPath": media.get("poster_path"),
        }

    def _binding_public(self, binding: Dict[str, Any]) -> Dict[str, Any]:
        coverage = self.conn.execute(
            """SELECT season, episode, coverage_kind FROM resource_episode_coverage
               WHERE binding_id = ? ORDER BY season, episode""",
            (binding["id"],),
        ).fetchall()
        return {
            "id": binding["id"],
            "matchState": binding["match_state"],
            "confidence": int(binding["confidence"]),
            "matchSource": binding["match_source"],
            "coverage": [
                {
                    "season": int(row["season"]),
                    "episode": int(row["episode"]),
                    "kind": row["coverage_kind"],
                }
                for row in coverage
            ],
        }
