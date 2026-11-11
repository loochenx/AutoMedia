"""季号对照的证据里，别把整条 TG 原文连分享链接一起留着。

``season_alias.evidence_json`` 的每条 match 原本存 ``resource_origin.title``，
那是整条 TG 消息——第一行之后是简介、几家网盘的分享链接和提取码。这份证据会
原样渲染到订阅详情页，等于给分享码开了第二个落点。

``evidence_label`` 已经改成只留第一行、砍掉链接起点之后的一切。这里把 v60 之后
已经写下的那几行按同一把尺子重写一遍，**只动 match 里的 ``title``**，判定结果、
偏移、状态、``applied_at`` 一个字不碰。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone

from app.resource_catalog import evidence_label


logger = logging.getLogger("db.migration.v61")
VERSION = "v61_season_alias_evidence_label"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    cleaned = 0
    rows = conn.execute(
        "SELECT id, evidence_json FROM season_alias WHERE evidence_json IS NOT NULL"
    ).fetchall()
    for row in rows:
        try:
            evidence = json.loads(row["evidence_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        matches = evidence.get("matches")
        if not isinstance(matches, list):
            continue
        touched = False
        for match in matches:
            if not isinstance(match, dict):
                continue
            label = evidence_label(match.get("title"))
            if label != match.get("title"):
                match["title"] = label
                touched = True
        if not touched:
            continue
        conn.execute(
            "UPDATE season_alias SET evidence_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(evidence, ensure_ascii=False), now, row["id"]),
        )
        cleaned += 1
    logger.info("%s：%d 条对照的证据标题已收窄到第一行", VERSION, cleaned)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
