"""Real SQLite publication joins observations, finite maps and conflict facts."""
from dataclasses import replace
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import sqlite3
import subprocess
import sys

import pytest

from app.contracts.episode_identity import NativeCoordinate, ResolutionStatus, SourceClaim, canonical_json, resolution_leaf, utc_stamp
from app.contracts.episode_metadata import ProviderEpisode, ProviderGroup, ProviderSeason, ProviderSegment, ProviderSnapshot
from app.db import Database
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeIdentityStore, EpisodeResolver
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from app.services.episode_identity.resolver import source_fingerprint


def observation(*, missing_id: int | None = None, count: int = 100) -> ProviderSnapshot:
    episodes = tuple(ProviderEpisode(None if n == missing_id else 1000+n,NativeCoordinate(229192,1,n),
                                     '同名占位','2020-01-01') for n in range(1,count+1))
    split = ProviderGroup('split',7,2,2,(
        ProviderSegment('two',1,(replace(episodes[53],order=0),)),
        ProviderSegment('three',2,(replace(episodes[65],order=0),)),
    ),utc_stamp(),None)
    return ProviderSnapshot(229192,utc_stamp(),'沧元图','2020-01-01',
                            (ProviderSeason(1,count,episodes,utc_stamp(),None),),(split,),None)


@pytest.fixture
def published(tmp_path):
    conn = sqlite3.connect(tmp_path/'publication.sqlite'); conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    Database.run_migrations(conn)
    _,origin = ResourceCatalog(conn).ingest('telegram','沧元图 S02E54','https://115.com/s/finite-proof')
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(observation(),expected_revision=0)
    snapshot = publish_observations(conn,229192)
    conn.commit()
    series = conn.execute('SELECT id FROM episode_series').fetchone()[0]
    claim = SourceClaim(series,origin,source_fingerprint(conn,origin),(54,),2)
    yield conn,series,claim,snapshot
    conn.close()


def resolve(conn, claim):
    conn.execute('BEGIN')
    try:
        return EpisodeResolver(conn).resolve(claim)
    finally:
        conn.rollback()


def republish(conn, value):
    revision = conn.execute('SELECT revision FROM episode_provider_head WHERE tmdb_id=229192').fetchone()[0]
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(value,expected_revision=revision)
    publish_observations(conn,229192)
    conn.commit()


def test_true_group_coordinates_preserve_native_output_and_do_not_extrapolate(published):
    conn,series,claim,_ = published
    split = resolve(conn,replace(claim,episodes=(1,),mode='seasonal',variant_id='group:split'))
    assert split.status == ResolutionStatus.RESOLVED
    assert split.matches[0].output == NativeCoordinate(229192,1,54)
    third = resolve(conn,replace(claim,season=3,episodes=(1,),mode='seasonal',variant_id='group:split'))
    assert third.matches[0].output == NativeCoordinate(229192,1,66)
    assert resolve(conn,replace(claim,season=3,episodes=(2,),mode='seasonal',variant_id='group:split')).status == ResolutionStatus.CONFLICT
    assert resolve(conn,replace(claim,episodes=(1,))).status == ResolutionStatus.AMBIGUOUS
    unique = resolve(conn,replace(claim,season=None,episodes=(100,)))
    assert unique.status == ResolutionStatus.RESOLVED and unique.matches[0].output.episode == 100
    assert not EpisodeIdentityStore(conn).execution_enabled()


def test_unknown_id_blocks_its_own_coordinate_without_erasing_other_proofs(published):
    conn,_,claim,_ = published
    previous = resolve(conn,claim)
    value = observation(missing_id=100)
    assert value.coverage_complete and not value.complete
    republish(conn,value)
    current = resolve(conn,claim)
    assert current.status == ResolutionStatus.RESOLVED
    assert previous.dependency_sha256 == current.dependency_sha256
    blocked = resolve(conn,replace(claim,season=None,episodes=(54,100)))
    assert blocked.status == ResolutionStatus.INCOMPLETE
    assert resolution_leaf(blocked,54).status == ResolutionStatus.RESOLVED
    assert resolution_leaf(blocked,100).status == ResolutionStatus.INCOMPLETE
    assert conn.execute('SELECT state FROM episode_external_alias WHERE episode=100').fetchone()[0] == 'active'


