"""Stable inventory identity joins the existing receipt/version transaction."""
import json
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError,canonical_json,digest,utc_stamp
from .store import EpisodeIdentityStore
from .execution_files import validated_output_task


def bind_delivered_version(conn: sqlite3.Connection,version_id: str,tasks: list[dict],receipt_ids: list[str]) -> None:
    if len(tasks)!=len(receipt_ids) or not tasks:
        raise EpisodeIdentityError('identity_delivery_claims_invalid')
    with EpisodeIdentityStore(conn).write():
        for task,receipt_id in zip(tasks,receipt_ids,strict=True):
            context=json.loads(task.get('delivery_context_json') or '{}')
            if task['media_kind'] != 'tv':
                continue
            output=validated_output_task(conn,task)
            values=(version_id,context['episode_identity_id'],output['tmdb_id'],output['season'],output['episode'])
            prior=conn.execute('SELECT * FROM episode_asset_identity WHERE asset_version_id=?',(version_id,)).fetchone()
            if prior and tuple(prior)[:5]!=values:
                raise EpisodeIdentityError('identity_asset_binding_conflict')
            if not prior:
                conn.execute('INSERT INTO episode_asset_identity VALUES(?,?,?,?,?,?)',(*values,utc_stamp()))
            evidence=conn.execute('SELECT * FROM episode_task_file_evidence WHERE task_id=?',(task['id'],)).fetchone()
            receipt=conn.execute('SELECT task_id,asset_version_id FROM asset_delivery_receipt WHERE id=?',(receipt_id,)).fetchone()
            if not receipt or (receipt['task_id'],receipt['asset_version_id'])!=(task['id'],version_id) or not evidence:
                raise EpisodeIdentityError('identity_delivery_receipt_missing')
            proof={'taskId':task['id'],'receiptId':receipt_id,'observationId':evidence['observation_id'],
                   'fileId':evidence['file_id'],'fileProofSha256':evidence['proof_sha256']}
            raw=canonical_json(proof)
            prior_evidence=conn.execute('''SELECT proof_sha256 FROM episode_asset_identity_evidence
                WHERE asset_version_id=? AND evidence_kind='delivery' AND evidence_id=?''',(version_id,receipt_id)).fetchone()
            if prior_evidence and prior_evidence['proof_sha256']!=digest(proof):
                raise EpisodeIdentityError('identity_asset_evidence_changed')
            conn.execute("INSERT OR IGNORE INTO episode_asset_identity_evidence VALUES(?,'delivery',?,?,?,?)",
                         (version_id,receipt_id,raw,digest(proof),utc_stamp()))
