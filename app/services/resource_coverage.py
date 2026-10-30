"""Resource episode coverage persistence; the caller owns the write transaction."""

import json
import sqlite3
from typing import Any
from app.domain import observed_coverage
from app.pipeline_store import iso


class ResourceCoverage:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def apply_observed(self, resource_id: str, *, preserve_confirmed: bool = False) -> bool:
        """把观测到的季集压回标题解析的结果上。

        解析每次重新入库都会重跑，观测一份分享只发生一次。原先两边共用
        ``structured_season`` 这一组列，于是 PanSou 再发现一次同一个分享，
        ``ingest`` 的 upsert 就把观测碾回标题里那个兜底的第 1 季——生产库里
        一念永恒的更正被碾掉两次，同一份 8.5 GB 转了三轮，第三轮才被 115 挡下。
        另一个频道转发同一个分享时更直接：新 origin 天生就带着错的季号。

        所以观测另存一列，入库收尾时再压回去，顺带补给同一份分享后来新增的
        origin。**必须落到 origin 覆盖上**：``classify_for_subscription`` 读的是
        ``_origin_coverage_groups``，只改 binding 会被下一次分类按 origin 上那个
        错季号重新写回来。

        带分段的混合包不压：观测的是整包，压回去等于把别的作品的集号又算到这部
        剧头上，正是分段要修掉的那件事。
        """

        stored = self.conn.execute(
            """SELECT observed_coverage_json FROM resource_origin
                WHERE resource_id = ? AND observed_coverage_json IS NOT NULL
                ORDER BY observed_at DESC LIMIT 1""",
            (resource_id,),
        ).fetchone()
        if not stored:
            return False
        groups = observed_coverage(stored["observed_coverage_json"])
        if not groups:
            return False
        origins = [
            str(row["id"]) for row in self.conn.execute(
                """SELECT id FROM resource_origin
                    WHERE resource_id = ? AND COALESCE(structured_works_json, '') = ''""",
                (resource_id,),
            ).fetchall()
        ]
        if not origins:
            return False
        bindings = [
            str(row["id"]) for row in self.conn.execute(
                "SELECT id FROM resource_media_binding WHERE resource_id = ? AND (?=0 OR match_state!='confirmed')", (resource_id, int(preserve_confirmed))
            ).fetchall()
        ]
        rows = [
            (season, episode, "episode" if numbers else "season")
            for season, numbers in sorted(groups.items())
            for episode in (numbers or [0])
        ]
        primary = min(groups)
        now = iso()
        for origin_id in origins:
            self.conn.execute(
                """UPDATE resource_origin
                      SET structured_season = ?, structured_episodes_json = ?,
                          coverage_kind = ?, structured_kind=COALESCE(structured_kind,'tv')
                    WHERE id = ?""",
                (
                    primary, json.dumps(groups[primary]),
                    "episode" if groups[primary] else "season", origin_id,
                ),
            )
            self.conn.execute(
                "DELETE FROM resource_origin_coverage WHERE origin_id = ?", (origin_id,)
            )
            self.conn.executemany(
                """INSERT INTO resource_origin_coverage
                   (origin_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [(origin_id, season, episode, kind, now) for season, episode, kind in rows],
            )
        for binding_id in bindings:
            self.conn.execute(
                "DELETE FROM resource_episode_coverage WHERE binding_id = ?", (binding_id,)
            )
            self.conn.executemany(
                """INSERT INTO resource_episode_coverage
                   (binding_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [(binding_id, season, episode, kind, now) for season, episode, kind in rows],
            )
        return True

    def replace_origin(self, origin_id: str, structure: Any) -> None:
        self.conn.execute(
            "DELETE FROM resource_origin_coverage WHERE origin_id = ?", (origin_id,)
        )
        now = iso()
        for group in structure.coverage_groups:
            episodes = group.episodes or (0,)
            kind = (
                "season_pack"
                if group.coverage_kind == "season_pack"
                else ("episode" if group.episodes else "season")
            )
            self.conn.executemany(
                """INSERT INTO resource_origin_coverage
                   (origin_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (origin_id, int(group.season), int(episode), kind, now)
                    for episode in episodes
                ],
            )

    def for_task(self, binding_id: str, media_kind: str, season: int, episode: int) -> str:
        if media_kind == "movie":
            return "movie"
        row = self.conn.execute(
            """SELECT coverage_kind FROM resource_episode_coverage
               WHERE binding_id = ? AND season = ? AND (episode = ? OR episode = 0)
               ORDER BY CASE episode WHEN ? THEN 0 ELSE 1 END LIMIT 1""",
            (binding_id, int(season), int(episode), int(episode)),
        ).fetchone()
        return row["coverage_kind"] if row else "unknown"

    def count(self, binding_id: str) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) AS n FROM resource_episode_coverage WHERE binding_id = ?",
            (binding_id,),
        ).fetchone()["n"])
