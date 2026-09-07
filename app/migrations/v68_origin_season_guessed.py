"""记下「这条资源的季号是解析猜的」，好在转存前认出它。

「一念永恒 更新至59集」和一份真写着「第一季」的 S01E01-59，解析完长得一模一样：
``_parse_one_work`` 的「更 N 集」分支把季号凭空兜底成 1，这个 1 和真写出来的 1
存进了同一列，事后再也分不出来。而发布组按自己的编号切包时，凭空那个 1 十有八九
是错的——生产上正是一份这样的包，被第 1 季的订阅照单全收，转回来 8.5 GB 一集也
对不上，17 条任务一起 ``file_not_matched``。

所以单开一列，和 ``observed_coverage_json`` 当初分列是同一个理由：解析每次重新
入库都重跑，挤在同一组列里必然互相碾。

回填是一次**纯本地重读**，不发任何外部请求，而且**只写这一列**——``structured_season``
、覆盖行、绑定一个都不碰。这一列眼下只喂一个地方：转存前那道闸，且只在「这部剧
还有翻不动的发布组季号」时才生效，所以标上它本身不改变任何选源结果。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone

from app.domain import parse_resource_structure


logger = logging.getLogger("db.migration.v68")
VERSION = "v68_origin_season_guessed"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    try:
        conn.execute(
            "ALTER TABLE resource_origin "
            "ADD COLUMN season_guessed BOOLEAN NOT NULL DEFAULT 0"
        )
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise

    origins = conn.execute(
        """SELECT id, title, work_title FROM resource_origin
            WHERE structured_season IS NOT NULL"""
    ).fetchall()
    guessed = 0
    for origin in origins:
        structure = parse_resource_structure(" ".join(
            str(value) for value in (origin["title"], origin["work_title"]) if value
        ))
        if not structure.season_guessed:
            continue
        conn.execute(
            "UPDATE resource_origin SET season_guessed = 1 WHERE id = ?",
            (origin["id"],),
        )
        guessed += 1
    logger.info(
        "%s：%d 条资源里，%d 条的季号是解析兜底猜出来的", VERSION, len(origins), guessed
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
