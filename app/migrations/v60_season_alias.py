"""发布组的季号和 TMDB 的季号是两套编号，这张表记它们怎么换算。

一念永恒 TMDB 只有一季 200 集，发布组按「质子篇」发，写作 S03E01——它其实是
TMDB 的 S01E107。不翻译的话，订阅要的 S01E107 和资源提供的 S03E01 永远碰不到
一起：158 条任务停在 waiting_resource，等的是一份早就存在的资源。

``episode_offset`` 的方向固定为 **TMDB 集号 = offset + 发布组集号**。
``episode_span`` 是这一段有多少集，越界不套用——发布组的 S03E60 已经出了质子篇
的范围，硬翻会指到别人身上。

``state`` 只有系统自己判：证据够硬就 active，否则 pending 等人看。
``applied_at`` 是另一回事——判定归判定，什么时候真的改资源库覆盖由人点。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

VERSION = "v60_season_alias"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now().isoformat()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS season_alias (
               id TEXT PRIMARY KEY,
               tmdb_id INTEGER NOT NULL,
               media_kind TEXT NOT NULL DEFAULT 'tv',
               publisher_season INTEGER NOT NULL,
               tmdb_season INTEGER NOT NULL,
               episode_offset INTEGER NOT NULL,
               episode_span INTEGER,
               state TEXT NOT NULL DEFAULT 'pending',
               source TEXT NOT NULL DEFAULT 'tmdb_group',
               evidence_json TEXT,
               applied_at TEXT,
               created_at TEXT NOT NULL,
               updated_at TEXT NOT NULL,
               UNIQUE(tmdb_id, media_kind, publisher_season)
           )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_season_alias_applied
               ON season_alias(tmdb_id, media_kind, state, applied_at)"""
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
