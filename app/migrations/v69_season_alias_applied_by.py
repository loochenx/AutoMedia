"""判定确凿就直接生效，并记下「这是谁决定的」。

从前算出对照只写 ``state='active'``，``applied_at`` 留空等人再点一次「应用到资源
库」。那道确认在界面还摆着证据的时候讲得通；证据按用户要求撤掉之后，它变成了「请你
确认一个看不见的东西」——上线至今拦下的模棱两可判定是 0 条，却卡着 4 条已经判死的
对照，害得《沧元图》标着第 2/3 季的资源一条都翻不动。

于是判定确凿（``decide`` 的 active 档：每条证据都在 7 天内，且没有第二个说得通的
方案）就直接生效，人指定的条目也直接生效。**但护栏要跟着从「先写的说了算」改成
「人说了算」**，否则自动生效的行会把机器自己的判定钉死，下次拿到新证据再也改不动。
``applied_by`` 就是这条护栏的依据：``user`` 的行探测永不覆盖，``auto`` 的行可以被
新证据刷新。

回填按 ``source`` 判断谁决定的。这里有一处已知的粗糙：``record`` 写 source 时
``"tmdb_sibling" if candidate.source_tmdb_id else source``，所以「自动探测挑中了
同族候选」也会写成 ``tmdb_sibling``，会被这里误记成 ``user``。代价是那种行以后不
再被探测覆盖——**方向是保守的**，且生产上现在没有这种行。

**只写 ``applied_at`` 和 ``applied_by`` 两列**，``state`` 与分段坐标一个不碰。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v69")
VERSION = "v69_season_alias_applied_by"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    try:
        conn.execute("ALTER TABLE season_alias ADD COLUMN applied_by TEXT")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
        logger.info("%s: applied_by 已存在，跳过建列", VERSION)

    # 已经生效的行：谁决定的照 source 判，别把它们的 applied_at 动一下。
    conn.execute(
        """UPDATE season_alias
              SET applied_by = CASE
                    WHEN source = 'tmdb_sibling' AND source_tmdb_id IS NOT NULL
                    THEN 'user' ELSE 'auto' END
            WHERE applied_at IS NOT NULL AND applied_by IS NULL""",
    )
    # 算出来了却卡着没应用的：一次性放行，这正是撤掉那道确认的意思。
    cursor = conn.execute(
        """UPDATE season_alias
              SET applied_at = ?, updated_at = ?,
                  applied_by = CASE
                    WHEN source = 'tmdb_sibling' AND source_tmdb_id IS NOT NULL
                    THEN 'user' ELSE 'auto' END
            WHERE state = 'active' AND applied_at IS NULL""",
        (now, now),
    )
    logger.info("%s: %d 段对照补记为已生效", VERSION, cursor.rowcount)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
