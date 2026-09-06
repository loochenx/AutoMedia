"""观测到的季集单独存一列，别再被标题解析碾掉。

``record_observed_season`` 写得没错，但它和标题解析共用 ``structured_season``
那一组列，而解析每次重新入库都重跑一遍。生产库里的现场：

* 09-05 13:10 转存回来对不上，止血把《一念永恒 (2020) 更新至16集》更正成第 3 季；
* 09-06 02:07 另一个频道转发同一个分享，新 origin 天生带着标题解析的第 1 季；
* 09-06 02:10 16 条任务又转了一遍同一份 8.5 GB，又对不上，又更正了一次；
* 09-06 02:42 两条 origin 双双重新入库，``ingest`` 的 upsert 把第 3 季碾回第 1 季；
* 09-06 02:42–02:43 16 条任务第三次提交转存，被 115 以 4200045 挡下。

这里给 ``resource_origin`` 加 ``observed_coverage_json`` / ``observed_at`` /
``observed_source``：观测另存一份，``ingest`` 收尾时由
``_apply_observed_coverage_locked`` 重新压回解析结果上。

回填不走 v59 那条「失败任务 join 转存单」的路——那 16 条任务已经被重试过，
``transfer_job_id`` 换成了新的空单，老的文件清单不再挂在任何任务上。改成直接扫
``transfer_job`` 自己的清单，按分享去重，**只在文件写的季号和资源库记的不一致时
才动**。生产库上跑过：71 份分享里 43 份一致、19 份说不清、8 份资源已不在库，
分歧的只有一念永恒这一份。

本地重读数据库里已有的文件名，不打任何外部请求。**任务本身一个字不动**——那 16
条重试会重新转同一份包。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone

from app.domain import observed_season_from_files
from app.resource_catalog import ResourceCatalog
from app.services.notify import season_line

VERSION = "v64_origin_observed_coverage"

logger = logging.getLogger(__name__)


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction.
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(resource_origin)")}
    for column in ("observed_coverage_json", "observed_at", "observed_source"):
        if column not in columns:
            conn.execute(f"ALTER TABLE resource_origin ADD COLUMN {column} TEXT")

    latest = {}
    for row in conn.execute(
        """SELECT share_hash, discovered_files_json FROM transfer_job
            WHERE COALESCE(share_hash, '') != ''
              AND COALESCE(discovered_files_json, '') NOT IN ('', '[]')
            ORDER BY submitted_at"""
    ).fetchall():
        latest[str(row["share_hash"])] = row["discovered_files_json"]

    catalog = ResourceCatalog(conn)
    corrected = 0
    for share_hash, payload in latest.items():
        try:
            files = json.loads(payload or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(files, list):
            continue
        # 这里不排除任何一季：要判的是「文件写的季号和资源库记的对不对得上」，
        # 而不是「和某一条任务要的对不对得上」。
        observed = observed_season_from_files(files, 0)
        if not observed:
            continue
        season, episodes = observed
        current = conn.execute(
            """SELECT origin.structured_season FROM resource_item item
                 JOIN resource_origin origin ON origin.resource_id = item.id
                WHERE item.share_hash = ?
                ORDER BY origin.structure_confidence DESC, origin.trust_score DESC
                LIMIT 1""",
            (share_hash,),
        ).fetchone()
        if current is None:
            continue
        declared = int(current["structured_season"] or 0)
        if declared == season:
            continue
        detail = (
            f"转存回来的文件写着第 {season} 季（{season_line(season, episodes)}），"
            f"资源库记的是第 {declared} 季；按包里的文件为准更正季号，"
            f"这一份另存一处，重新入库不再覆盖"
        )
        # 走不持事务的那一支：迁移的事务由 ``Database.run_migrations`` 持有。
        if catalog._record_observed_season_locked(share_hash, {season: episodes}, detail):
            corrected += 1
    logger.info(
        "%s：%d 份分享的季号按包里的文件更正，并另存为观测", VERSION, corrected
    )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
