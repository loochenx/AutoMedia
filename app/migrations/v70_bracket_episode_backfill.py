"""把「只读出季号」摊平成的整季覆盖收回来，顺带重读方括号里的集号。

两件事凑在一起，才让 2026-09-11 和 09-12 的两次转存空跑：

**① 方括号里的集号读不出来。** 字幕组把每一段都装进一格方括号，集号就自己占一格：
``[GM-Team][国漫][一念永恒 第4季][…][2026][08][AVC][GB][1080P]``。解析器从前只认
``ep08`` 和 ``片名 - 08 [``，这一格认不出，于是这条单集资源只剩一个「第 4 季」。

**② 只剩季号的，被当成「这一季都在这」。** ``translate_groups`` 把它摊平成整季的
每一集，写进 ``resource_episode_coverage``。E175 的任务照着这份覆盖选中它，转存
回来只有一个 08；另一条 52 GB 的真人剧整季包挂着同样的哨兵，被动画版第 191 集
的任务选中，30 个文件一集也对不上。

解析器和翻译层都已经改了，这里只管存量：重读那些「有季号、没集号」的 origin，
把读得出来的集号写回 ``resource_origin_coverage``，再把这些资源那几个绑定的
``resource_episode_coverage`` 删掉——它们记的是摊平出来的集号，没有一条是资源
自己说的。删掉之后由日常分类作业按新的口径重写：读得出集号的照集号写，读不出
的一条都不写，宁可少认。

纯本地重读，不发任何外部请求，不碰任务状态，也不动 ``resource_media_binding``
本身——绑到哪部剧是另一回事，这里只管它声称自己有哪几集。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime

from app.domain import parse_resource_structure

logger = logging.getLogger("db.migration.v70")
VERSION = "v70_bracket_episode_backfill"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().isoformat()
    # Database.run_migrations owns the surrounding transaction.
    origins = conn.execute(
        """SELECT id, resource_id, title, work_title FROM resource_origin
            WHERE structured_season IS NOT NULL
              AND COALESCE(structured_episodes_json, '') IN ('', '[]')
              AND COALESCE(structured_works_json, '') = ''"""
    ).fetchall()
    reread = 0
    resources: set[str] = set()
    for origin in origins:
        resources.add(str(origin["resource_id"]))
        structure = parse_resource_structure(
            " ".join(
                str(value)
                for value in (origin["title"], origin["work_title"])
                if value
            )
        )
        if not structure.episodes:
            # 读完还是只有季号。覆盖照样要收——摊平出来的那份不是它说的。
            continue
        conn.execute(
            """UPDATE resource_origin
                  SET structured_season = ?, structured_episodes_json = ?,
                      coverage_kind = ?, classified_at = ?
                WHERE id = ?""",
            (
                structure.season, json.dumps(list(structure.episodes)),
                structure.coverage_kind, now, origin["id"],
            ),
        )
        conn.execute(
            "DELETE FROM resource_origin_coverage WHERE origin_id = ?", (origin["id"],)
        )
        for group in structure.coverage_groups:
            kind = (
                "season_pack" if group.coverage_kind == "season_pack"
                else ("episode" if group.episodes else "season")
            )
            conn.executemany(
                """INSERT INTO resource_origin_coverage
                   (origin_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (origin["id"], int(group.season), int(episode), kind, now)
                    for episode in (group.episodes or (0,))
                ],
            )
        reread += 1
    cleared = 0
    for resource_id in sorted(resources):
        cursor = conn.execute(
            """DELETE FROM resource_episode_coverage
                WHERE binding_id IN (
                    SELECT id FROM resource_media_binding WHERE resource_id = ?
                )""",
            (resource_id,),
        )
        cleared += cursor.rowcount if cursor.rowcount > 0 else 0
    logger.info(
        "%s：%d 条资源重读出集号，%d 行摊平的绑定覆盖已收回", VERSION, reread, cleared,
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
