"""Resolve received files off the event loop, then settle facts atomically.

This boundary reads the consumed permit's original declaration. A changed
caption cannot rewrite an already received file's provenance. Current finite
indices and frozen native output must still agree before organizing it.
"""
from __future__ import annotations

from collections.abc import Callable
import json
from app.application.acquisition import physical_root
import sqlite3
import threading

from app.contracts.episode_identity import EpisodeIdentityError, utc_stamp
from app.contracts.episode_source import ObservedFileMatch
from app.application.pipeline_delivery_context import FrozenDeliveryContextV2, validate_episode_binding, frozen_output_task
from app.domain import TaskState
from app.domain import resource_share_hash,transfer_type_for_url
from app.file_work import filesystem_work
from app.pipeline_store import PipelineStore
from .files import (
    MAX_FILE_OBSERVATION_BYTES, attach_task_file_evidence, capture_original_files,
    record_acquisition_conflict, record_original_observation, resolve_original_files,
    assert_task_file_evidence,
)
from .season_guard import CROSS_SEASON
from .submission import received_submission
from .source_store import EpisodeSourceStore
from .torrent_scope import from_statement
from .store import EpisodeIdentityStore


def validated_output_task(conn: sqlite3.Connection,task: dict) -> dict:
    """Validate the mapping and original file inside a caller's snapshot."""
    value=json.loads(task.get('delivery_context_json') or '{}')
    if task['media_kind'] == 'tv':
        if not conn.in_transaction:
            raise RuntimeError('identity_output_requires_snapshot')
        context=FrozenDeliveryContextV2(**value)
        validate_episode_binding(conn,task,context)
        assert_task_file_evidence(conn,task['id'])
    return frozen_output_task(task)


def original_received_transfer(conn: sqlite3.Connection, task: dict, *, require_complete: bool = True) -> sqlite3.Row:
    transfer=conn.execute('''SELECT t.* FROM transfer_job t
        JOIN delivery_reservation r ON r.transfer_job_id=t.id
        JOIN delivery_reservation_claim c ON c.reservation_id=r.id
        JOIN transfer_job_task link ON link.transfer_job_id=t.id AND link.task_id=c.task_id
        WHERE t.id=? AND r.id=? AND c.task_id=? AND c.state='active' ''',
        (task.get('transfer_job_id'),task.get('delivery_reservation_id'),task['id'])).fetchone()
    context=json.loads(task['delivery_context_json'])
    if (transfer is None or transfer['drive_id']!=context['drive_id']
            or transfer['target_dir']!=context['transfer_target_dir']
            or require_complete and (transfer['state']!='completed' or transfer['receive_phase']!='completed')):
        raise EpisodeIdentityError('original_file_transfer_scope_changed')
    return transfer


def _resolve_received_conflict(conn: sqlite3.Connection, task_id: str, episode_id: str, observation_id: str) -> None:
    # A positive proof can close only the conflict for this original acquisition.
    current=conn.execute('''SELECT c.*,prior.statement_id FROM episode_original_file_observation latest
        JOIN episode_acquisition_conflict c ON c.resource_id=latest.resource_id AND c.episode_id=? AND c.state='open'
        JOIN episode_original_file_observation prior ON prior.id=c.observation_id
        WHERE latest.id=? AND prior.transfer_job_id=latest.transfer_job_id''',(episode_id,observation_id)).fetchone()
    if current is None:
        raise EpisodeIdentityError('original_file_conflict_changed')
    conn.execute('''UPDATE episode_acquisition_conflict SET state='resolved',revision=revision+1,updated_at=?
        WHERE resource_id=? AND episode_id=?''',(utc_stamp(),current['resource_id'],episode_id))
    series_id=conn.execute('SELECT series_id FROM episode_source_statement WHERE id=?',(current['statement_id'],)).fetchone()[0]
    EpisodeIdentityStore(conn).record_event(series_id,'acquisition_conflict_resolved',{
        'taskId':task_id,'episodeId':episode_id,'previousObservationId':current['observation_id'],
        'confirmedObservationId':observation_id,'previousRevision':current['revision'],
    })


def _received_manifest(transfer: sqlite3.Row) -> list[dict]:
    raw = transfer["discovered_files_json"] or "[]"
    if len(raw.encode()) > MAX_FILE_OBSERVATION_BYTES:
        raise EpisodeIdentityError("original_file_limit")
    files = json.loads(raw)
    if not isinstance(files, list) or any(not isinstance(file, dict) for file in files):
        raise EpisodeIdentityError("original_file_evidence_corrupt")
    return files


