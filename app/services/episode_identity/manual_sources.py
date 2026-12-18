"""Hand-picked links retain real external names and cannot bypass identity."""
from dataclasses import asdict,dataclass
import json
from pathlib import PurePosixPath
import sqlite3
from uuid import uuid4

from app.application.pipeline_delivery_context import FrozenDeliveryContextV2,validate_episode_binding
from app.contracts.episode_identity import EpisodeIdentityError,ResolutionStatus,canonical_json,digest,utc_stamp,resolution_leaf
from app.contracts.episode_source import OriginalFileObservation
from app.domain import TaskState,resource_share_hash,resource_url_hash,transfer_type_for_url
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.contracts.torrent_manifest import TorrentEvidence
from .torrent_scope import PREFIX, TorrentScope
from .source_store import EpisodeSourceStore
from .store import EpisodeIdentityStore
from .resolver import EpisodeResolver
from .files import MAX_ORIGINAL_FILES,MAX_FILE_OBSERVATION_BYTES,resolve_original_files,record_original_observation


def capture_share_files(files: list[dict]) -> tuple[OriginalFileObservation,...]:
    if len(files)>MAX_ORIGINAL_FILES:raise EpisodeIdentityError('original_file_limit')
    observed=[];seen=set()
    for item in files:
        parents,name=item.get('parents'),item.get('name')
        if (not isinstance(parents,list) or len(parents)>64 or not isinstance(name,str)
                or any(not isinstance(part,str) or part in ('','.','..') or '/' in part or '\\' in part for part in [*parents,name])):
            raise EpisodeIdentityError('original_file_path_invalid')
        file_id=item.get('fileId')
        if not isinstance(file_id,str):raise EpisodeIdentityError('original_file_identity_invalid')
        file=OriginalFileObservation(file_id,PurePosixPath(*parents,name).as_posix(),item.get('size'),item.get('sha1'))
        if file.file_id in seen:raise EpisodeIdentityError('original_file_identity_invalid')
        observed.append(file);seen.add(file.file_id)
    if len(canonical_json([asdict(file) for file in observed]).encode())>MAX_FILE_OBSERVATION_BYTES:raise EpisodeIdentityError('original_file_limit')
    return tuple(observed)


@dataclass(frozen=True)
class TrustedPack:
    job_id: str
    url: str
    files: dict[str,OriginalFileObservation]


def load_trusted_pack(conn: sqlite3.Connection,task: dict,url: str) -> TrustedPack:
    if not conn.in_transaction:raise RuntimeError('manual_source_requires_transaction')
    row=conn.execute('''SELECT s.*,j.metadata_json FROM episode_manual_pack_scan s JOIN job_run j ON j.id=s.job_id
        WHERE s.subscription_id=? AND s.share_hash=? AND j.state='succeeded'
        ORDER BY s.created_at DESC,s.job_id DESC LIMIT 1''',(task['subscription_id'],resource_share_hash(url))).fetchone()
    context=FrozenDeliveryContextV2(**json.loads(task['delivery_context_json']))
    if row is None or row['drive_id']!=context.drive_id or len(row['files_json'].encode())>MAX_FILE_OBSERVATION_BYTES:
        raise EpisodeIdentityError('identity_manual_scan_required')
    raw=json.loads(row['files_json'])
    if digest(raw)!=row['files_sha256'] or not isinstance(raw,list) or len(raw)>MAX_ORIGINAL_FILES:
        raise EpisodeIdentityError('identity_manual_scan_corrupt')
    sources={}
    for file in raw:
        if not isinstance(file,dict):raise EpisodeIdentityError('identity_manual_scan_corrupt')
        try:observed=OriginalFileObservation(**file)
        except (ValueError,TypeError):raise EpisodeIdentityError('identity_manual_scan_corrupt') from None
        if observed.file_id in sources:raise EpisodeIdentityError('identity_manual_scan_corrupt')
        sources[observed.file_id]=observed
    actual_url=json.loads(row['metadata_json']).get('url')
    if not isinstance(actual_url,str) or resource_share_hash(actual_url)!=row['share_hash']:
        raise EpisodeIdentityError('identity_manual_scan_corrupt')
    owner=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(context.episode_identity_id,)).fetchone()
    if owner is None or owner['series_id']!=row['series_id']:raise EpisodeIdentityError('identity_manual_scan_scope_changed')
    return TrustedPack(row['job_id'],actual_url,sources)


