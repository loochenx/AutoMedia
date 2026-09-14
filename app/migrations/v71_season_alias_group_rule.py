"""本订阅的剧集组是它自己的第二套编号，整部剧只认一个。

从前剧集组和两种规律（「季标签只是装饰」「全剧连续编号」）一起逐季丢进候选里让日期
去挑，一部剧可能拼出「第 2 季用这个组、第 3 季用那个组」。可剧集组是 TMDB 条目自己
带的分季方式，不是推算：《一念永恒》唯一的「分季」组把 200 集切成四篇，发布组的
S03E01 就是它的质子篇第 1 集。于是改成**订阅级**的一条规则——用哪个组、谁选的、为
什么——记在 ``season_alias_rule``，各季的别名行由它派生。

``season_alias.source`` 顺带分清：剧集组派生的是 ``tmdb_group``，两种规律是
``pattern``。旧代码把规律算出的行也写成 ``tmdb_group``（``record`` 的默认值），这里
按证据里的 label 改回来——剧集组的 label 一律以「剧集组」开头。只改 ``source``，
坐标、状态、生效时间一个不碰。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

logger = logging.getLogger("db.migration.v71")
VERSION = "v71_season_alias_group_rule"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().isoformat()
    # Database.run_migrations owns the surrounding transaction.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS season_alias_rule (
               tmdb_id INTEGER NOT NULL,
               media_kind TEXT NOT NULL DEFAULT 'tv',
               groups_json TEXT,
               group_id TEXT,
               chosen_by TEXT,
               reason TEXT,
               updated_at TEXT NOT NULL,
               PRIMARY KEY (tmdb_id, media_kind)
           )"""
    )
    cursor = conn.execute(
        """UPDATE season_alias SET source = 'pattern'
            WHERE source = 'tmdb_group' AND source_tmdb_id IS NULL
              AND COALESCE(
                    CASE WHEN json_valid(evidence_json)
                         THEN json_extract(evidence_json, '$.label') END, ''
                  ) NOT LIKE '剧集组%'"""
    )
    logger.info("%s：%d 行规律推算的别名改记为 pattern", VERSION, cursor.rowcount)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
