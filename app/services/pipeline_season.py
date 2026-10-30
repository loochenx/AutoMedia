"""Share-name evidence and season correction before paid cloud transfer."""

import logging
from typing import Any, Dict, List

from app.domain import TaskState, resource_share_hash, has_auto_exclusion
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.services.notify import season_line
from app.services.pan115 import (
    Pan115Client,
    Pan115AccessCodeError,
    Pan115ShareInvalidError,
    Pan115ShareUncertainError,
)
from app.services.pipeline_matching import PipelineFileMatcher, subscription_titles
from app.services.season_alias import translate
from app.services.share_pick import SHARE_WALK_NOTES, coverage_from_names, names_work
from app.services.organizer import VIDEO_EXTENSIONS, is_movie_extra
from pathlib import Path
from app.services.candidate_evidence import candidate_current, current_origin_fingerprint

logger = logging.getLogger("pipeline")


class ShareSeasonVerifier:
    def __init__(
        self, store: PipelineStore, resources: ResourceCatalog, matcher: PipelineFileMatcher
    ):
        self.store = store
        self.resources = resources
        self.matcher = matcher

    async def verify(
        self,
        task: Dict[str, Any],
        candidate: Dict[str, Any],
        client: Pan115Client,
    ) -> bool:
        """Verify a guessed season from share names before any transfer."""

        titles = subscription_titles(self.matcher.subscription(task["subscription_id"]))
        partial = False
        try:
            names = [name for name in await client.share_root_names(candidate["transfer_url"])
                     if not has_auto_exclusion(name) and not is_movie_extra(name)]
            coverage, why = coverage_from_names(names, titles)
            if coverage is None or candidate.get("coverage_kind") == "unverified_episode":
                coverage = None
                walk = await client.walk_share(
                    candidate["transfer_url"],
                    names_work=lambda name: names_work(name, titles),
                    max_directories=20,
                    max_seconds=30,
                )
                nested_names = [
                    "/".join([*entry.get("parents", []), entry["name"]])
                    for entry in walk["files"]
                    if Path(entry["name"]).suffix.lower() in VIDEO_EXTENSIONS
                    and not has_auto_exclusion(entry["name"]) and not is_movie_extra(entry["name"])
                ]
                if nested_names:
                    coverage, why = coverage_from_names(nested_names, titles)
                partial = bool(walk.get("truncated"))
                if partial:
                    why += "；" + SHARE_WALK_NOTES.get(
                        walk["truncated"], "分享目录尚未读完"
                    )
        except (
            Pan115AccessCodeError,
            Pan115ShareInvalidError,
            Pan115ShareUncertainError,
        ) as exc:
            # 读不出来不等于「可以转」。这条资源的坐标本来就是编的，唯一能推翻
            # 它的证据又读不到，那就没有任何理由接着往下走。
            self.park(task, f"也读不到分享里的文件名（{exc}）")
            return False
        if coverage is None:
            self.park(task, why)
            return False
        if not candidate_current(self.store.conn, candidate):
            self.park(task, "读取期间资源编号证据发生变化，请重新匹配")
            return False
        season = int(coverage["season"])
        episodes = [int(value) for value in coverage["episodes"]]
        # 包自称的是发布组坐标，任务要的是 TMDB 坐标。**解析完当场翻**，往下就
        # 只剩一套编号在比。原坐标保留成另一读——两套编号本来就一致的剧没有对照，
        # 那就是它自己。
        aliases = self.matcher.applied_aliases(task)
        translated: Dict[int, List[int]] = {}
        covered = {(season, episode) for episode in episodes}
        for episode in episodes:
            mapped = translate(aliases, season, episode, origin_id=candidate.get("origin_id"))
            if mapped:
                covered.add(mapped)
                translated.setdefault(mapped[0], []).append(mapped[1])
        if (int(task["season"] or 0), int(task["episode"] or 0)) in covered:
            if candidate.get("share_hash") and candidate.get("coverage_kind") == "unverified_episode":
                self.resources.record_observed_season(str(candidate["share_hash"]), {season: episodes},
                                                      "转存前已核对分享文件的季集", source="share_names")
                if candidate.get("origin_id"):
                    proof = current_origin_fingerprint(self.store.conn, candidate["origin_id"])
                    with self.store.conn:
                        self.store.conn.execute("UPDATE resource_candidate SET origin_evidence_sha256=? WHERE id=? AND task_id=?",
                                                (proof, candidate["id"], task["id"]))
                    candidate["origin_evidence_sha256"] = proof
            return True
        if partial:
            self.park(task, why)
            return False
        # 翻过之后写的是本剧的坐标，人一眼看得懂「资源方第 3 季」到底是哪几集。
        # 走到这儿说明翻出来的那几集里没有任务要的那一集，所以这句话是有用的。
        reads_as = "、".join(
            season_line(mapped_season, numbers)
            for mapped_season, numbers in sorted(translated.items())
        )
        detail = (
            f"转存前读到包里是第 {season} 季（{season_line(season, episodes)}）"
            + (f"，按已生效的对照相当于 {reads_as}" if reads_as else "")
            + f"，本任务要第 {int(task['season'] or 0)} 季"
            f"第 {int(task['episode'] or 0)} 集"
        )
        # 这是不花钱就能拿到真实季号的唯一时机。写回资源库，② 下一轮重新分类
        # 就会把这条资源送去它真正该去的那几集——而不是等下一个任务再撞一次。
        share_hash = candidate.get("share_hash") or (
            resource_share_hash(candidate["url"]) if candidate.get("url") else None
        )
        recorded = False
        if share_hash:
            try:
                recorded = self.resources.record_observed_season(
                    str(share_hash),
                    {season: episodes},
                    detail,
                    source="share_names",
                )
            except Exception:
                logger.exception("转存前回写资源实际季号失败：%s", task["id"])
        if recorded:
            # 资源库已经改对了，重新检索不会再选中它。这不是失败——它正是这道
            # 检查该有的样子：一个字节都没花就避开了一次错转存。
            self.store.transition(
                task["id"],
                TaskState.PENDING_SEARCH,
                "transfer",
                f"{detail}。没有转存，已把真实季号记回资源库，重新检索会避开它",
            )
        else:
            # 写不回去，重新检索就还会选中同一条——那是一个转不完的圈。停下来。
            self.store.fail(
                task["id"],
                "transfer",
                "season_mismatch",
                f"{detail}。没有转存；真实季号没能记回资源库，"
                f"请在这里指定一条，或去「更多 → 剧集映射」把编号对上",
                True,
                TaskState.PENDING_SEARCH,
            )
        return False

    def park(self, task: Dict[str, Any], why: str) -> None:
        """Keep an uncertain task retryable without receiving the share."""

        self.store.fail(
            task["id"],
            "transfer",
            "season_unknown",
            f"这条资源的标题里没写第几季，{why}，"
            f"所以没有转存——不确定是哪一季就转，换回来的很可能不是这一集。"
            f"可以在这一集里指定一条别的资源，或去「更多 → 剧集映射」把编号对上",
            True,
            TaskState.PENDING_SEARCH,
        )
