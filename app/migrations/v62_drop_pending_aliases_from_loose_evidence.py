"""把按「正文里撞上」的证据算出来的对照丢掉，让它重算。

``_alias_sources`` 原本把 ``origin.title``——整条 TG 原文——也算进可匹配文本。
《人生复本》的简介里有一句「执着地追逐着创造完美世界的宏伟愿景」，于是它替
《完美世界》声明了一个「第 2 季」，还进了季号对照的证据。

判据现在只认解析出来的作品名了。已经写下的 ``pending`` 行按老口径算的，删掉让
探测作业按新口径重来——``unmapped_publisher_seasons`` 看的是「这一季有没有行」，
行没了自然会被重新排进队列。

**只删 ``pending``**：证据被稀释最影响的就是它（多一条不相干的资源，本来够判的
也会被拉成「两个都说得通」，本来不够的会凭空多出一个方案）。``active`` 是全部
证据逐条对上、且没有次优方案才给的，人点过的 ``applied`` / ``rejected`` 更是不能
碰——人说了算。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v62")
VERSION = "v62_drop_pending_aliases_from_loose_evidence"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    dropped = conn.execute(
        """DELETE FROM season_alias
            WHERE state = 'pending' AND applied_at IS NULL""",
    ).rowcount
    logger.info("%s：%d 条待确认的对照已丢弃，等探测作业按新口径重算", VERSION, dropped)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