def test_unrelated_growth_keeps_proof_and_changes_neither_identity_nor_output(published):
    conn,_,claim,_ = published
    previous = resolve(conn,claim)
    republish(conn,observation(count=101))
    current = resolve(conn,claim)
    assert current.dependency_sha256 == previous.dependency_sha256
    assert current.targets == previous.targets and current.matches == previous.matches


def test_changed_provider_is_a_conflict_and_never_reassigns_old_identity(published):
    conn,_,claim,_ = published
    before = resolve(conn,claim)
    value = observation()
    rows = tuple(replace(e,provider_id=99999) if e.native.episode == 54 else e for e in value.seasons[0].episodes)
    republish(conn,replace(value,seasons=(replace(value.seasons[0],episodes=rows),)))
    after = resolve(conn,claim)
    assert after.status == ResolutionStatus.INCOMPLETE
    old = conn.execute('SELECT * FROM episode_external_alias WHERE episode=54').fetchone()
    assert old['state'] == 'conflict' and old['episode_id'] == before.targets[0] and old['tmdb_episode_id'] == 1054
    issue = conn.execute('SELECT * FROM episode_mapping_issue WHERE episode=54').fetchone()
    assert issue['state'] == 'open' and issue['previous_episode_id'] == before.targets[0]


def test_cache_and_index_have_one_atomic_boundary_and_stale_cache_cannot_infer(published):
    conn,_,claim,snapshot = published
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(observation(count=101),expected_revision=1)
    pending = EpisodeResolver(conn).resolve(claim)
    assert pending.status == ResolutionStatus.INCOMPLETE and pending.reason == 'metadata_publication_pending'
    publish_observations(conn,229192)
    assert EpisodeResolver(conn).resolve(claim).status == ResolutionStatus.RESOLVED
    conn.rollback()
    assert conn.execute('SELECT active_snapshot_id FROM episode_series').fetchone()[0] == snapshot
    assert conn.execute('SELECT revision FROM episode_provider_head').fetchone()[0] == 1
    past = (datetime.now(timezone.utc)-timedelta(hours=7)).isoformat()
    republish(conn,replace(observation(),fetched_at=past))
    assert resolve(conn,claim).status == ResolutionStatus.INCOMPLETE
    explicit = resolve(conn,replace(claim,season=1,mode='native'))
    assert explicit.status == ResolutionStatus.INCOMPLETE


def test_full_native_list_can_withdraw_but_partial_observation_cannot_prove_absence(published):
    conn,_,claim,_ = published
    value = observation()
    episodes = tuple(e for e in value.seasons[0].episodes if e.native.episode != 54)
    partial = replace(value,seasons=(replace(value.seasons[0],episodes=episodes,error='partial'),))
    republish(conn,partial)
    assert conn.execute('SELECT state FROM episode_external_alias WHERE episode=54').fetchone()[0] == 'active'
    assert resolve(conn,claim).status == ResolutionStatus.INCOMPLETE
    complete = replace(value,seasons=(replace(value.seasons[0],episodes=episodes,expected_count=99),))
    republish(conn,complete)
    assert conn.execute('SELECT state FROM episode_external_alias WHERE episode=54').fetchone()[0] == 'withdrawn'
    assert resolve(conn,claim).status != ResolutionStatus.RESOLVED


def test_specials_are_separate_and_unavailable_specials_do_not_infer_main_episode(published):
    conn,_,claim,_ = published
    value = observation()
    special = ProviderEpisode(999,NativeCoordinate(229192,0,100),'特别篇',None)
    republish(conn,replace(value,seasons=(*value.seasons,ProviderSeason(0,1,(special,),utc_stamp(),None))))
    main = resolve(conn,replace(claim,season=None,episodes=(100,)))
    extra = resolve(conn,replace(claim,season=0,episodes=(100,)))
    assert main.matches[0].output.season == 1 and extra.matches[0].output.season == 0
    assert main.targets != extra.targets


def test_failed_specials_fetch_does_not_block_complete_main_scope(published):
    conn,_,claim,_ = published
    value = observation()
    republish(conn,replace(value,seasons=(*value.seasons,ProviderSeason(0,1,(),None,'season_sync_failed'))))
    assert resolve(conn,replace(claim,season=None,episodes=(100,))).status == ResolutionStatus.RESOLVED
    assert resolve(conn,replace(claim,season=0,episodes=(100,))).status == ResolutionStatus.INCOMPLETE


