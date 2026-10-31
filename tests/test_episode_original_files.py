"""Original file evidence is positive, bounded and independent of generated names."""
from dataclasses import asdict
import json

import pytest

from app.contracts.episode_identity import EpisodeIdentityError, NativeCoordinate
from app.contracts.episode_source import OriginalFileObservation
from app.services.episode_identity import EpisodeResolver
from app.services.episode_identity.files import (
    capture_original_files,record_acquisition_conflict,record_original_observation,resolve_original_files,
)
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_provider_publication import published as published,observation,republish
from test_episode_source_store import prepare


def test_capture_removes_generated_root_and_never_uses_size_as_identity():
    files=capture_original_files([{'id':'f1','path':'/incoming/自动生成的剧名/真正分享/沧元图100.mkv',
        'name':'沧元图100.mkv','size':100}],'/incoming/自动生成的剧名')
    assert files == (OriginalFileObservation('f1','真正分享/沧元图100.mkv',100),)
    with pytest.raises(EpisodeIdentityError,match='outside_transfer_root'):
        capture_original_files([{'id':'f2','path':'/other/file.mkv','name':'file.mkv'}],'/incoming/自动生成的剧名')
    with pytest.raises(EpisodeIdentityError,match='path_invalid'):
        capture_original_files([{'id':'f2','path':'/incoming/../else/file.mkv','name':'file.mkv'}],'/incoming')


