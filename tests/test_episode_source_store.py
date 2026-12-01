"""Original source identity, independent file evidence and confirmation CAS."""
from dataclasses import replace
import json

import pytest

from app.contracts.episode_identity import EpisodeIdentityError, canonical_json, resolution_leaf, utc_stamp
from dataclasses import asdict
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeIdentityStore, EpisodeResolver
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_provider_publication import published as published


def prepare(published,title='沧元图S02E01-E02',*,url='https://115.com/s/source-statement'):
    conn,series,_,_=published
    catalog=ResourceCatalog(conn)
    resource,origin=catalog.ingest('telegram',title,url)
    catalog.bind_resource_to_media(resource,tmdb_id=229192,media_kind='tv',title='沧元图',season=2,episodes=[1,2],coverage_kind='episode')
    conn.execute('BEGIN IMMEDIATE')
    identifiers=EpisodeSourceStore(conn).prepare(origin,series)
    conn.commit()
    assert identifiers
    return resource,origin,identifiers


def test_original_claims_are_caller_owned_and_do_not_change_other_business_facts(published):
    conn,series,_,_=published
    resource,origin,ids=prepare(published)
    with pytest.raises(RuntimeError,match='caller_transaction'):
        EpisodeSourceStore(conn).prepare(origin,series)
    conn.execute('BEGIN')
    claim=EpisodeSourceStore(conn).claim(ids[0])
    assert claim.season == 2 and claim.episodes == (1,2) and claim.declaration_id == ids[0]
    assert EpisodeSourceStore(conn).prepare(origin,series) == ids
    assert conn.execute('SELECT revision FROM episode_source_statement_head WHERE statement_id=?',(ids[0],)).fetchone()[0] == 1
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM transfer_job').fetchone()[0] == 0
    assert conn.execute('SELECT share_url FROM resource_item WHERE id=?',(resource,)).fetchone()[0] == 'https://115.com/s/source-statement'


def test_confirm_one_coordinate_leaves_other_coordinates_independent_and_uses_cas(published):
    conn,_,_,_=published
    _,_,ids=prepare(published)
    store=EpisodeSourceStore(conn)
    conn.execute('BEGIN IMMEDIATE')
    chosen=store.confirm(ids[0],expected_revision=1,mode='seasonal',variant_id='group:split',episodes=(1,))
    assert chosen['revision'] == 2
    assert [(c.episodes,c.mode,c.variant_id) for c in store.claims(ids[0])] == [((1,),'seasonal','group:split'),((2,),'auto',None)]
    with pytest.raises(EpisodeIdentityError,match='revision_conflict'):
        store.confirm(ids[0],expected_revision=1,mode='continuous',episodes=(1,))
    with pytest.raises(EpisodeIdentityError,match='not_resolved'):
        store.confirm(ids[0],expected_revision=2,mode='seasonal',variant_id='group:split',episodes=(2,))
    assert len(store.claims(ids[0])) == 2
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM episode_statement_choice').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM episode_statement_resolution').fetchone()[0] == 0
    assert conn.execute('SELECT revision FROM episode_source_statement_head WHERE statement_id=?',(ids[0],)).fetchone()[0] == 1


def test_later_file_observations_or_repost_dates_do_not_rewrite_original_statement(published):
    conn,_,_,_=published
    _,origin,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN')
    store=EpisodeSourceStore(conn);claim=store.claim(ids[0]);before=EpisodeResolver(conn).resolve(claim)
    assert before.status == 'resolved' and before.matches[0].output.episode == 100
    conn.rollback()
    with conn:
        conn.execute("UPDATE resource_origin SET observed_coverage_json='{}',structured_season=3,season_guessed=0,published_at=? WHERE id=?",(utc_stamp(),origin))
    conn.execute('BEGIN')
    current=EpisodeResolver(conn).resolve(store.claim(ids[0]))
    assert current.dependency_sha256 == before.dependency_sha256
    row=conn.execute('SELECT * FROM episode_source_statement WHERE id=?',(ids[0],)).fetchone()
    assert row['claim_season'] == -1 and json.loads(row['original_json'])['title'] == '沧元图100'
    conn.rollback()


def test_changed_raw_source_withdraws_old_proof_and_preserves_immutable_statement(published):
    conn,series,_,_=published
    _,origin,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN');claim=EpisodeSourceStore(conn).claim(ids[0]);conn.rollback()
    with conn:conn.execute("UPDATE resource_origin SET title='沧元图99' WHERE id=?",(origin,))
    conn.execute('BEGIN IMMEDIATE')
    assert EpisodeResolver(conn).resolve(claim).status == 'conflict'
    newer=EpisodeSourceStore(conn).prepare(origin,series)
    assert newer != ids
    with pytest.raises(EpisodeIdentityError,match='withdrawn'):
        EpisodeSourceStore(conn).claim(ids[0])
    assert conn.execute('SELECT count(*) FROM episode_source_statement WHERE origin_id=?',(origin,)).fetchone()[0] == 2
    conn.rollback()


def test_bundle_does_not_borrow_another_works_number_even_when_both_are_bound(published):
    conn,series,_,_=published
    resource,origin,ids=prepare(published,'沧元图S02E01+灵笼S03E02')
    other=ResourceCatalog(conn)
    other.bind_resource_to_media(resource,tmdb_id=999999,media_kind='tv',title='灵笼',season=3,episodes=[2],coverage_kind='episode')
    conn.execute('BEGIN IMMEDIATE')
    other_series=EpisodeIdentityStore(conn).register_series(999999)
    more=EpisodeSourceStore(conn).prepare(origin,other_series)
    mine=EpisodeSourceStore(conn).claim(ids[0]);theirs=EpisodeSourceStore(conn).claim(more[0])
    assert mine.series_id == series and mine.episodes == (1,) and mine.season == 2
    assert theirs.series_id == other_series and theirs.episodes == (2,) and theirs.season == 3
    with pytest.raises(EpisodeIdentityError,match='claim_changed'):
        EpisodeSourceStore(conn).validate(replace(mine,episodes=(2,)))
    conn.rollback()


def test_offline_link_uses_original_filename_not_an_advertised_pack_or_size(published):
    conn,_,_,_=published
    _,_,ids=prepare(published,'沧元图 S02 全100集',url='ed2k://|file|沧元图100.mkv|55555|0123456789abcdef0123456789abcdef|/')
    conn.execute('BEGIN')
    claim=EpisodeSourceStore(conn).claim(ids[0])
    assert claim.season is None and claim.episodes == (100,)
    conn.rollback()


def test_known_file_conflict_prevents_another_automatic_attempt_and_is_not_a_metadata_gap(published):
    conn,_,_,_=published
    resource,_,ids=prepare(published,'沧元图100')
    conn.execute('BEGIN IMMEDIATE')
    claim=EpisodeSourceStore(conn).claim(ids[0]);proof=EpisodeResolver(conn).resolve(claim)
    conn.execute("INSERT INTO episode_original_file_observation VALUES('observation',?,?,NULL,'received','[]','digest',?,1,?)",(resource,ids[0],canonical_json(asdict(claim)),utc_stamp()))
    conn.execute("INSERT INTO episode_acquisition_conflict VALUES(?,?,'observation','wrong_episode','open',1,?)",(resource,proof.targets[0],utc_stamp()))
    blocked=EpisodeResolver(conn).resolve(claim)
    assert blocked.status == 'conflict' and blocked.reason == 'file_observation_conflict'
    assert resolution_leaf(blocked,100).status == 'conflict'
    assert not blocked.targets
    conn.rollback()
