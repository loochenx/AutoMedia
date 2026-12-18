"""Bounded manual receive preparation; no provider calls or shared connection."""
from collections.abc import Callable,Sequence
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import threading

from app.application.pipeline_delivery_context import FrozenDeliveryContext,FrozenDeliveryContextV2,validate_delivery_context
from app.config import AppConfig
from app.contracts.episode_identity import EpisodeIdentityError
from app.db import CloudDriveRepo
from app.file_work import filesystem_work
from app.pipeline_store import PipelineStore
from app.transactions import repository_write
from .manual_sources import attach_manual_source,load_trusted_pack


def commit_prepared_pack(conn: sqlite3.Connection,tasks: list[dict],contexts: list[FrozenDeliveryContext],url: str,
                         chosen: Sequence[dict],checkpoint: Callable[[],None]=lambda:None) -> dict:
    if not tasks or len(tasks)!=len(chosen) or len(tasks)!=len(contexts):raise ValueError('没有选择任何一集')
    if (any(not isinstance(context,FrozenDeliveryContextV2) for context in contexts)
            or len({(context.drive_id,context.transfer_target_dir) for context in contexts})!=1):
        raise ValueError('所选任务的冻结账户、目录或上下文不同，请分开补集')
    with repository_write(conn):
        try:
            listing=load_trusted_pack(conn,tasks[0],url)
            for item,task in zip(chosen,tasks,strict=True):
                checkpoint()
                current=conn.execute('SELECT delivery_context_json FROM pipeline_task WHERE id=?',(task['id'],)).fetchone()
                if current is None or current['delivery_context_json']!=task['delivery_context_json']:
                    raise EpisodeIdentityError('identity_manual_scan_scope_changed')
                file=listing.files.get(item['fileId'])
                if file is None:raise EpisodeIdentityError('identity_manual_file_not_observed')
                attach_manual_source(conn,task['id'],listing.url,file.original_relative_path,scan_job_id=listing.job_id,file=file)
            transfer=PipelineStore(conn).create_manual_transfer(listing.url,contexts[0].drive_id,contexts[0].transfer_target_dir,
                [item['taskId'] for item in chosen],[item['fileId'] for item in chosen])
            checkpoint()
        except EpisodeIdentityError as exc:
            raise ValueError('原始文件或编号资料尚未通过身份核对，请重新扫描并确认来源；未提交转存') from exc
    return {'transferId':transfer['id'],'targetDir':contexts[0].transfer_target_dir,'episodeCount':len(chosen),
            'fileCount':len(transfer.get('selected_file_ids') or [])}


def pack_operation_receipt(conn: sqlite3.Connection, subscription_id: str, operation_id: str) -> dict | None:
    row = conn.execute(
        "SELECT response FROM resource_command WHERE id=?", (f"pack:{subscription_id}:{operation_id}",),
    ).fetchone()
    return json.loads(row["response"]) if row else None


def _pack_request(receipt_id: str | None, url: str, selections: Sequence[dict]) -> tuple[str, str] | None:
    if not receipt_id:
        return None
    # Browser fileName has no authority. Only the actual selection and submitted URL bind the command.
    chosen = sorted((str(item["taskId"]), str(item["fileId"])) for item in selections)
    digest = sha256(json.dumps([url, chosen], separators=(",", ":")).encode()).hexdigest()
    return receipt_id, digest


def _previous_pack(conn: sqlite3.Connection, command: tuple[str, str] | None) -> dict | None:
    if command:
        row = conn.execute("SELECT digest,response FROM resource_command WHERE id=?", (command[0],)).fetchone()
        if row:
            if row["digest"] != command[1]:
                raise ValueError("本次补集授权已绑定其他文件，请核对原请求")
            return json.loads(row["response"])
    return None


async def commit_identity_pack_async(conn: sqlite3.Connection,config: AppConfig,subscription_id: str,url: str,
                                     selections: Sequence[dict],signing_key_path: Path, *,
                                     operation_id: str | None=None) -> dict:
    if conn.in_transaction:raise RuntimeError('manual_command_requires_idle_owner')
    if not 1<=len(selections)<=1000 or len({item['taskId'] for item in selections})!=len(selections):
        raise ValueError('请选择至多 1000 项不同的任务')
    frozen_config=deepcopy(config)
    command = _pack_request(f"pack:{subscription_id}:{operation_id}" if operation_id else None, url, selections)
    def execute(own: sqlite3.Connection,stop: threading.Event) -> dict:
        def checkpoint():
            if stop.is_set():raise InterruptedError('manual_commit_cancelled')
        own.set_progress_handler(lambda:int(stop.is_set()),1000)
        try:
            own.execute('BEGIN')
            if previous := _previous_pack(own, command):
                return previous
            by_id={row['id']:dict(row) for row in own.execute('SELECT * FROM pipeline_task WHERE id IN(SELECT value FROM json_each(?))',
                (json.dumps([item['taskId'] for item in selections]),))}
            tasks=[by_id[item['taskId']] for item in selections]
            if any(task['subscription_id']!=subscription_id for task in tasks):raise ValueError('所选任务不属于这条订阅')
            drives=CloudDriveRepo(own).fetch_all()
            contexts=[]
            for task in tasks:
                checkpoint()
                context=validate_delivery_context(own,frozen_config,drives,task,signing_key_path=signing_key_path)
                if context is None:raise ValueError('历史任务仅供查阅，请通过当前订阅创建任务')
                contexts.append(context)
            own.rollback();checkpoint()
            # Mount/key reads above do not hold a write lock. Frozen contexts
            # are checked again under the write transaction before enqueue.
            if command is None:
                return commit_prepared_pack(own,tasks,contexts,url,selections,checkpoint)
            with repository_write(own):
                if previous := _previous_pack(own, command):
                    return previous
                result = commit_prepared_pack(own,tasks,contexts,url,selections,checkpoint)
                own.execute("INSERT INTO resource_command VALUES(?,?,?,?)",
                            (*command, json.dumps(result), datetime.now(timezone.utc).isoformat()))
                return result
        finally:own.rollback();own.set_progress_handler(None,0)
    return await filesystem_work(conn,lambda:None,execute)
