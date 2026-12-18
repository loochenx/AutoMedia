"""Message work owns a file-thread connection and the caller's transaction."""
from dataclasses import dataclass
from collections.abc import Callable,Sequence
from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3
import threading

from app.file_work import filesystem_work
from app.job_center.resources_enqueue import enqueue_share_scan
from app.job_center.store import JobStore
from app.pipeline_store import PipelineStore
from app.services.pipeline_intake import MessageIntake
from app.services.message_torrents import read_attachment, require_scope, stored_manifest
from app.services.registered_torrent import registered_torrent_cached
from app.contracts.torrent_manifest import ManifestProvenance, TorrentEvidence
from app.transactions import repository_write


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


class MessageOperationConflict(ValueError):
    """An operation ID already belongs to a different authorization."""


class MessageArchiveExpired(ValueError):
    """An uncommitted archive selection no longer has local verified evidence."""


def read_receipt(conn: sqlite3.Connection, operation_id: str) -> dict | None:
    row = conn.execute("SELECT response FROM resource_command WHERE id=?", ("intake:" + operation_id,)).fetchone()
    return json.loads(row["response"]) if row else None


def commit_with_receipt(
    conn: sqlite3.Connection, service: MessageIntake, text: str, selections: Sequence[dict], operation_id: str, *, torrent: TorrentEvidence | None=None,
    registered_archive: bool = False,
) -> dict:
    if registered_archive:
        if (torrent is not None or len(selections) != 1 or not selections[0].get("torrentFingerprint")
                or selections[0].get("action") != "offline_download" or len(selections[0].get("taskIds") or []) != 1):
            raise ValueError("请单独确认一个归档种子和一集正片")
    elif torrent is not None:
        require_scope(text, selections, torrent)
    key = "intake:" + operation_id
    # Store a digest rather than pasted message text, provider links, or access codes.
    scope = [text, selections] if not registered_archive else [text, selections, "registered_archive"]
    digest = sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with repository_write(conn):
        existing = conn.execute("SELECT digest,response FROM resource_command WHERE id=?", (key,)).fetchone()
        if existing:
            if existing["digest"] != digest:
                raise MessageOperationConflict("这次授权的范围已变更，请核对原操作")
            return json.loads(existing["response"])
        origin: ManifestProvenance = "user_upload_v1" if torrent is not None else "unknown"
        if registered_archive:
            origin = "registered_archive"
            cached = registered_torrent_cached(selections[0]["subscriptionId"], selections[0]["url"])
            if not cached:
                raise MessageArchiveExpired("归档核对已失效，本次未提交。请重新预览。")
            torrent = read_attachment(text, cached)
        elif torrent is None and len(selections) == 1 and selections[0].get("torrentFingerprint"):
            # Resolve again under the write lock; a preview is not a lease or consent.
            found = stored_manifest(conn, text, [str(selections[0].get("subscriptionId") or "")])
            torrent = found[0] if found else None
            if found:
                origin = found[1]
        require_scope(text, selections, torrent)
        response = (service.commit_message_links(text, selections, torrent=torrent, manifest_origin=origin)
                    if torrent else service.commit_message_links(text, selections))
        conn.execute(
            "INSERT INTO resource_command VALUES(?,?,?,?)",
            (key, digest, json.dumps(response), datetime.now(timezone.utc).isoformat()),
        )
        return response


async def message_work_async(conn: sqlite3.Connection,text: str, *, subscription_ids: Sequence[str] | None=None,
                             selections: Sequence[dict] | None=None, operation_id: str | None=None,
                             torrent_metadata: str | None=None, registered_archive: bool=False) -> dict:
    if registered_archive and (not operation_id or torrent_metadata is not None or selections is None):
        raise ValueError("请从归档重新预览后单独确认下载")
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
            torrent=read_attachment(text,torrent_metadata)
            if torrent is not None and selections is not None and not operation_id:
                raise ValueError("请在核对种子后单独确认下载")
            service=_intake(own,checkpoint)
            if subscription_ids is not None:
                own.execute('PRAGMA query_only=ON');own.execute('BEGIN')
                found = stored_manifest(own, text, subscription_ids) if torrent is None else None
                evidence = found[0] if found else torrent
                result=service.preview_message_links(text,subscription_ids,**({"torrent":evidence} if evidence else {}))
                if found:
                    # Never expose a cached filename for an unrelated work with a similar title.
                    for row in result["rows"]:
                        if row.get("matches") and row.get("torrentScope"):
                            row["torrentScope"]["evidenceSource"] = found[1]
                        elif "torrentScope" in row:
                            row.pop("torrentScope")
            else:
                assert selections is not None
                result = (
                    commit_with_receipt(own, service, text, selections, operation_id, torrent=torrent,
                                        registered_archive=registered_archive)
                    if operation_id else service.commit_message_links(text, selections)
                )
            checkpoint();return result
        finally:own.rollback();own.set_progress_handler(None,0)
    return await filesystem_work(conn,lambda:None,execute)
