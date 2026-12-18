"""Persist the actual bounded share listing and project V2 gaps by identity."""
from collections import defaultdict
from dataclasses import asdict
import json
import sqlite3
from pathlib import PurePosixPath
from app.contracts.torrent_manifest import TorrentEvidence
from collections.abc import Callable

from app.application.pipeline_delivery_context import FrozenDeliveryContextV2,validate_episode_bindings
from app.contracts.episode_identity import EpisodeIdentityError,canonical_json,digest,utc_stamp
from app.domain import resource_share_hash, subscription_titles
from .declarations import parse_declarations
from .files import resolve_file_coordinates
from app.services.share_pick import names_work
from app.contracts.episode_source import OriginalFileObservation
from .manual_sources import capture_share_files


def identity_pack_tasks(conn: sqlite3.Connection,subscription_id: str) -> list[dict]:
    rows=conn.execute('''SELECT * FROM pipeline_task WHERE subscription_id=? AND state='waiting_resource'
        AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
        AND media_kind='tv' AND EXISTS(SELECT 1 FROM episode_task_binding b WHERE b.task_id=pipeline_task.id) ORDER BY season,episode,id LIMIT 1001''',(subscription_id,)).fetchall()
    if len(rows)>1000:raise EpisodeIdentityError('identity_manual_task_limit')
    return [dict(row) for row in rows]


def message_identity_gaps(conn: sqlite3.Connection,subscription: dict,url: str,transfer_type: str,gaps: list[dict],
                          torrent: TorrentEvidence | None=None) -> tuple[set[str],list[dict]]:
    """A pasted offline filename is interpreted without creating source records."""
    own=not conn.in_transaction
    if own:conn.execute('BEGIN')
    try:
        tasks=identity_pack_tasks(conn,subscription['id']);identifiers={task['id'] for task in tasks}
        wanted=[gap for gap in gaps if gap['taskId'] in identifiers]
        if not tasks or transfer_type=='share':return identifiers,wanted
        from app.contracts.resources import download_link_filename
        # A magnet display name is editable; it does not establish single-file scope.
        if transfer_type=='magnet' and torrent is None:return identifiers,[]
        filename=PurePosixPath(torrent.main_path).name if torrent else download_link_filename(url)
        if not filename:return identifiers,[]
        try:file=OriginalFileObservation('original-offline-name',filename,torrent.main_size if torrent else None)
        except EpisodeIdentityError:return identifiers,[]
        owner=conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=?',(subscription['tmdb_id'],)).fetchone()
        if owner is None:return identifiers,[]
        titles=work_titles(conn,owner['series_id'])
        if torrent:
            # The main leaf must name this work independently (a matching folder
            # cannot lend its identity to a different show). A folder that itself
            # explicitly names an episode must not contradict the leaf.
            leaf=parse_declarations(filename,file_name=True)
            if len(leaf)!=1:return identifiers,[]
            for part in PurePosixPath(torrent.main_path).parts[:-1]:
                parents=parse_declarations(part)
                if parents and (len(parents)!=1 or parents[0].excluded or
                    parents[0].episodes!=leaf[0].episodes or
                    (parents[0].season is not None and parents[0].season!=leaf[0].season) or
                    not names_work(part,titles)):
                    return identifiers,[]
        matches=resolve_file_coordinates(conn,owner['series_id'],[file],titles)
        if matches[0].state!='resolved':return identifiers,[]
        contexts=[(task,FrozenDeliveryContextV2(**json.loads(task['delivery_context_json']))) for task in tasks]
        validate_episode_bindings(conn,contexts)
        usable={task['id'] for task,context in contexts if matches[0].episode_ids==(context.episode_identity_id,)}
        return identifiers,[gap for gap in wanted if gap['taskId'] in usable]
    finally:
        if own:conn.rollback()


def work_titles(conn: sqlite3.Connection,series_id: str) -> list[str]:
    titles=[]
    for row in conn.execute('''SELECT sub.title,sub.original_title,sub.aliases,sub.tmdb_english_title FROM subscription sub
        JOIN episode_external_series e ON e.tmdb_id=sub.tmdb_id WHERE e.series_id=? AND sub.kind='tv'
        UNION ALL SELECT m.title,m.original_title,NULL,NULL FROM catalog_media m
        JOIN episode_external_series e ON e.tmdb_id=m.tmdb_id WHERE e.series_id=? AND m.media_kind='tv' ''',(series_id,series_id)):
        titles.extend(subscription_titles(dict(row)))
    return [title for title in titles if title]


def save_preview(conn: sqlite3.Connection,subscription: dict,job_id: str,url: str,drive_id: str,
                 files: list[dict],complete: bool,checkpoint: Callable[[],None]) -> list[dict]:
    if not conn.in_transaction:raise RuntimeError('manual_preview_requires_transaction')
    tasks=identity_pack_tasks(conn,subscription['id'])
    if not tasks:return []
    observed=capture_share_files(files)
    owner=conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=?',(subscription['tmdb_id'],)).fetchone()
    if owner is None:raise EpisodeIdentityError('identity_manual_work_not_ready')
    series=owner['series_id']
    matches=resolve_file_coordinates(conn,series,observed,work_titles(conn,series),checkpoint=checkpoint)
    found: dict[str,list[dict]]=defaultdict(list)
    for match in matches:
        if match.state!='resolved' or len(match.episode_ids)!=1:continue
        file=match.file
        found[match.episode_ids[0]].append({'fileId':file.file_id,'name':file.original_relative_path.rsplit('/',1)[-1],
            'path':file.original_relative_path,'size':file.size or 0})
    raw=canonical_json([asdict(file) for file in observed]);stamp=utc_stamp()
    previous=conn.execute('SELECT files_sha256,share_hash,drive_id FROM episode_manual_pack_scan WHERE job_id=?',(job_id,)).fetchone()
    if previous and (previous['files_sha256']!=digest(json.loads(raw)) or previous['share_hash']!=resource_share_hash(url) or previous['drive_id']!=drive_id):
        raise EpisodeIdentityError('identity_manual_scan_changed')
    conn.execute('''INSERT OR IGNORE INTO episode_manual_pack_scan(job_id,subscription_id,series_id,drive_id,share_hash,
        files_json,files_sha256,complete,created_at) VALUES(?,?,?,?,?,?,?,?,?)''',
        (job_id,subscription['id'],series,drive_id,resource_share_hash(url),raw,digest(json.loads(raw)),int(complete),stamp))
    contexts=[(task,FrozenDeliveryContextV2(**json.loads(task['delivery_context_json']))) for task in tasks]
    validate_episode_bindings(conn,contexts)
    result=[]
    for task,context in contexts:
        checkpoint()
        if context.drive_id!=drive_id:raise EpisodeIdentityError('identity_manual_scan_scope_changed')
        options=sorted(found.get(context.episode_identity_id,[]),key=lambda item:(item['path'],item['fileId']))
        one=options[0] if len(options)==1 else None
        result.append({'taskId':task['id'],'season':task['season'],'episode':task['episode'],'title':None,'options':options,
            'fileId':one['fileId'] if one else None,'fileName':one['name'] if one else None,'path':one['path'] if one else None,
            'size':one['size'] if one else 0,'selected':one is not None,'status':'matched' if one else 'identity_review',
            'note':None if one else '存在多个已证明的版本，请选择文件' if options else '原始文件尚不能唯一对应目标身份，请核对编号资料；未按体积或缺集范围推断'})
    return result
