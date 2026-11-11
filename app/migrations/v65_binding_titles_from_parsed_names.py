"""别让整条 TG 原文替资源作证，顺带把逗号分隔的混合包拆开。

两件事都会把资源挂到别的 TMDB 号上，生产库里各有一条：

**① 整条原文作证。** ``classify_for_subscription`` 从前把 ``origin.title``——整条
TG 帖子正文，最长 512 字——也算进可匹配文本。《人生复本 1-2季》的简介里有一句
「执着地追逐着创造完美世界的宏伟愿景」，于是它被绑到了《完美世界》(tmdb 124003)，
``auto`` / 置信 100，还声明《完美世界》S02E01 有源可用。v62 已经为季号对照的证据
堵过同一个洞，分类绑定这一路没跟上。

**② 逗号不切。** ``凡人修仙传 EP150，诡秘之主S01E03，云深不知梦S01E01-02`` 整串当
一部作品解析，季集读成 S1 [1,2,3] 全记在《凡人修仙传》名下——那三集属于另外两部
剧，而凡人修仙传真正有的 EP150 反倒丢了。逗号现在交给「至少两段各自叫得出名字、
数得出集号」那道闸，《你好，之华》这类不受影响。

分类只 upsert 不删，所以存量要靠这里清。两步都刻意窄：重解析**只在识别为多作品时**
才改写覆盖；清绑定**只碰 ``auto``**，``confirmed`` / ``manual`` 是人点过的，一条都不动。

纯本地重读，不发任何外部请求。任务状态一个字不碰。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone

from app.domain import origin_works, origin_works_json, parse_resource_structure
from app.resource_catalog import ResourceCatalog


logger = logging.getLogger("db.migration.v65")
VERSION = "v65_binding_titles_from_parsed_names"


def _media_names(conn: sqlite3.Connection, media: sqlite3.Row) -> list[str]:
    """这部媒体叫得出的所有名字——媒体自己的，加上订阅上的别名。

    宁可多收几个名字：这里是在**删**绑定，名字收窄一分，误删就多一分。
    """

    names = [media["title"], media["original_title"]]
    for row in conn.execute(
        "SELECT title, aliases FROM subscription WHERE tmdb_id = ?",
        (media["tmdb_id"],),
    ).fetchall():
        names.append(row["title"])
        names.extend(str(row["aliases"] or "").replace("，", ",").split(","))
    return [str(name).strip() for name in names if str(name or "").strip()]


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.

    # ① 重解析：形状与 v58 相同，只是分隔符里多了逗号。
    split = 0
    for origin in conn.execute(
        """SELECT id, title, work_title FROM resource_origin
            WHERE COALESCE(transfer_type, 'share') = 'share'"""
    ).fetchall():
        structure = parse_resource_structure(" ".join(
            str(value) for value in (origin["title"], origin["work_title"]) if value
        ))
        works = origin_works_json(structure)
        if works is None:
            continue
        if works == conn.execute(
            "SELECT structured_works_json FROM resource_origin WHERE id = ?",
            (origin["id"],),
        ).fetchone()["structured_works_json"]:
            continue
        conn.execute(
            """UPDATE resource_origin
                  SET structured_works_json = ?, structured_season = ?,
                      structured_episodes_json = ?, coverage_kind = ?,
                      structured_title = ?, classified_at = ?
                WHERE id = ?""",
            (
                works, structure.season, json.dumps(list(structure.episodes)),
                structure.coverage_kind, structure.title, now, origin["id"],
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
        # 绑定覆盖还带着别人的集号，删掉让分类作业按新的分段重写。绑定本身留着。
        conn.execute(
            """DELETE FROM resource_episode_coverage
                WHERE binding_id IN (
                    SELECT id FROM resource_media_binding WHERE resource_id = ?
                )""",
            (conn.execute(
                "SELECT resource_id FROM resource_origin WHERE id = ?", (origin["id"],)
            ).fetchone()["resource_id"],),
        )
        split += 1

    # ② 清掉只靠整条原文才成立的自动绑定。
    matches = ResourceCatalog._title_matches
    dropped = 0
    for binding in conn.execute(
        """SELECT b.id, b.resource_id, m.tmdb_id, m.title, m.original_title
             FROM resource_media_binding b
             JOIN catalog_media m ON m.id = b.media_id
            WHERE b.match_state = 'auto'"""
    ).fetchall():
        names = _media_names(conn, binding)
        if not names:
            continue
        origins = conn.execute(
            """SELECT structured_title, work_title, structured_works_json
                 FROM resource_origin WHERE resource_id = ?""",
            (binding["resource_id"],),
        ).fetchall()
        supported = False
        for origin in origins:
            works = origin_works(origin["structured_works_json"])
            if works:
                supported = any(matches(work["title"], names) for work in works)
            else:
                supported = matches(" ".join(
                    str(value) for value in
                    (origin["structured_title"], origin["work_title"]) if value
                ), names)
            if supported:
                break
        if supported:
            continue
        # 事件不挂在 binding 上——binding 马上就没了，挂上去就是个断掉的引用。
        conn.execute(
            """INSERT INTO resource_classification_event
               (id, resource_id, binding_id, kind, detail, created_at)
               VALUES (?, ?, NULL, 'auto', ?, ?)""",
            (
                str(uuid.uuid4()), binding["resource_id"],
                f"解除与《{binding['title']}》的关联：这条资源解析出来的作品名对不上，"
                f"从前是整条帖子正文里撞上了剧名才绑上的",
                now,
            ),
        )
        conn.execute(
            "DELETE FROM resource_episode_coverage WHERE binding_id = ?", (binding["id"],)
        )
        conn.execute(
            "DELETE FROM resource_media_binding WHERE id = ?", (binding["id"],)
        )
        dropped += 1

    logger.info("%s：%d 条资源按段重拆，%d 条自动绑定解除", VERSION, split, dropped)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
