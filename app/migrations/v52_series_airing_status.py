"""Hold each series' TMDB airing status, so 完结 and 追更中 can be told apart.

媒体库里 25 部剧只有 7 部在订阅——剩下 18 部没人替它数集数，完整度那一轴对它们
永远答不上来，于是整面货架有七成落在同一个「已入库」上，筛选器形同虚设。
「这部剧播完没有」是另一个问题，TMDB 答得了，而且对订阅与否一视同仁。

状态原文照存（``Returning Series`` / ``Ended`` / ``Canceled`` / ``In
Production`` …），中文映射留在 ``app.domain.series_ended`` 一处做：这样改判定
不用动数据，也不会把 TMDB 将来新增的取值提前压扁成布尔。

按 tmdb_id 主键而不是 Emby item id：同一部剧在多个 Emby 库里各有一条快照，播出
状态却只有一份。``fetched_at`` 用来做刷新节流，不是展示用的。
"""

import sqlite3
from datetime import datetime, timezone

VERSION = "v52_series_airing_status"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction; a nested
    # `with conn` would commit it early.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tmdb_series_status (
            tmdb_id INTEGER PRIMARY KEY,
            status TEXT,
            fetched_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
