"""Task evidence freezes the original file inside the consumed transfer scope."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.contracts.episode_identity import EpisodeIdentityError
from app.services.episode_identity import EpisodeIdentityStore, EpisodeResolver
from app.services.episode_identity.files import (
    assert_same_received_content,assert_task_file_evidence,attach_task_file_evidence,
    record_original_observation,
)
from app.contracts.episode_source import OriginalFileObservation
from app.services.episode_identity.permit import attach_identity_proof
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_identity_context import bound as bound,prepared_permit
from test_pipeline_delivery_context import delivery as delivery


def prepared(bound):
    conn,service,task,reservation,proof=prepared_permit(bound)
    conn.execute('BEGIN IMMEDIATE')
    sources=EpisodeSourceStore(conn)
    identifier=sources.prepare(proof.claim.origin_id,proof.claim.series_id)[0]
    sources.confirm(identifier,expected_revision=1,mode='seasonal',episodes=(1,))
    source=sources.claim(identifier)
    conn.execute('UPDATE resource_candidate SET origin_evidence_sha256=? WHERE task_id=?',(source.source_sha256,task['id']))
    attach_identity_proof(conn,reservation,task['id'],EpisodeResolver(conn).resolve(source))
    conn.commit()
    service.authorize_submit(reservation,task['id'],'file-test',lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
    transfer=service.get(reservation).transfer_job_id
    conn.execute('BEGIN IMMEDIATE')
    files=[OriginalFileObservation('file54','真正原始目录/沧元图 S02E01.mkv',100,'a'*40)]
    observation=record_original_observation(conn,source,files,stage='received',complete=False,transfer_job_id=transfer)
    conn.execute("UPDATE transfer_job SET state='completed',receive_phase='completed' WHERE id=?",(transfer,))
    conn.commit()
    return conn,task,observation,files[0]


def test_attach_is_transactional_and_keeps_original_names_after_rename(bound):
    conn,task,observation,file=prepared(bound)
    with pytest.raises(RuntimeError,match='caller_transaction'):
        attach_task_file_evidence(conn,task['id'],observation,file.file_id)
    conn.execute('BEGIN IMMEDIATE')
    attach_task_file_evidence(conn,task['id'],observation,file.file_id)
    conn.execute('UPDATE pipeline_task SET cloud_file_id=?,transferred_cloud_file_id=? WHERE id=?',
                 (file.file_id,file.file_id,task['id']))
    assert assert_task_file_evidence(conn,task['id']) == file
    assert_same_received_content(file,{'id':file.file_id,'size':100,'sha1':'a'*40,'path':'/library/Season 1/S01E54.mkv'})
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0] == 0


def test_later_mapping_change_or_file_replacement_cannot_use_frozen_evidence(bound):
    conn,task,observation,file=prepared(bound)
    conn.execute('BEGIN IMMEDIATE');attach_task_file_evidence(conn,task['id'],observation,file.file_id);conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=229192")
    with pytest.raises(EpisodeIdentityError,match='mapping_changed'):
        assert_task_file_evidence(conn,task['id'])
    conn.rollback()
    conn.execute('BEGIN IMMEDIATE')
    conn.execute("UPDATE pipeline_task SET cloud_file_id='another-file' WHERE id=?",(task['id'],))
    with pytest.raises(EpisodeIdentityError,match='selection_changed'):
        assert_task_file_evidence(conn,task['id'])
    conn.rollback()
    with pytest.raises(EpisodeIdentityError,match='content_changed'):
        assert_same_received_content(file,{'id':file.file_id,'size':101,'sha1':'a'*40})
    with pytest.raises(EpisodeIdentityError,match='content_changed'):
        assert_same_received_content(file,{'id':file.file_id,'size':100,'sha1':'b'*40})


def test_observation_cannot_switch_to_another_file_after_attachment(bound):
    conn,task,observation,file=prepared(bound)
    conn.execute('BEGIN IMMEDIATE')
    attach_task_file_evidence(conn,task['id'],observation,file.file_id)
    row=conn.execute('SELECT * FROM episode_original_file_observation WHERE id=?',(observation,)).fetchone()
    source_json=json.loads(row['source_claim_json'])
    from app.contracts.episode_identity import SourceClaim
    source_json['episodes']=tuple(source_json['episodes'])
    alternate=OriginalFileObservation('other-file','真正原始目录/沧元图 S02E01.mkv',100,'a'*40)
    newer=record_original_observation(conn,SourceClaim(**source_json),[alternate],stage='received',complete=True,transfer_job_id=row['transfer_job_id'])
    with pytest.raises(EpisodeIdentityError,match='evidence_frozen'):
        attach_task_file_evidence(conn,task['id'],newer,alternate.file_id)
    assert conn.execute('SELECT file_id FROM episode_task_file_evidence WHERE task_id=?',(task['id'],)).fetchone()[0] == file.file_id
    conn.rollback()


def test_source_and_task_evidence_rollback_together_without_resetting_submit_guard(bound):
    conn,task,observation,file=prepared(bound)
    conn.execute('BEGIN IMMEDIATE')
    attach_task_file_evidence(conn,task['id'],observation,file.file_id)
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM episode_task_file_evidence').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0] == 1
    assert EpisodeIdentityStore(conn).execution_enabled()
