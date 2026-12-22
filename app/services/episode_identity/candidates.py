"""Indexed source candidates and execution proofs use the same resolver."""
import json
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError,Resolution,ResolutionStatus,SourceClaim,digest
from .resolver import EpisodeResolver
from app.application.pipeline_delivery_context import FrozenDeliveryContextV2,validate_episode_binding


def proofs_for_target(conn: sqlite3.Connection,episode_id: str, *, origin_id: str | None=None,task_id: str | None=None) -> list[Resolution]:
    if not conn.in_transaction:
        raise RuntimeError('identity_candidates_requires_snapshot')
    rows=conn.execute('''SELECT r.*,s.origin_id FROM episode_statement_target t
        JOIN episode_statement_resolution r ON r.statement_id=t.statement_id AND r.claim_episode=t.claim_episode
        JOIN episode_source_statement s ON s.id=t.statement_id
        JOIN episode_source_statement_head h ON h.statement_id=s.id AND h.active=1
        WHERE t.episode_id=? AND (? IS NULL OR s.origin_id=?) AND r.state='resolved'
        AND NOT EXISTS(SELECT 1 FROM episode_manual_source_scope manual WHERE manual.origin_id=s.origin_id
            AND (s.origin_id!=? OR manual.task_id!=? OR ? IS NULL))
        ORDER BY s.origin_id,s.id,r.claim_episode LIMIT 1000''',(episode_id,origin_id,origin_id,origin_id,task_id,task_id)).fetchall()
    payloads=[];claims=[]
    for row in rows:
        if len(row['proof_json'].encode())>1048576:
            raise EpisodeIdentityError('identity_proof_oversized')
        payload=json.loads(row['proof_json'])
        if digest(payload)!=row['proof_sha256']:
            raise EpisodeIdentityError('identity_resolution_corrupt')
        value=dict(payload['claim']);value['episodes']=tuple(value['episodes']);claim=SourceClaim(**value)
        if (claim.declaration_id!=row['statement_id'] or claim.origin_id!=row['origin_id']
                or claim.episodes!=(row['claim_episode'],)):
            raise EpisodeIdentityError('identity_resolution_corrupt')
        payloads.append(payload);claims.append(claim)
    return [proof for proof,payload in zip(EpisodeResolver(conn).resolve_many(claims),payloads,strict=True)
        if proof.status==ResolutionStatus.RESOLVED and proof.targets==(episode_id,)
        and proof.dependency_sha256==payload['dependency_sha256']]


def candidate_context(task: dict) -> FrozenDeliveryContextV2 | None:
    """Decode old records without letting malformed shapes reach a query or refresh."""
    try:
        value = json.loads(task.get("delivery_context_json") or "{}")
        if not isinstance(value, dict):
            raise ValueError
        if value.get("schema") != 2:
            if "episode_identity_id" in value:
                raise ValueError
            return None
        envelope = FrozenDeliveryContextV2(**value)
        if not isinstance(envelope.episode_identity_id, str) or not all(
            type(coordinate) is int for coordinate in (envelope.output_tmdb_id, envelope.output_season, envelope.output_episode)
        ):
            raise ValueError
        return envelope
    except (ValueError, TypeError):
        raise EpisodeIdentityError("identity_candidate_context_invalid") from None


def candidate_proof(conn: sqlite3.Connection,task: dict,candidate: dict, *,
                    confirming_reviewed_numbering: bool = False) -> Resolution:
    context = candidate_context(task)
    if context is None or not candidate.get("origin_id"):
        raise EpisodeIdentityError('identity_candidate_proof_required')
    validate_episode_binding(conn, task, context)
    origin=conn.execute('SELECT resource_id FROM resource_origin WHERE id=?',(candidate['origin_id'],)).fetchone()
    if not origin or origin['resource_id']!=candidate.get('resource_id'):
        raise EpisodeIdentityError('identity_candidate_source_changed')
    proofs=proofs_for_target(conn,context.episode_identity_id,origin_id=candidate['origin_id'],task_id=task['id'])
    if not proofs:
        raise EpisodeIdentityError('identity_candidate_not_resolved')
    from .numbering_review import PREFIX
    if (proofs[0].claim.variant_id or '').startswith(PREFIX) and (
        not candidate.get('id') or (
            not confirming_reviewed_numbering and task.get('forced_candidate_id') != candidate['id']
        )
    ):
        raise EpisodeIdentityError('reviewed_numbering_transfer_requires_explicit_source')
    if candidate.get('origin_evidence_sha256')!=proofs[0].claim.source_sha256:
        raise EpisodeIdentityError('identity_candidate_source_changed')
    from .source_store import EpisodeSourceStore
    from .torrent_scope import from_statement
    pinned = from_statement(EpisodeSourceStore(conn).frozen_statement(proofs[0].claim))
    if pinned:
        pinned.verify_url(candidate.get("transfer_url") or candidate["url"], exact=True)
    if task.get("replaces_task_id"):
        from .confirmed_pack import check_pin
        check_pin(conn, task, candidate, context.episode_identity_id, proofs[0].claim)
    return proofs[0]


def identity_resource_rows(conn: sqlite3.Connection,episode_id: str) -> list[dict]:
    """Only finite confirmed targets; never use raw season or offset coverage."""
    from .numbering_review import PREFIX
    own=not conn.in_transaction
    if own:conn.execute('BEGIN')
    try:
        proofs={proof.claim.origin_id:proof for proof in proofs_for_target(conn,episode_id)}
        result=[]
        origins=list(proofs)
        for offset in range(0,len(origins),400):
            ids=origins[offset:offset+400];marks=','.join('?' for _ in ids)
            rows=conn.execute(f'''SELECT i.*,o.id origin_id,o.provider,o.source_name,o.source_url,o.title origin_title,
                o.work_title origin_work_title,o.access_code,o.access_code_state,o.transfer_type origin_transfer_type,
                o.published_at,o.trust_score,o.season_guessed,1 binding_id,'confirmed' match_state,100 binding_confidence
                FROM resource_origin o JOIN resource_item i ON i.id=o.resource_id WHERE o.id IN({marks})
                ORDER BY o.trust_score DESC,o.last_seen_at DESC,o.id''',ids).fetchall()
            for row in rows:
                proof=proofs[row['origin_id']]
                result.append({**dict(row),'identity_matched':True,'identity_source_sha256':proof.claim.source_sha256,
                               'reviewed_numbering_manual':(proof.claim.variant_id or '').startswith(PREFIX)})
        return sorted(result,key=lambda row:(not row['suspected_state'],row['trust_score'],row['last_seen_at']),reverse=True)
    finally:
        if own:conn.rollback()
