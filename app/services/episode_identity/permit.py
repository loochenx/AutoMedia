"""New identities participate in the existing durable one-shot submit boundary."""
from __future__ import annotations

from dataclasses import asdict
import json
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, Resolution, ResolutionStatus, SourceClaim, digest
from .resolver import EpisodeResolver
from .store import EpisodeIdentityStore


def task_identity_context(conn: sqlite3.Connection, task_id: str) -> tuple[sqlite3.Row, dict] | None:
    task=conn.execute('SELECT * FROM pipeline_task WHERE id=?',(task_id,)).fetchone()
    if task is None:
        raise EpisodeIdentityError('identity_task_missing')
    # Legacy tests and historical schemas do not carry a frozen V2 envelope.
    if 'delivery_context_json' not in task.keys() or not task['delivery_context_json']:
        return None
    value=json.loads(task['delivery_context_json'])
    return (task,value) if value.get('schema')==2 else None


def _validate(conn: sqlite3.Connection, task_id: str, payload: dict) -> tuple[str, str, str]:
    context=task_identity_context(conn,task_id)
    if context is None:
        raise EpisodeIdentityError('identity_context_v2_required')
    task,ctx=context
    source=dict(payload['claim']);source['episodes']=tuple(source['episodes']);claim=SourceClaim(**source)
    if len(claim.episodes)!=1:
        raise EpisodeIdentityError('identity_proof_requires_single_coordinate')
    current=EpisodeResolver(conn).resolve(claim)
    binding=conn.execute('SELECT * FROM episode_task_binding WHERE task_id=?',(task_id,)).fetchone()
    candidate=conn.execute('SELECT * FROM resource_candidate WHERE id=? AND task_id=?',
                           (task['selected_candidate_id'],task_id)).fetchone()
    if (current.status!=ResolutionStatus.RESOLVED or payload.get('status')!='resolved'
            or current.dependency_sha256!=payload.get('dependency_sha256') or not binding
            or binding['episode_id'] not in current.targets or ctx.get('episode_identity_id')!=binding['episode_id']
            or not candidate or candidate['origin_id']!=claim.origin_id):
        raise EpisodeIdentityError('identity_evidence_changed')
    origin=conn.execute('SELECT * FROM resource_origin WHERE id=?',(claim.origin_id,)).fetchone()
    if origin is None or origin['resource_id']!=candidate['resource_id']:
        raise EpisodeIdentityError('identity_source_changed')
    scoped=conn.execute('SELECT task_id FROM episode_manual_source_scope WHERE origin_id=?',(claim.origin_id,)).fetchone()
    if scoped is not None and scoped['task_id']!=task_id:
        raise EpisodeIdentityError('identity_manual_source_scope_changed')
    if claim.declaration_id is not None and candidate['origin_evidence_sha256']!=claim.source_sha256:
        raise EpisodeIdentityError('identity_selected_source_changed')
    # A caller cannot turn the unchanged E99 source into an E100 proof.
    if claim.declaration_id is not None:
        from .source_store import EpisodeSourceStore
        EpisodeSourceStore(conn).validate(claim)
    else:
        declared=json.loads(origin['structured_episodes_json'] or '[]')
        if origin['structured_season']!=claim.season or not set(claim.episodes)<=set(declared):
            raise EpisodeIdentityError('identity_source_claim_changed')
    if claim.declaration_id is None and conn.execute("""SELECT 1 FROM resource_media_binding b JOIN catalog_media m ON m.id=b.media_id
        LEFT JOIN episode_external_series es ON es.tmdb_id=m.tmdb_id AND m.media_kind='tv'
        WHERE b.resource_id=? AND b.match_state='confirmed' AND (es.series_id IS NULL OR es.series_id!=?) LIMIT 1""",
        (origin['resource_id'],claim.series_id)).fetchone():
        raise EpisodeIdentityError('identity_work_binding_conflict')
    owners={row['series_id'] for row in conn.execute("""SELECT DISTINCT es.series_id FROM resource_media_binding b
        JOIN catalog_media m ON m.id=b.media_id JOIN episode_external_series es ON es.tmdb_id=m.tmdb_id
        WHERE b.resource_id=? AND m.media_kind='tv' AND b.match_state IN ('auto','confirmed')""",(origin['resource_id'],))}
    if claim.declaration_id is None and owners!={claim.series_id}:
        raise EpisodeIdentityError('identity_work_binding_required')
    if claim.declaration_id is not None:
        saved=conn.execute('SELECT * FROM episode_statement_resolution WHERE statement_id=? AND claim_episode=?',
                           (claim.declaration_id,claim.episodes[0])).fetchone()
    else:
        saved=conn.execute('SELECT * FROM episode_source_resolution WHERE origin_id=? AND series_id=? AND claim_season=? AND claim_episode=?',
                           (claim.origin_id,claim.series_id,claim.season if claim.season is not None else -1,claim.episodes[0])).fetchone()
    if not saved or saved['state']!='resolved' or len(saved['proof_json'].encode())>1048576:
        raise EpisodeIdentityError('identity_resolution_not_confirmed')
    saved_payload=json.loads(saved['proof_json'])
    if (digest(saved_payload)!=saved['proof_sha256']
            or saved_payload.get('dependency_sha256')!=payload.get('dependency_sha256')
            or claim.mode!='auto' and saved['confirmed_by'] not in ('user','file')):
        raise EpisodeIdentityError('identity_resolution_not_confirmed')
    from app.contracts.episodes import AirState
    from .schedule import episode_air_state
    if episode_air_state(conn,binding['episode_id'],binding['output_tmdb_id'],binding['output_season'],binding['output_episode'])!=AirState.DUE:
        raise EpisodeIdentityError('identity_episode_not_due')
    expected=tuple(binding[k] for k in ('output_tmdb_id','output_season','output_episode'))
    if tuple(ctx.get(k) for k in ('output_tmdb_id','output_season','output_episode'))!=expected:
        raise EpisodeIdentityError('identity_output_changed')
    scope=digest({k:ctx[k] for k in ('root_id','binding_version','drive_id','cloud_root','temp_root',
                                    'transfer_target_dir','settings_sha256','naming_json')})
    return binding['episode_id'],scope,str(ctx['quality_policy_sha256'])