def test_explicit_original_file_and_unseasoned_caption_share_identity_without_inheriting_a_season(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN')
    source=EpisodeSourceStore(conn).claim(ids[0])
    matches=resolve_original_files(conn,source,[OriginalFileObservation('file','原始分享/沧元图 S01E100.mkv',100)])
    assert matches[0].state == 'resolved'
    proof=EpisodeResolver(conn).resolve(source)
    assert matches[0].episode_ids == proof.targets
    assert matches[0].query.season == 1
    assert proof.matches[0].output == NativeCoordinate(229192,1,100)
    conn.rollback()


def test_confirmed_split_numbering_applies_to_same_explicit_file_but_not_an_invented_season(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图S02E01')
    conn.execute('BEGIN IMMEDIATE')
    store=EpisodeSourceStore(conn)
    store.confirm(ids[0],expected_revision=1,mode='seasonal',variant_id='group:split')
    source=store.claim(ids[0])
    matches=resolve_original_files(conn,source,[
        OriginalFileObservation('split','真实包/沧元图 S02E01.mkv',5),
        OriginalFileObservation('absolute','真实包/沧元图54.mkv',5),
        OriginalFileObservation('unseasoned','真实包/沧元图 EP01.mkv',5),
    ])
    assert matches[0].state == matches[1].state == 'resolved'
    assert matches[0].episode_ids == matches[1].episode_ids
    assert matches[0].query.mode == 'seasonal' and matches[1].query.mode == 'auto'
    assert matches[2].state == 'ambiguous'
    conn.rollback()


def test_confirmed_positive_file_does_not_depend_on_an_unrelated_unknown_episode(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图S02E01')
    conn.execute('BEGIN IMMEDIATE')
    store=EpisodeSourceStore(conn)
    store.confirm(ids[0],expected_revision=1,mode='seasonal',variant_id='group:split')
    source=store.claim(ids[0]);conn.commit()
    republish(conn,observation(missing_id=100))
    conn.execute('BEGIN')
    matches=resolve_original_files(conn,source,[OriginalFileObservation('known','真实包/沧元图 S02E01.mkv',5),
        OriginalFileObservation('unknown','真实包/沧元图 S02E100.mkv',5)])
    assert matches[0].state=='resolved' and matches[0].query.mode=='seasonal'
    assert matches[1].state!='resolved'
    conn.rollback()


def test_size_and_largest_file_do_not_identify_an_episode_and_composites_stay_separate(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN')
    source=EpisodeSourceStore(conn).claim(ids[0])
    matches=resolve_original_files(conn,source,[
        OriginalFileObservation('huge','video.mkv',999999999),
        OriginalFileObservation('compound','沧元图S01E01-E02.mkv',100),
        OriginalFileObservation('unrelated','灵笼S01E100.mkv',100),
    ])
    assert all(m.state != 'resolved' for m in matches)
    assert matches[1].reason == 'compound_file_requires_review'
    assert matches[2].reason == 'original_work_not_confirmed'
    conn.rollback()


def test_partial_list_allows_positive_file_proof_but_never_absence(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN IMMEDIATE')
    source=EpisodeSourceStore(conn).claim(ids[0]);target=EpisodeResolver(conn).resolve(source).targets[0]
    files=[OriginalFileObservation('f','沧元图99.mkv',100)]
    observation=record_original_observation(conn,source,files,stage='share',complete=False)
    with pytest.raises(EpisodeIdentityError,match='partial_files_cannot_prove_absence'):
        record_acquisition_conflict(conn,observation,target,'complete_files_do_not_contain_target')
    assert conn.execute('SELECT count(*) FROM episode_acquisition_conflict').fetchone()[0] == 0
    # A selected file positively identified as another episode can be recorded
    # even when the rest of the directory has not been enumerated.
    record_acquisition_conflict(conn,observation,target,'file_target_conflict',selected_file_id='f')
    assert EpisodeResolver(conn).resolve(source).reason == 'file_observation_conflict'
    conn.rollback()


def test_complete_but_unrecognized_files_do_not_prove_absence(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN IMMEDIATE')
    source=EpisodeSourceStore(conn).claim(ids[0]);target=EpisodeResolver(conn).resolve(source).targets[0]
    observation=record_original_observation(conn,source,[OriginalFileObservation('f','video.mkv',100)],stage='received',complete=True)
    with pytest.raises(EpisodeIdentityError,match='absence_not_proven'):
        record_acquisition_conflict(conn,observation,target,'complete_files_do_not_contain_target')
    assert conn.execute('SELECT count(*) FROM episode_acquisition_conflict').fetchone()[0] == 0
    conn.rollback()


def test_complete_resolved_missing_target_records_a_real_conflict_and_keeps_originals(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN IMMEDIATE')
    source=EpisodeSourceStore(conn).claim(ids[0]);target=EpisodeResolver(conn).resolve(source).targets[0]
    files=[OriginalFileObservation('f','沧元图99.mkv',100)]
    observation=record_original_observation(conn,source,files,stage='received',complete=True)
    record_acquisition_conflict(conn,observation,target,'complete_files_do_not_contain_target')
    row=conn.execute('SELECT * FROM episode_original_file_observation WHERE id=?',(observation,)).fetchone()
    assert json.loads(row['files_json']) == [asdict(f) for f in files]
    assert json.loads(row['source_claim_json'])['declaration_id'] == source.declaration_id
    assert EpisodeResolver(conn).resolve(source).status == 'conflict'
    conn.rollback()


def test_file_queries_are_batched_and_cancel_checkpoint_is_not_absorbed(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN')
    source=EpisodeSourceStore(conn).claim(ids[0])
    def count(size):
        statements=[]
        conn.set_trace_callback(statements.append)
        try:
            values=resolve_original_files(conn,source,[OriginalFileObservation(str(n),f'沧元图 S01E{n:03}.mkv',n) for n in range(1,size+1)])
            assert all(m.state=='resolved' for m in values)
        finally:conn.set_trace_callback(None)
        return sum(s.lstrip().upper().startswith('SELECT') for s in statements)
    assert count(10) == count(100) <= 12
    def cancel():raise InterruptedError('stopped')
    with pytest.raises(InterruptedError):
        resolve_original_files(conn,source,[OriginalFileObservation('f','沧元图100.mkv',1)],checkpoint=cancel)
    conn.rollback()


def test_bounded_capture_stops_enumeration_without_consuming_the_whole_iterator(monkeypatch):
    from app.services.episode_identity import files as module
    monkeypatch.setattr(module,'MAX_ORIGINAL_FILES',2)
    consumed=[]
    def entries():
        for n in range(100):
            consumed.append(n)
            yield {'id':str(n),'name':f'{n}.mkv','path':f'/incoming/{n}.mkv'}
    with pytest.raises(EpisodeIdentityError,match='limit'):
        capture_original_files(entries(),'/incoming')
    assert consumed == [0,1,2]


def test_original_season_folder_is_used_but_conflicting_season_is_not_rewritten(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图S02E01')
    conn.execute('BEGIN IMMEDIATE')
    store=EpisodeSourceStore(conn);store.confirm(ids[0],expected_revision=1,mode='seasonal',variant_id='group:split')
    source=store.claim(ids[0])
    matches=resolve_original_files(conn,source,[
        OriginalFileObservation('f','原始包/Season 2/01.mkv',100),
        OriginalFileObservation('g','原始包/Season 3/沧元图S02E01.mkv',100),
    ])
    assert matches[0].state == 'resolved'
    assert matches[1].state == 'conflict'
    # No mapping or original name is rewritten to force a match.
    assert matches[1].file.original_relative_path == '原始包/Season 3/沧元图S02E01.mkv'
    conn.rollback()


def test_archive_still_verifies_original_files_after_caption_changes_without_replaying_a_download(published):
    conn,_,_,_=published
    _,origin,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN');source=EpisodeSourceStore(conn).claim(ids[0]);conn.rollback()
    with conn:conn.execute("UPDATE resource_origin SET title='沧元图99' WHERE id=?",(origin,))
    conn.execute('BEGIN')
    assert EpisodeResolver(conn).resolve(source).status == 'conflict'
    assert resolve_original_files(conn,source,[OriginalFileObservation('f','沧元图100.mkv',1)])[0].state == 'resolved'
    conn.rollback()