def _complete_manifest(transfer: sqlite3.Row, selected_ids: tuple[str, ...]) -> bool:
    # An exhaustive listing of a selected subset cannot prove whole-pack absence.
    result = json.loads(transfer["submit_result_json"] or "{}")
    return isinstance(result, dict) and result.get("snapshotTruncated") is False and not selected_ids


def _videos_exclude_target(videos: list[ObservedFileMatch], target: str) -> bool:
    return bool(videos) and all(
        match.state == "resolved" and len(match.episode_ids) == 1 and target not in match.episode_ids
        for match in videos
    )


def settle_received_files(conn: sqlite3.Connection, task_id: str, *, checkpoint: Callable[[],None],selected_file_id: str | None=None) -> bool:
    """Caller owns the write transaction, including observation and transition."""
    if not conn.in_transaction:
        raise RuntimeError('received_files_requires_caller_transaction')
    store=PipelineStore(conn);task=store.get_task(task_id)
    recovery=(selected_file_id is not None and task['state']=='failed'
              and task['failure_code'] in ('file_identity_unconfirmed','file_target_conflict'))
    if (task['state']!='transferring' and not recovery) or task.get('delivery_hold_reason'):
        raise EpisodeIdentityError('identity_task_not_active')
    context=json.loads(task['delivery_context_json'] or '{}')
    if context.get('schema')!=2:
        raise EpisodeIdentityError('identity_context_v2_required')
    validate_episode_binding(conn,task,FrozenDeliveryContextV2(**context))
    transfer=original_received_transfer(conn,task)
    listed=_received_manifest(transfer)
    source,submission=received_submission(conn,transfer,task_id)
    files=capture_original_files(listed,physical_root(conn,transfer))
    complete = _complete_manifest(transfer, submission.selected_file_ids)
    scope = from_statement(EpisodeSourceStore(conn).frozen_statement(source))
    matches = (() if scope and not complete else
               resolve_original_files(conn, source, files, checkpoint=checkpoint))
    index=EpisodeIdentityStore(conn)
    for match in matches:
        if match.state!='resolved' or len(match.episode_ids)!=1:
            continue
        coordinate=index.output(match.episode_ids[0])
        if coordinate:
            value=json.dumps(dict(kind="tv",tmdb_id=coordinate.tmdb_id,season=coordinate.season,
                                  episode=coordinate.episode),sort_keys=True)
            conn.execute("""UPDATE cloud_file SET state=CASE WHEN identity_json IS NULL OR identity_json=?
                         THEN state ELSE 'conflict' END,identity_json=coalesce(identity_json,?)
                         WHERE transfer_id=? AND fid=? AND state='candidate'""",
                         (value,value,transfer["id"],match.file.file_id))
    target=context['episode_identity_id']
    winners=[match for match in matches if match.state=='resolved' and match.episode_ids==(target,)]
    if selected_file_id is not None:
        winners=[match for match in winners if match.file.file_id==selected_file_id]
        if len(winners)!=1:
            raise EpisodeIdentityError('original_file_target_unconfirmed')
    selected_ids=submission.selected_file_ids
    observation=record_original_observation(conn,source,files,stage='received',complete=complete,transfer_job_id=transfer['id'])
    checkpoint()
    if len(winners)==1:
        selected=next(item for item in listed if item['id']==winners[0].file.file_id)
        if not isinstance(selected.get('pickcode'),str) or not selected['pickcode']:
            raise EpisodeIdentityError('original_file_provider_identity_missing')
        try:attach_task_file_evidence(conn,task_id,observation,selected['id'])
        except EpisodeIdentityError as exc:
            if recovery or str(exc)!='original_file_identity_claim_conflict':raise
            record_acquisition_conflict(conn,observation,target,'file_identity_claim_conflict',selected_file_id=selected['id'])
            store.transition(task_id,TaskState.FAILED,'transfer','同一个云端文件已有不同剧集身份的证据，已暂停核对，未整理或重复下载',
                {'failure_stage':'transfer','failure_code':'file_target_conflict','failure_detail':'同一个云端文件对应了不同的剧集身份，请核对原始编号证据',
                 'retryable':0,'resume_state':TaskState.PENDING_TRANSFER.value},commit=False)
            return False
        if recovery and task['failure_code']=='file_target_conflict':
            _resolve_received_conflict(conn,task_id,target,observation)
        store.transition(task_id,TaskState.PENDING_ORGANIZE,'transfer','已用原始文件证据核对剧集身份，继续整理',
            {'cloud_file_id':selected['id'],'transferred_cloud_file_id':selected['id'],
             'pickcode':selected['pickcode'],'cloud_path':selected['path'],'attempt_count':0},commit=False)
        return True
    videos=[match for match in matches if match.reason!='not_a_video']
    absent=complete and _videos_exclude_target(videos,target)
    contradicted=(len(selected_ids)==1 and len(videos)==1 and videos[0].state=='resolved' and target not in videos[0].episode_ids)
    if absent:
        record_acquisition_conflict(conn,observation,target,'complete_files_do_not_contain_target')
    elif contradicted:
        record_acquisition_conflict(conn,observation,target,'file_target_conflict',selected_file_id=videos[0].file.file_id)
    code='file_target_conflict' if absent or contradicted else 'file_identity_unconfirmed'
    message='原转存文件与目标剧集不符，已保留证据，未重新下载' if absent or contradicted else '原转存文件尚不能唯一证明目标剧集，已暂停核对，未重新下载'
    store.transition(task_id,TaskState.FAILED,'transfer',message,
        {'failure_stage':'transfer','failure_code':code,'failure_detail':message,'retryable':0,
         'resume_state':TaskState.PENDING_TRANSFER.value},commit=False)
    return False