def test_group_specials_do_not_silently_shift_main_seasons_or_hide_alternative_interpretation(published):
    conn,_,claim,_ = published
    value = observation()
    special = ProviderEpisode(999,NativeCoordinate(229192,0,1),'特别篇',None,0)
    first = tuple(replace(e,order=n) for n,e in enumerate(value.seasons[0].episodes[:53]))
    second = tuple(replace(e,order=n) for n,e in enumerate(value.seasons[0].episodes[53:]))
    group = ProviderGroup('with-specials',7,3,101,(
        ProviderSegment('specials',0,(special,)),ProviderSegment('first',1,first),ProviderSegment('second',2,second)),utc_stamp(),None)
    republish(conn,replace(value,seasons=(*value.seasons,ProviderSeason(0,1,(special,),utc_stamp(),None)),groups=(group,)))
    claim = replace(claim,season=2,episodes=(1,))
    assert resolve(conn,claim).status == ResolutionStatus.AMBIGUOUS
    normalized = resolve(conn,replace(claim,mode='seasonal',variant_id='normalized-group:with-specials'))
    raw = resolve(conn,replace(claim,mode='seasonal',variant_id='group:with-specials'))
    assert normalized.matches[0].output == NativeCoordinate(229192,1,54)
    assert raw.matches[0].output == NativeCoordinate(229192,1,1)
    assert resolve(conn,replace(claim,season=None,episodes=(100,))).status == ResolutionStatus.RESOLVED
    assert resolve(conn,replace(claim,season=0)).matches[0].output.season == 0


@pytest.mark.parametrize('stop_after',['cache','publication','commit'])
def test_process_exit_keeps_cache_and_map_on_the_same_committed_generation(published,stop_after):
    conn,_,claim,snapshot = published
    path = conn.execute('PRAGMA database_list').fetchone()['file']
    code = '''
import os,sqlite3,sys
from app.services.episode_identity.metadata_store import EpisodeMetadataStore,decode_observation
from app.services.episode_identity.publication import publish_observations
c=sqlite3.connect(sys.argv[1]);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON')
c.execute('BEGIN IMMEDIATE')
EpisodeMetadataStore(c).save(decode_observation(sys.stdin.read()),expected_revision=1)
if sys.argv[2]=='cache':os._exit(0)
publish_observations(c,229192)
if sys.argv[2]=='commit':c.commit()
os._exit(0)
'''
    subprocess.run([sys.executable,'-c',code,path,stop_after],input=canonical_json(asdict(observation(count=101))),
                   text=True,check=True,timeout=20)
    head = conn.execute('SELECT revision FROM episode_provider_head').fetchone()[0]
    current = conn.execute('SELECT active_snapshot_id FROM episode_series').fetchone()[0]
    assert head == (2 if stop_after == 'commit' else 1)
    assert (current == snapshot) == (stop_after != 'commit')
    assert resolve(conn,claim).status == ResolutionStatus.RESOLVED
    assert resolve(conn,replace(claim,season=None,episodes=(101,))).status == (
        ResolutionStatus.RESOLVED if stop_after == 'commit' else ResolutionStatus.CONFLICT)


def test_resolution_query_count_is_independent_of_episodes_and_avoids_full_provider_lookup(published):
    conn,_,claim,_ = published
    def counted():
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            assert resolve(conn,claim).status == ResolutionStatus.RESOLVED
        finally:
            conn.set_trace_callback(None)
        return sum(s.lstrip().upper().startswith('SELECT') for s in statements)
    initial = counted()
    republish(conn,observation(count=2000))
    assert counted() == initial <= 10
    head = conn.execute('SELECT snapshot_id FROM episode_provider_head').fetchone()[0]
    plan = conn.execute('EXPLAIN QUERY PLAN SELECT air_date FROM episode_provider_episode WHERE snapshot_id=? AND season=? AND episode=?',
                        (head,1,100)).fetchall()
    assert any('SEARCH' in row['detail'] for row in plan)
    assert not any('SCAN' in row['detail'] for row in plan)
