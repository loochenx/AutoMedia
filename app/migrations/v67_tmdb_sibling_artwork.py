"""同族条目也得摆出海报和季集结构。

弹窗里三条《一念永恒》标题一模一样，剩下的全是数字——海报是唯一能一眼分开它们
的东西。而真正有判断价值的那件事是「它把这部剧分成了几季、每季多少集」：本订阅
共一季 200 集、同族那条共四季 52/54/59/35，两行摆在一起，「发布组的第 3 季就是
本订阅的 S01E107 起」这句话自己就跳出来了。

两列都是纯增量，存量为 NULL：季数未知的行界面上写「季数未知」，没海报的走
``PosterImage`` 自带的缺图占位。**不回填**——海报是 ``search_tv`` 早就返回、当场被
丢掉的字段，季集结构来自 ``media_details``，两者都要打 TMDB 才能补，那是探测作业
的事，不是迁移的事。下次探测各自补上。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime


logger = logging.getLogger("db.migration.v67")
VERSION = "v67_tmdb_sibling_artwork"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().isoformat()
    # Database.run_migrations owns the surrounding transaction.
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(tmdb_sibling)")}
    if "seasons_json" not in columns:
        conn.execute("ALTER TABLE tmdb_sibling ADD COLUMN seasons_json TEXT")
    if "poster_path" not in columns:
        conn.execute("ALTER TABLE tmdb_sibling ADD COLUMN poster_path TEXT")
    logger.info("%s：同族条目的海报与季集结构列已就位，等探测作业填", VERSION)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