def _preview_received_files(conn: sqlite3.Connection, task: dict, transfer: dict,
                            *, files: list[dict] | None = None) -> tuple[str, tuple[ObservedFileMatch, ...]] | None:
    """Absence requires the persisted full manifest. A supplied list can only prove presence."""
    own=not conn.in_transaction
    if own:conn.execute('BEGIN')
    try:
        if not task.get('id') or not transfer.get('id') or task.get('transfer_job_id')!=transfer['id']:
            return None
        if conn.execute("""SELECT 1 FROM episode_cutover_owner o JOIN episode_cutover_request r ON r.transfer_id=o.transfer_id
            WHERE o.task_id=? AND r.transfer_id=? AND o.source_json IS NULL AND NOT EXISTS(
                SELECT 1 FROM episode_transfer_submission s WHERE s.transfer_job_id=r.transfer_id)""", (task['id'], transfer['id'])).fetchone():
            return None
        original=original_received_transfer(conn,task,require_complete=files is None)
        if original['id']!=transfer['id'] or original['updated_at']!=transfer['updated_at']:
            return None
        source,submission=received_submission(conn,original,task["id"])
        if from_statement(EpisodeSourceStore(conn).frozen_statement(source)) and not _complete_manifest(original, submission.selected_file_ids):
            return None
        if files is None:
            if not _complete_manifest(original, submission.selected_file_ids):
                return None
            files = _received_manifest(original)
        observed=capture_original_files(files,physical_root(conn,original))
        target=json.loads(task['delivery_context_json'])['episode_identity_id']
        return target, resolve_original_files(conn,source,observed)
    finally:
        if own:conn.rollback()


def select_received_file(conn: sqlite3.Connection,task: dict,files: list[dict],transfer: dict) -> dict | None:
    """Read-only review of original files, including recovery previews."""
    preview = _preview_received_files(conn, task, transfer, files=files)
    if preview is None:
        return None
    target, matches = preview
    winners = [match.file.file_id for match in matches if match.state == "resolved" and match.episode_ids == (target,)]
    return next((file for file in files if file["id"] == winners[0]), None) if len(winners) == 1 else None


def received_numbering_conflict(conn: sqlite3.Connection, task: dict, transfer: dict, *, file_id: str | None = None) -> bool:
    files = transfer.get("discovered_files") or []
    if file_id is not None:
        files = [item for item in files if item.get("id") == file_id]
    preview = _preview_received_files(conn, task, transfer, files=files)
    if preview is None:
        return False
    target, matches = preview
    return any(match.reason == CROSS_SEASON and (file_id is not None or target in match.episode_ids) for match in matches)


def received_files_exclude_target(conn: sqlite3.Connection, task: dict, transfer: dict) -> bool:
    """Every video in the verified manifest must identify a different episode."""
    preview = _preview_received_files(conn, task, transfer)
    if preview is None:
        return False
    target, matches = preview
    videos = [match for match in matches if match.reason != "not_a_video"]
    return _videos_exclude_target(videos, target)


async def settle_received_files_async(conn: sqlite3.Connection, task_id: str, checkpoint: Callable[[],None]) -> bool:
    if conn.in_transaction:
        raise RuntimeError('received_files_requires_idle_owner')
    def settle(own: sqlite3.Connection,stop: threading.Event) -> bool:
        def check():
            if stop.is_set():raise InterruptedError('received_files_cancelled')
        own.set_progress_handler(lambda:int(stop.is_set()),1000)
        own.execute('BEGIN IMMEDIATE')
        try:
            value=settle_received_files(own,task_id,checkpoint=check)
            check();own.commit()
            return value
        finally:
            own.rollback();own.set_progress_handler(None,0)
    return await filesystem_work(conn,checkpoint,settle)