def attach_identity_proof(conn: sqlite3.Connection, reservation_id: str, task_id: str, resolution: Resolution) -> None:
    """Caller joins this to its write transaction; no separate provider permit."""
    identities=EpisodeIdentityStore(conn)
    with identities.write():
        if not identities.execution_enabled():
            raise EpisodeIdentityError('identity_execution_not_enabled')
        payload=asdict(resolution)
        episode,scope,policy=_validate(conn,task_id,payload)
        reservation=conn.execute('SELECT * FROM delivery_reservation WHERE id=?',(reservation_id,)).fetchone()
        claim=conn.execute("SELECT 1 FROM delivery_reservation_claim WHERE reservation_id=? AND task_id=? AND state='active'",(reservation_id,task_id)).fetchone()
        if not reservation or not claim:
            raise EpisodeIdentityError('identity_reservation_not_prepared')
        policy=digest([policy,reservation['version_intent']])
        previous=conn.execute('SELECT * FROM episode_reservation_binding WHERE reservation_id=?',(reservation_id,)).fetchone()
        if previous and (previous['episode_id'],previous['scope_sha256'],previous['policy_sha256'])!=(episode,scope,policy):
            raise EpisodeIdentityError('identity_reservation_frozen')
        saved=conn.execute('SELECT proof_json FROM episode_reservation_proof WHERE reservation_id=? AND task_id=?',(reservation_id,task_id)).fetchone()
        if reservation['submit_attempt_count'] or reservation['phase'] not in ('reserved','bound'):
            if saved:
                # Keep the first frozen envelope, including its original
                # snapshot reference, when only unrelated metadata grew.
                if json.loads(saved['proof_json']).get('dependency_sha256')!=payload['dependency_sha256']:
                    raise EpisodeIdentityError('identity_reservation_frozen')
                return
            shared=(previous is not None and reservation['phase']=='completed' and conn.execute(
                'SELECT 1 FROM delivery_transfer_submit_guard WHERE transfer_job_id=?',(reservation['transfer_job_id'],)).fetchone())
            if not shared:
                raise EpisodeIdentityError('identity_reservation_not_prepared')
        if not previous:
            conn.execute('INSERT INTO episode_reservation_binding VALUES(?,?,?,?)',(reservation_id,episode,scope,policy))
        from app.contracts.episode_identity import canonical_json
        raw=canonical_json(payload)
        if len(raw.encode())>1048576:
            raise EpisodeIdentityError('identity_proof_oversize')
        conn.execute('INSERT INTO episode_reservation_proof VALUES(?,?,?,?) ON CONFLICT(reservation_id,task_id) DO UPDATE SET proof_json=excluded.proof_json,proof_sha256=excluded.proof_sha256',
                     (reservation_id,task_id,raw,digest(payload)))


def assert_identity_permit(conn: sqlite3.Connection, reservation_id: str, task_id: str,
                           *, new_authorization: bool) -> sqlite3.Row | None:
    if not conn.in_transaction:
        raise RuntimeError('identity_permit_requires_submit_transaction')
    context=task_identity_context(conn,task_id)
    if context is None:
        return None
    if new_authorization and not EpisodeIdentityStore(conn).execution_enabled():
        raise EpisodeIdentityError('identity_execution_not_enabled')
    if new_authorization and not conn.execute("""SELECT 1 FROM delivery_reservation_claim c
        JOIN subscription s ON s.id=c.subscription_id WHERE c.reservation_id=? AND c.state='active'
        AND s.enabled=1 AND s.archived_at IS NULL LIMIT 1""",(reservation_id,)).fetchone():
        raise EpisodeIdentityError('identity_no_active_demand')
    proof=conn.execute('SELECT * FROM episode_reservation_proof WHERE reservation_id=? AND task_id=?',(reservation_id,task_id)).fetchone()
    binding=conn.execute('SELECT * FROM episode_reservation_binding WHERE reservation_id=?',(reservation_id,)).fetchone()
    if not proof or not binding or len(proof['proof_json'].encode())>1048576:
        raise EpisodeIdentityError('identity_submit_proof_missing')
    payload=json.loads(proof['proof_json'])
    if digest(payload)!=proof['proof_sha256']:
        raise EpisodeIdentityError('identity_submit_proof_invalid')
    episode,scope,policy=_validate(conn,task_id,payload)
    version=conn.execute('SELECT version_intent FROM delivery_reservation WHERE id=?',(reservation_id,)).fetchone()
    if (episode,scope,digest([policy,version['version_intent']]))!=(binding['episode_id'],binding['scope_sha256'],binding['policy_sha256']):
        raise EpisodeIdentityError('identity_submit_scope_changed')
    return proof
