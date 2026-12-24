from __future__ import annotations
import sqlite3
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.domain import (
    SETTLED_STATE_SQL,
    TaskState,
    advancing_events,
    canonical_share_url,
)

from app.retry_after import MAX_RETRY_AFTER, delta_seconds
from app.pipeline_store.common import utcnow, iso


class PipelineStoreEvents:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def events(self, task_id: str) -> List[Dict[str, Any]]:
        return self._render_events(task_id, self._event_rows(task_id))

    def progress_events(self, task_id: str) -> List[Dict[str, Any]]:
        """The timeline as the detail page reads it: only where the task moved.

        The full log is the audit trail and stays available; this is the part
        worth reading.  The filter runs on the raw cursor so a task that waited
        a month never builds the rows it is about to throw away.
        """
        return self._render_events(task_id, advancing_events(self._event_rows(task_id)))

    def _event_rows(self, task_id: str) -> Any:
        return self.conn.execute(
            "SELECT * FROM pipeline_event WHERE task_id = ? ORDER BY created_at ASC",
            (task_id,),
        )

    def _render_events(self, task_id: str, rows: Any) -> List[Dict[str, Any]]:
        transfer = self.conn.execute(
            """SELECT transfer.url AS transfer_url,
                      candidate.url AS candidate_url,
                      candidate.resource_id,
                      candidate.share_hash,
                      item.share_url AS resource_url,
                      origin.access_code
                 FROM pipeline_task task
               LEFT JOIN transfer_job transfer ON transfer.id = task.transfer_job_id
               LEFT JOIN resource_candidate candidate
                 ON candidate.id = task.selected_candidate_id
               LEFT JOIN resource_item item ON item.id = candidate.resource_id
               LEFT JOIN resource_origin origin ON origin.id = candidate.origin_id
               WHERE task.id = ?""",
            (task_id,),
        ).fetchone()
        transfer_url = str(transfer["transfer_url"] or "") if transfer else ""
        source_url = ""
        access_code = None
        resource_id = None
        share_hash = None
        if transfer:
            source_url = str(
                transfer["resource_url"] or transfer["candidate_url"] or transfer_url or ""
            )
            resource_id = transfer["resource_id"]
            share_hash = transfer["share_hash"]
            access_code = str(transfer["access_code"] or "") or None
            source_url = canonical_share_url(
                source_url,
                access_code or transfer_url,
            )
        return [
            {
                **dict(row),
                "detail": self._legacy_transfer_detail(row["detail"], source_url),
                "shareUrl": source_url or None,
                "accessCode": access_code,
                "resourceId": resource_id,
                "shareHash": share_hash,
            }
            for row in rows
        ]

    @staticmethod
    def _legacy_transfer_detail(detail: Optional[str], transfer_url: str) -> Optional[str]:
        """Render old event wording and replace stale embedded share links."""
        if not detail:
            return detail
        magnet = transfer_url.lower().startswith("magnet:")
        if detail == "115 正在下载资源，下载完成后将继续处理":
            return (
                "115 正在离线下载磁力资源，下载完成后将继续处理"
                if magnet
                else "115 正在转存分享资源，转存完成后将继续处理"
            )
        if detail in {
            "已加入覆盖该集的共享季包转存，等待稳定后自动分发",
            "已加入整季转存，下载完成后将自动处理本集",
        }:
            return (
                "已加入整季离线下载，下载完成后将自动处理本集"
                if magnet
                else "已加入整季转存，转存完成后将自动处理本集"
            )
        if detail in {"转存文件已确认稳定", "转存已稳定"}:
            return "下载完成，已找到匹配文件" if magnet else "转存完成，已找到匹配文件"
        if detail.startswith("转存已稳定，但未找到"):
            return detail.replace("转存已稳定", "下载完成" if magnet else "转存完成", 1)
        if transfer_url:
            # Historical PanSou titles embedded the provider URL.  Keep the
            # event text readable, but make its link agree with the current
            # catalog alias instead of the stale host saved at selection time.
            import re

            detail = re.sub(
                r"https?://(?:www\.)?(?:115\.com|115\.cn|115cdn\.com|115cdn\.cn|115p\.com|anxia\.com)/s/[^\s，。；;]+",
                transfer_url,
                detail,
                flags=re.IGNORECASE,
            )
        return detail

    def last_event_detail(self, task_id: str) -> str:
        """这条任务时间线上最后一句话。走 (task_id, created_at DESC) 索引。"""

        row = self.conn.execute(
            """SELECT detail FROM pipeline_event WHERE task_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return str(row["detail"] or "") if row else ""

    def _add_event_locked(
        self,
        task_id: Optional[str],
        subscription_id: Optional[str],
        stage: str,
        from_state: Optional[str],
        to_state: Optional[str],
        detail: str,
        level: str = "info",
    ) -> None:
        self.conn.execute(
            """INSERT INTO pipeline_event
               (id, task_id, subscription_id, stage, from_state, to_state,
                level, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                task_id,
                subscription_id,
                stage,
                from_state,
                to_state,
                level,
                detail,
                iso(),
            ),
        )

    def ingest_notices_due(
        self,
        quiet_seconds: int = 120,
        max_hold_seconds: int = 600,
    ) -> List[List[Dict[str, Any]]]:
        """还没播报过的入库任务，按作品分组，只交出已经安静下来的那几组。

        一部作品的集是成批到的——生产库里同一部作品相邻两集的完成间隔有
        106/112 次落在 60 秒内，再往上直接跳到 6 分半，中间是空的。所以
        「这一批到齐了」的判据就是它安静了：最后一集入库满 ``quiet_seconds``
        才播报，还在往里掉集就再等一轮。

        ``max_hold_seconds`` 是兜底。万一哪部作品一直以略短于静默窗的节奏
        滴入，这一批不能就此永远攒下去。真实数据上它不会触发。
        """
        quiet = iso(utcnow() - timedelta(seconds=quiet_seconds))
        hold = iso(utcnow() - timedelta(seconds=max_hold_seconds))
        state = TaskState.COMPLETED.value
        groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for row in self.conn.execute(
            """SELECT * FROM pipeline_task
                WHERE state = ? AND notified_at IS NULL AND notice_attempted_at IS NULL AND history_hidden_at IS NULL
                  AND completion_policy IN ('legacy_emby','legacy_dual','asset_delivery_v1')
                  AND (completion_policy!='asset_delivery_v1' OR asset_delivery_status='delivered')
                  AND NOT EXISTS (SELECT 1 FROM telegram_notice_backoff WHERE retry_at > ?)
                  AND subscription_id IN (
                      SELECT subscription_id FROM pipeline_task
                       WHERE state = ? AND notified_at IS NULL AND notice_attempted_at IS NULL AND history_hidden_at IS NULL
                       GROUP BY subscription_id
                      HAVING MAX(updated_at) <= ? OR MIN(updated_at) <= ?
                  )
                ORDER BY subscription_id, season, episode""",
            (state, iso(), state, quiet, hold),
        ).fetchall():
            groups.setdefault((row["subscription_id"], row["completion_policy"]), []).append(
                dict(row)
            )
        return list(groups.values())

    def claim_ingest_notice(self, ids: Sequence[str]) -> None:
        slots = ", ".join("?" for _ in ids)
        with self.conn:
            claimed = self.conn.execute(
                f"""UPDATE pipeline_task SET notice_attempted_at = ?
                    WHERE id IN ({slots}) AND notified_at IS NULL AND notice_attempted_at IS NULL
                    AND NOT EXISTS (SELECT 1 FROM telegram_notice_backoff WHERE retry_at > ?)""",
                (iso(), *ids, iso()),
            )
            if claimed.rowcount != len(ids):
                raise RuntimeError("入库通知批次已更改")

    def bound_notice_backoff(self) -> None:
        """Repair deadlines left by older versions before the scheduler starts."""
        limit = iso(utcnow() + timedelta(seconds=MAX_RETRY_AFTER))
        with self.conn:
            self.conn.execute("UPDATE telegram_notice_backoff SET retry_at = ? WHERE retry_at > ?", (limit, limit))

    def defer_ingest_notice(self, ids: Sequence[str], seconds: int) -> None:
        slots = ", ".join("?" for _ in ids)
        retry_at = iso(utcnow() + timedelta(seconds=delta_seconds(seconds) or 60))
        with self.conn:
            self.conn.execute(f"UPDATE pipeline_task SET notice_attempted_at = NULL WHERE id IN ({slots})", ids)
            self.conn.execute(
                """INSERT INTO telegram_notice_backoff VALUES (1, ?)
                   ON CONFLICT(id) DO UPDATE SET retry_at = MAX(retry_at, excluded.retry_at)""", (retry_at,),
            )

    def mark_ingest_notified(self, task_ids: Sequence[str]) -> int:
        """已送达或已按配置跳过。

        通知开关关着的时候也标。否则等哪天打开，攒了几个月的历史会被当成新
        消息一次涌出来，而那正是 v57 回填已经挡过一次的事。
        """
        ids = [str(value) for value in task_ids]
        if not ids:
            return 0
        slots = ", ".join("?" for _ in ids)
        with self.conn:
            return self.conn.execute(
                f"UPDATE pipeline_task SET notified_at = ? WHERE id IN ({slots})",
                (iso(), *ids),
            ).rowcount

    def prune_task_events(self, days: int) -> int:
        """删掉过了保留期的任务时间线。``days <= 0`` 表示永久保留。

        两条限制缺一不可：

        * 只删**已终结**任务（入库 / 收编 / 取消）的事件。一个还在跑的任务，
          它的时间线就是排查现场——按时间一刀切会把卡了 40 天的任务的头 10 天
          删掉，而那 10 天正是它卡住的原因。
        * 任务行本身一行不动。它是媒体履历（状态、云端路径、入库时间），
          这里丢掉的只是它的分步过程。
        """
        if days <= 0:
            return 0
        cutoff = iso(utcnow() - timedelta(days=days))
        with self.conn:
            return self.conn.execute(
                f"""DELETE FROM pipeline_event
                     WHERE created_at < ?
                       AND task_id IN (
                           SELECT id FROM pipeline_task
                            WHERE state IN {SETTLED_STATE_SQL}
                       )""",
                (cutoff,),
            ).rowcount

    def prune_link_health(self) -> int:
        cutoff = iso(utcnow() - timedelta(days=30))
        with self.conn:
            result = self.conn.execute(
                "DELETE FROM resource_link_health WHERE expires_at IS NOT NULL AND expires_at < ?",
                (cutoff,),
            )
        return result.rowcount

    def save_pansou_runtime(self, **values: Any) -> None:
        columns = {"id": 1, **values}
        names = ", ".join(columns)
        slots = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{key}=excluded.{key}" for key in columns if key != "id")
        with self.conn:
            self.conn.execute(
                f"INSERT INTO pansou_runtime_state ({names}) VALUES ({slots}) ON CONFLICT(id) DO UPDATE SET {updates}",
                tuple(columns.values()),
            )

    def pansou_runtime(self) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM pansou_runtime_state WHERE id = 1").fetchone()
        return dict(row) if row else {}