def strictly_reusable_pack(
    conn: sqlite3.Connection, task: dict, share_hash: str, drive_id: str, target_dir: str,
) -> tuple[str, str] | None:
    """One guarded completed pack and one real matching video, no provider I/O."""
    if not conn.in_transaction:
        raise RuntimeError("identity_pack_requires_snapshot")
    context = FrozenDeliveryContextV2(**json.loads(task.get("delivery_context_json") or "{}"))
    validate_episode_binding(conn, task, context)
    rows = conn.execute(
        """SELECT t.* FROM transfer_job t
           JOIN delivery_transfer_submit_guard g ON g.transfer_job_id=t.id
           WHERE COALESCE(t.share_hash,t.url_hash)=? AND t.drive_id=? AND t.target_dir=?
             AND t.transfer_type='magnet' AND t.state='completed' AND t.receive_phase='completed'
           ORDER BY t.updated_at DESC,t.id LIMIT 26""", (share_hash, drive_id, target_dir),
    ).fetchall()
    if len(rows) > 25:
        return None
    proof: tuple[str, str] | None = None
    for row in rows:
        try:
            source, submission = received_submission(conn, row, task["id"])
            if not _complete_manifest(row, submission.selected_file_ids):
                continue
            listed = _received_manifest(row)
            files = capture_original_files(listed, physical_root(conn,row))
            hits = [match for match in resolve_original_files(conn, source, files)
                    if match.state == "resolved" and match.episode_ids == (context.episode_identity_id,)]
        except (ValueError, KeyError, TypeError):
            continue
        if len(hits) != 1:
            continue
        if not any(file.get("id") == hits[0].file.file_id and isinstance(file.get("pickcode"), str)
                   and file["pickcode"] for file in listed):
            continue
        if proof is not None:
            return None
        proof = row["id"], row["updated_at"]
    return proof


async def completed_identity_transfer(conn: sqlite3.Connection,task_id: str,url: str,drive_id: str,target_dir: str) -> tuple[bool,str | None]:
    """Bounded pack reuse uses original names and never the legacy scorer."""
    from .candidates import candidate_proof
    def inspect(own,stop):
        own.execute('BEGIN')
        try:
            store=PipelineStore(own);task=store.get_task(task_id)
            candidate=store.selected_candidate(task_id)
            if candidate is None:raise EpisodeIdentityError('identity_candidate_proof_required')
            candidate_proof(own,task,candidate)
            episode=json.loads(task['delivery_context_json'])['episode_identity_id']
            rows=own.execute('''SELECT t.* FROM transfer_job t JOIN delivery_transfer_submit_guard g ON g.transfer_job_id=t.id
                WHERE COALESCE(t.share_hash,t.url_hash)=? AND t.drive_id=? AND t.target_dir=? AND t.transfer_type=?
                AND t.state='completed' AND t.receive_phase='completed' ORDER BY t.updated_at DESC,t.id LIMIT 25''',
                (resource_share_hash(url),drive_id,target_dir,transfer_type_for_url(url))).fetchall()
            def check():
                if stop.is_set():raise InterruptedError('received_files_cancelled')
            for row in rows:
                check()
                # Once this content already consumed a permit, an empty or
                # ambiguous result is reconciliation, never another receive.
                prior=own.execute('''SELECT 1 FROM episode_reservation_binding b JOIN delivery_reservation r ON r.id=b.reservation_id
                    WHERE b.episode_id=? AND r.transfer_job_id=? AND r.submit_attempt_count>0 LIMIT 1''',(episode,row['id'])).fetchone()
                if prior:return True,row['id']
                raw=row['discovered_files_json'] or '[]'
                if len(raw.encode())>MAX_FILE_OBSERVATION_BYTES:continue
                try:source,_=received_submission(own,row,task_id)
                except EpisodeIdentityError:continue
                files=capture_original_files(json.loads(raw),physical_root(own,row))
                matches=resolve_original_files(own,source,files,checkpoint=check)
                if any(match.state=='resolved' and match.episode_ids==(episode,) for match in matches):
                    return True,row['id']
            return (True,None) if not rows else (False,None)
        finally:own.rollback()
    return await filesystem_work(conn,lambda:None,inspect)
