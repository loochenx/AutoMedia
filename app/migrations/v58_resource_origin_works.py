"""一个分享装两部剧时，把集号还给各自的作品。

``parse_resource_structure`` 从前把整串标题的季集正则命中合并成一份，作品名却
只取最前面那一段——两个口径不一致，别人的集号就记到了第一部作品头上：

* ``沧元图S02E63+灵笼S02E09`` 记成沧元图的第 9、63 集；
* ``灵笼S02E11+龙族S02E04+沧元图S02E65`` 记成灵笼的第 4、11、65 集。

资源库因此相信沧元图的第 4、5、9、10、11、12 集有源可用，而那些文件其实属于
灵笼和龙族——任务照着这份覆盖去转存，收回来的是别人的剧。

解析已经会按段分开了。这里把结果落到 ``structured_works_json``：**只在识别为多
作品时**才改写 ``structured_season`` / ``structured_episodes_json`` /
``coverage_kind`` 并重建覆盖行，单作品资源一个字节都不动。这是一次纯本地的重读，
不发任何外部请求；绑定不在这里建，由日常的资源分类作业接手。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone

from app.domain import origin_works_json, parse_resource_structure


logger = logging.getLogger("db.migration.v58")
VERSION = "v58_resource_origin_works"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    try:
        conn.execute(
            "ALTER TABLE resource_origin ADD COLUMN structured_works_json TEXT"
        )
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise

    origins = conn.execute(
        """SELECT id, title, work_title FROM resource_origin
           WHERE COALESCE(transfer_type, 'share') = 'share'"""
    ).fetchall()
    split = 0
    for origin in origins:
        structure = parse_resource_structure(" ".join(
            str(value) for value in (origin["title"], origin["work_title"]) if value
        ))
        works = origin_works_json(structure)
        if works is None:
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
        split += 1
    # 旧的绑定覆盖还带着别人的集号。删掉多作品资源的 binding 覆盖行，让分类作业
    # 按新的分段重新写——binding 本身留着，资源确实是这些作品的。
    conn.execute(
        """DELETE FROM resource_episode_coverage
            WHERE binding_id IN (
                SELECT binding.id FROM resource_media_binding binding
                  JOIN resource_origin origin ON origin.resource_id = binding.resource_id
                 WHERE origin.structured_works_json IS NOT NULL
            )"""
    )
    logger.info("%s：%d 条资源按段拆开", VERSION, split)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
