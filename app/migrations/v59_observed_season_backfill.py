"""把已经失败的那批任务里，包自己写的季号补记回资源库。

``record_observed_season`` 只在转存收尾的那一刻触发，而一念永恒那 16 条任务在
它上线之前就已经 ``failed`` 了。于是 ``一念永恒 (2020) 更新至16集`` 至今还记着
第 1 季——标题一个季号都不写，解析兜底记成第 1 季，而包里其实是发布组的
S03E01–E16。第 1 季的订阅照样会再选中它，再转一次 8.5 GB。

这里回头读那批任务的转存清单，用引擎同一份判据
（``domain.observed_season_from_files``）算出包里实际是第几季，走
``_record_observed_season_locked`` 改写 origin 与 binding 的覆盖，并写一条
``resource_classification_event``，让更正在资源库界面上看得见。

**任务本身一个字不动。** 那 16 条重试会重新转同一份包，这里不碰它们的状态。
本地重读数据库里已有的文件名，不打任何外部请求。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime

from app.domain import observed_season_from_files, resource_share_hash
from app.resource_catalog import ResourceCatalog
from app.services.notify import season_line

VERSION = "v59_observed_season_backfill"

logger = logging.getLogger(__name__)


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now().isoformat()
    rows = conn.execute(
        """SELECT task.id AS task_id, task.season, job.discovered_files_json,
                  job.share_hash, job.url
             FROM pipeline_task task
             JOIN transfer_job job ON job.id = task.transfer_job_id
            WHERE task.state = 'failed'
              AND task.failure_code = 'file_not_matched'"""
    ).fetchall()
    catalog = ResourceCatalog(conn)
    corrected: set[str] = set()
    for row in rows:
        share_hash = row["share_hash"] or (
            resource_share_hash(row["url"]) if row["url"] else None
        )
        if not share_hash or str(share_hash) in corrected:
            continue
        try:
            files = json.loads(row["discovered_files_json"] or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(files, list):
            continue
        observed = observed_season_from_files(files, int(row["season"] or 0))
        if not observed:
            continue
        season, episodes = observed
        detail = (
            f"转存回来的文件写着第 {season} 季（{season_line(season, episodes)}），"
            f"本任务要第 {int(row['season'] or 0)} 季；按包里的文件为准更正季号"
        )
        # 走不持事务的那一支：迁移的事务由 ``Database.run_migrations`` 持有。
        if catalog._record_observed_season_locked(str(share_hash), {season: episodes}, detail):
            corrected.add(str(share_hash))
    logger.info("%s：%d 份资源的季号按包里的文件更正", VERSION, len(corrected))
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