def attach_manual_source(conn: sqlite3.Connection,task_id: str,url: str,original_title: str,
                         *, scan_job_id: str | None=None,file: OriginalFileObservation | None=None,
                         torrent_evidence: TorrentEvidence | None=None, derived_manifest: bool=False) -> dict:
    """Caller commits the real source, proof, candidate and state together."""
    if not conn.in_transaction:raise RuntimeError('manual_source_requires_transaction')
    from app.config import env_setting
    if env_setting('ASSET_DELIVERY_HOLD').lower() in {'true','1'}:
        raise EpisodeIdentityError('identity_execution_not_enabled')
    store=PipelineStore(conn);task=store.get_task(task_id)
    if (task['state']!='waiting_resource' or any(task.get(key) for key in (
        'delivery_reservation_id','transfer_job_id','delivery_intent_id','delivery_receipt_id','delivery_hold_reason','episode_hold_reason'))):
        raise EpisodeIdentityError('identity_manual_task_not_untouched')
    context=FrozenDeliveryContextV2(**json.loads(task['delivery_context_json']))
    validate_episode_binding(conn,task,context)
    if transfer_type_for_url(url) == 'magnet' and torrent_evidence is None:
        raise EpisodeIdentityError('请先提供对应的种子文件，磁力链接的显示名不能证明实际文件。')
    if transfer_type_for_url(url)=='share' and (scan_job_id is None or file is None):
        raise EpisodeIdentityError('identity_manual_scan_required')
    if transfer_type_for_url(url)!='share' and (scan_job_id is not None or file is not None):
        raise EpisodeIdentityError('identity_manual_source_invalid')
    if file is not None and original_title!=file.original_relative_path:raise EpisodeIdentityError('identity_manual_source_invalid')
    subscription=dict(conn.execute('SELECT * FROM subscription WHERE id=?',(task['subscription_id'],)).fetchone())
    catalog=ResourceCatalog(conn)
    scope = TorrentScope(torrent_evidence, digest(url)) if torrent_evidence is not None else None
    key = digest([task_id,scan_job_id,asdict(file) if file else url,original_title])
    if scope is not None:
        if scan_job_id or file or original_title != scope.evidence.main_path:
            raise EpisodeIdentityError('identity_manual_source_invalid')
        from .manual_preview import work_titles
        from .torrent_titles import names_exact_work
        series_id=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(context.episode_identity_id,)).fetchone()[0]
        if not names_exact_work(scope.evidence,work_titles(conn,series_id)):
            raise EpisodeIdentityError('identity_manual_file_not_resolved')
        scope.verify_url(url, exact=True)
        # A verified derivative is valid for the confirmed execution, never a
        # new primary observation. Distinct keys preserve the original proof's
        # expiry and revocation, even for an identical task and URL.
        key = PREFIX + ("derived:" if derived_manifest else "") + digest([task_id, scope.serialized()])
    resource,origin=catalog.ingest('manual_identity',original_title,url,source_name='人工指定的原始文件',
        source_key=key,trust_score=100,metadata={'torrentScope':scope.serialized(), **({'torrentEvidenceDerived':True} if derived_manifest else {})} if scope else None)
    catalog.bind_work_identity(resource,subscription)
    conn.execute('INSERT OR IGNORE INTO episode_manual_source_scope VALUES(?,?,?,?,?)',
        (origin,task_id,scan_job_id,file.file_id if file else None,utc_stamp()))
    series=conn.execute('SELECT series_id FROM episode_identity WHERE id=?',(context.episode_identity_id,)).fetchone()[0]
    sources=EpisodeSourceStore(conn);proofs=[]
    for identifier in sources.prepare(origin,series):
        for claim in sources.claims(identifier):
            result=EpisodeResolver(conn).resolve(claim)
            for number in claim.episodes:
                proof=resolution_leaf(result,number)
                if proof.status==ResolutionStatus.RESOLVED and proof.targets==(context.episode_identity_id,):proofs.append(proof)
    if len(proofs)!=1:raise EpisodeIdentityError('identity_manual_file_not_resolved')
    proof=proofs[0]
    if file is not None:
        matches=resolve_original_files(conn,proof.claim,[file])
        if matches[0].state!='resolved' or matches[0].episode_ids!=(context.episode_identity_id,):
            raise EpisodeIdentityError('identity_manual_file_not_resolved')
        record_original_observation(conn,proof.claim,[file],stage='share',complete=False)
    EpisodeIdentityStore(conn).record_resolution(proof,confirmed_by='resolver')
    previous=conn.execute('SELECT id FROM resource_candidate WHERE task_id=? AND url_hash=?',(task_id,resource_url_hash(url))).fetchone()
    candidate_id=previous['id'] if previous else str(uuid4())
    conn.execute('''INSERT INTO resource_candidate(id,task_id,title,url,transfer_type,url_hash,share_hash,source,work_title,
        resource_id,origin_id,origin_evidence_sha256,title_matched,season_matched,episode_matched,high_confidence,selected,created_at)
        VALUES(?,?,?,?,?,?,?,'人工链接',?,?,?,?,1,1,1,1,1,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,url=excluded.url,
        resource_id=excluded.resource_id,origin_id=excluded.origin_id,origin_evidence_sha256=excluded.origin_evidence_sha256,
        title_matched=1,season_matched=1,episode_matched=1,high_confidence=1,selected=1''',
        (candidate_id,task_id,original_title[:200],url,transfer_type_for_url(url),resource_url_hash(url),resource_share_hash(url),
         subscription['title'],resource,origin,proof.claim.source_sha256,utc_stamp()))
    conn.execute('UPDATE resource_candidate SET selected=0 WHERE task_id=? AND id!=?',(task_id,candidate_id))
    from .candidates import candidate_proof
    candidate_proof(conn,task,dict(conn.execute('SELECT * FROM resource_candidate WHERE id=?',(candidate_id,)).fetchone()))
    store.transition(task_id,TaskState.AWAITING_SELECTION,'search','人工链接的原始声明已核对剧集身份',commit=False)
    return store.transition(task_id,TaskState.PENDING_TRANSFER,'search','已确认原始文件与目标身份，等待原转存流程执行',
        {'selected_candidate_id':candidate_id,'forced_candidate_id':candidate_id},commit=False)
