"""Take the old failure note off tasks that have long since moved on.

``transition`` 以前只改状态，不碰失败三件套（``failure_stage`` /
``failure_code`` / ``failure_detail``）和 ``retryable``。于是一集在转存阶段失
败、后来被重试推完全程之后，卡片上会同时出现「确认 Emby 入库」和当初那句「115
未明确确认分享内容」——状态和说明互相打架，还多一个按下去只会报错的「重试」。

代码那一侧已经改成离开 failed 就清空，这里只补历史行：状态不是 failed 的任务，
把这四列归位。纯本地改写，不动状态、不请求任何外部服务，也不碰真正失败的那些
——它们的失败信息正是现在要看的东西。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

VERSION = "v53_clear_stale_failure_notes"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """UPDATE pipeline_task
              SET failure_stage = NULL, failure_code = NULL,
                  failure_detail = NULL, retryable = 0
            WHERE state != 'failed'
              AND (failure_stage IS NOT NULL OR failure_code IS NOT NULL
                   OR failure_detail IS NOT NULL OR COALESCE(retryable, 0) != 0)""",
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
