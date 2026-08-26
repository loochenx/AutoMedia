"""Send the episodes parked at 待人工选源 back through selection.

选源规则改了：候选排序已经排出第一名，就一律自动选它，不再要求「候选恰好只有
一条」。规则只写在 ``_search`` 里，而状态机没有从 待人工选源 回到 待检索 的边
（见 ``app/domain.py`` 的 ``TRANSITIONS``），所以改之前就停在那儿的任务享受不
到新规则——它们的候选早就落库了，只是没人去点那一下。

这里把「从未选过源、也从未尝试过转存」的那些退回 待检索，让它们重跑一次选源。
带着尝试次数或已选候选的一条都不动：那是转存失败之后退回来的，自动重选很可能
原地撞上同一个失败。

这是一次纯本地的状态改写，不请求 PanSou、Telegram 或 115：任务回到 待检索 之
后，走的还是原来那条只读本地资源库的检索路径。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

VERSION = "v49_auto_select_parked_tasks"


def apply(conn: sqlite3.Connection) -> None:
    # 库里的时间戳一律是带时区的 UTC，``next_run_at`` 更是要跟 ``acquire_next``
    # 里的 ``iso()`` 直接做字符串比较。写成 ``datetime.now()`` 会落一个不带时区
    # 的本地时间，容器在 UTC+8，比出来就是「八小时之后才可运行」——任务退回去
    # 了，却整整一天不动。
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        """SELECT id, subscription_id FROM pipeline_task
           WHERE state = 'awaiting_selection'
             AND COALESCE(attempt_count, 0) = 0
             AND selected_candidate_id IS NULL
             AND forced_candidate_id IS NULL"""
    ).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE pipeline_task SET state = 'pending_search', next_run_at = ?,
                   lease_until = NULL, updated_at = ? WHERE id = ?""",
            (now, now, row["id"]),
        )
        conn.execute(
            """INSERT INTO pipeline_event
               (id, task_id, subscription_id, stage, from_state, to_state,
                level, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()), row["id"], row["subscription_id"], "search",
                "awaiting_selection", "pending_search", "info",
                "选源改为自动取排序第一名，重新匹配本地资源", now,
            ),
        )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
