"""Message work owns a file-thread connection and the caller's transaction."""
from dataclasses import dataclass
from collections.abc import Callable,Sequence
import sqlite3
import threading

from app.file_work import filesystem_work
from app.job_center.resources_enqueue import enqueue_share_scan
from app.job_center.store import JobStore
from app.pipeline_store import PipelineStore
from app.services.pipeline_intake import MessageIntake


@dataclass(frozen=True)
class MessageScanQueue:
    enqueue_share_scan: Callable[[str,str,str],dict]


def _intake(own: sqlite3.Connection,checkpoint: Callable[[],None]) -> MessageIntake:
    def subscription(identifier: str) -> dict:
        row=own.execute('SELECT * FROM subscription WHERE id=?',(identifier,)).fetchone()
        if row is None:raise KeyError(identifier)
        return dict(row)
    def pack_gaps(identifier: str) -> list[dict]:
        rows=own.execute('''SELECT t.id taskId,t.season,t.episode,c.title FROM pipeline_task t
            LEFT JOIN tmdb_episode_cache c ON c.tmdb_id=t.tmdb_id AND c.season=t.season AND c.episode=t.episode
            WHERE t.subscription_id=? AND t.state='waiting_resource' AND t.season IS NOT NULL AND t.episode IS NOT NULL
              AND t.delivery_hold_reason IS NULL AND t.episode_hold_reason IS NULL ORDER BY t.season,t.episode LIMIT 1001''',(identifier,)).fetchall()
        if len(rows)>1000:raise ValueError('这条订阅的待补集任务达到上限，请缩小范围')
        return [dict(row) for row in rows]
    def movie_gap(identifier: str) -> dict | None:
        if subscription(identifier)['kind']!='movie':return None
        row=own.execute('''SELECT id taskId,0 season,0 episode,title FROM pipeline_task WHERE subscription_id=?
            AND state='waiting_resource' AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL ORDER BY created_at LIMIT 1''',(identifier,)).fetchone()
        return dict(row) if row else None
    queue=MessageScanQueue(lambda identifier,url,source:enqueue_share_scan(JobStore(own),subscription(identifier),url,source))
    return MessageIntake(own,PipelineStore(own),subscription,movie_gap,pack_gaps,lambda:queue,checkpoint=checkpoint)


async def message_work_async(conn: sqlite3.Connection,text: str, *, subscription_ids: Sequence[str] | None=None,
                             selections: Sequence[dict] | None=None) -> dict:
    if conn.in_transaction:raise RuntimeError('message_work_requires_idle_owner')
    if len(text.encode())>131072:raise ValueError('消息内容过长，请分批预览')
    if (subscription_ids is None)==(selections is None):raise ValueError('请选择预览或提交')
    if subscription_ids is not None and not 1<=len(subscription_ids)<=100:raise ValueError('一次最多选择 100 条订阅')
    if selections is not None and (not 1<=len(selections)<=100 or sum(len(item.get('taskIds') or []) for item in selections)>1000):
        raise ValueError('一次最多提交 100 条链接和 1000 个任务')
    def execute(own: sqlite3.Connection,stop: threading.Event) -> dict:
        def checkpoint():
            if stop.is_set():raise InterruptedError('message_work_cancelled')
        own.set_progress_handler(lambda:int(stop.is_set()),1000)
        try:
            service=_intake(own,checkpoint)
            if subscription_ids is not None:
                own.execute('PRAGMA query_only=ON');own.execute('BEGIN')
                result=service.preview_message_links(text,subscription_ids)
            else:
                assert selections is not None
                result=service.commit_message_links(text,selections)
            checkpoint();return result
        finally:own.rollback();own.set_progress_handler(None,0)
    return await filesystem_work(conn,lambda:None,execute)
