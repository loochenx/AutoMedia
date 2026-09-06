"""一个发布组季号可以有好几段，各自落到不同的 TMDB 季。

v60 假设「发布组第 N 季」整个对应 TMDB 的一段连续集号，所以一行就够，唯一键
也就压在 ``(tmdb_id, media_kind, publisher_season)`` 上。还有一种写法它接不住：
发布组把整部剧当第一季，集号一路连续排下去（``S01E107``），而 TMDB 分了好几季。
这时候 ``S01E107`` 是 TMDB 的第 2 季某一集，``S01E5`` 又还在第 1 季——**同一个
发布组季号要分段落到不同的 TMDB 季**。

于是加 ``publisher_episode_from``：一行管一段发布组集号区间
``[from, from + episode_span - 1]``（``episode_span`` 为空就是不封顶），
唯一键跟着扩到四列。老行按 ``from = 1`` 迁过来，语义一个字没变——v60 的
``episode_span`` 本来就是从第 1 集数起的段长。

SQLite 改不了唯一约束，只能新建、搬、换名。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime


logger = logging.getLogger("db.migration.v63")
VERSION = "v63_season_alias_episode_ranges"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().isoformat()
    # Database.run_migrations owns the surrounding transaction.
    conn.execute(
        """CREATE TABLE season_alias_v63 (
               id TEXT PRIMARY KEY,
               tmdb_id INTEGER NOT NULL,
               media_kind TEXT NOT NULL DEFAULT 'tv',
               publisher_season INTEGER NOT NULL,
               publisher_episode_from INTEGER NOT NULL DEFAULT 1,
               tmdb_season INTEGER NOT NULL,
               episode_offset INTEGER NOT NULL,
               episode_span INTEGER,
               state TEXT NOT NULL DEFAULT 'pending',
               source TEXT NOT NULL DEFAULT 'tmdb_group',
               evidence_json TEXT,
               applied_at TEXT,
               created_at TEXT NOT NULL,
               updated_at TEXT NOT NULL,
               UNIQUE(tmdb_id, media_kind, publisher_season, publisher_episode_from)
           )"""
    )
    moved = conn.execute(
        """INSERT INTO season_alias_v63
           (id, tmdb_id, media_kind, publisher_season, publisher_episode_from,
            tmdb_season, episode_offset, episode_span, state, source,
            evidence_json, applied_at, created_at, updated_at)
           SELECT id, tmdb_id, media_kind, publisher_season, 1,
                  tmdb_season, episode_offset, episode_span, state, source,
                  evidence_json, applied_at, created_at, updated_at
             FROM season_alias"""
    ).rowcount
    conn.execute("DROP TABLE season_alias")
    conn.execute("ALTER TABLE season_alias_v63 RENAME TO season_alias")
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_season_alias_applied
               ON season_alias(tmdb_id, media_kind, state, applied_at)"""
    )
    logger.info("%s：%d 条对照迁到分段结构，区间起点一律记作第 1 集", VERSION, moved)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
