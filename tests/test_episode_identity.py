"""Identity/index compatibility foundations, using real SQLite transactions."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from app.contracts.episode_identity import (
    EpisodeIdentityError, IndexEntry, NativeCoordinate, ResolutionStatus, SourceClaim,
)
from app.db import Database
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeIdentityStore, EpisodeResolver
from app.services.episode_identity.resolver import source_fingerprint


@contextmanager
def writing(conn):
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@pytest.fixture
def indexed(tmp_path):
    conn=sqlite3.connect(tmp_path/'identity.sqlite');conn.row_factory=sqlite3.Row
    Database.run_migrations(conn)
    store=EpisodeIdentityStore(conn)
    with writing(conn):
        series=store.register_series(229192)
        ids={n:store.register_native(NativeCoordinate(229192,1,n),tmdb_episode_id=1000+n) for n in range(1,101)}
        special=store.register_native(NativeCoordinate(229192,0,100),tmdb_episode_id=2000)
        entries=[IndexEntry('continuous',1,n,eid) for n,eid in ids.items()]
        for n,eid in ids.items():
            season,episode=(1,n) if n<=53 else (2,n-53) if n<=65 else (3,n-65)
            entries.append(IndexEntry('seasonal',season,episode,eid))
        entries.extend([IndexEntry(s,0,100,special) for s in ('continuous','seasonal')])
        manifest={'sources':[{'tmdbId':229192,'expectedSeasons':[1],'receivedSeasons':[1],'groupsComplete':True,'expectedEpisodeCounts':{'1':100},'receivedEpisodeCounts':{'1':100}}],
                  'continuousComplete':True,'seasonalComplete':True}
        snap=store.publish(series,0,entries,manifest=manifest,fetched_at=datetime.now(timezone.utc).isoformat())
    catalog=ResourceCatalog(conn)
    _,origin=catalog.ingest('telegram','沧元图 S02E54','https://115.com/s/identity-proof')
    claim=SourceClaim(series,origin,source_fingerprint(conn,origin),(54,),2)
    yield conn,store,series,ids,entries,manifest,snap,claim
    conn.close()


@contextmanager
def reading(conn):
    conn.execute('BEGIN')
    try:yield EpisodeResolver(conn)
    finally:conn.rollback()


def republish(indexed,**changes):
    conn,store,series,_ids,entries,manifest,_snap,_claim=indexed
    manifest={**manifest,**changes.pop('manifest',{})}
    revision=conn.execute('SELECT revision FROM episode_series WHERE id=?',(series,)).fetchone()[0]
    with writing(conn):
        return store.publish(series,revision,changes.pop('entries',entries),manifest=manifest,
                             fetched_at=changes.pop('fetched_at',datetime.now(timezone.utc).isoformat()))


def test_foundation_defaults_disabled_and_explicit_transactions(indexed):
    conn,store,series,ids,*_=indexed
    assert not store.execution_enabled()
    with pytest.raises(RuntimeError,match='caller_transaction'):store.register_series(42)
    with pytest.raises(RuntimeError,match='read_snapshot'):EpisodeResolver(conn).resolve(indexed[-1])
    with writing(conn):
        assert store.register_series(229192)==series
        assert store.register_native(NativeCoordinate(229192,1,54),tmdb_episode_id=1054)==ids[54]


def test_two_numbering_modes_resolve_one_content_without_changing_output(indexed):
    conn,_store,_series,ids,*_=indexed;claim=indexed[-1]
    with reading(conn) as resolver:
        continuous=resolver.resolve(claim)
        seasonal=resolver.resolve(replace(claim,season=2,episodes=(1,),mode='seasonal'))
        assert continuous.status==seasonal.status==ResolutionStatus.RESOLVED
        assert continuous.targets==seasonal.targets==(ids[54],)
        assert continuous.matches[0].output==NativeCoordinate(229192,1,54)
        assert resolver.resolve(replace(claim,episodes=(1,))).status==ResolutionStatus.AMBIGUOUS
        assert resolver.resolve(replace(claim,season=3,episodes=(66,))).targets==(ids[66],)
        assert resolver.resolve(replace(claim,season=99,episodes=(1,))).status==ResolutionStatus.CONFLICT


def test_unseasoned_unique_and_multi_season_candidates_and_specials(indexed):
    conn,_store,_series,ids,*_=indexed;claim=indexed[-1]
    with reading(conn) as resolver:
        unique=resolver.resolve(replace(claim,season=None,episodes=(100,)))
        assert unique.status==ResolutionStatus.RESOLVED and unique.targets==(ids[100],)
        assert unique.matches[0].output.season==1
        assert resolver.resolve(replace(claim,season=None,episodes=(10,))).status==ResolutionStatus.AMBIGUOUS
        special=resolver.resolve(replace(claim,season=0,episodes=(100,)))
        assert special.status==ResolutionStatus.RESOLVED and special.matches[0].output.season==0
        assert special.targets!=unique.targets


@pytest.mark.parametrize('change',[
    {'manifest':{'sources':[]}},{'manifest':{'seasonalComplete':False}},
    {'manifest':{'sources':[{'tmdbId':229192,'expectedSeasons':[1,2],'receivedSeasons':[1],'groupsComplete':True}]}},
    {'fetched_at':(datetime.now(timezone.utc)-timedelta(hours=7)).isoformat()},
])
def test_incomplete_and_expired_metadata_never_proves_uniqueness(indexed,change):
    republish(indexed,**change)
    with reading(indexed[0]) as resolver:
        assert resolver.resolve(replace(indexed[-1],season=None,episodes=(100,))).status==ResolutionStatus.INCOMPLETE
        expected=ResolutionStatus.INCOMPLETE if 'fetched_at' in change else ResolutionStatus.RESOLVED
        assert resolver.resolve(replace(indexed[-1],season=1,episodes=(100,),mode='native')).status==expected


def test_unrelated_index_changes_do_not_revoke_proof_but_relevant_changes_do(indexed):
    conn,_store,_series,ids,entries,*_=indexed
    claim=replace(indexed[-1],season=None,episodes=(100,))
    with reading(conn) as resolver:proof=resolver.resolve(claim)
    republish(indexed,entries=[replace(e,episode=36) if e.scheme=='seasonal' and e.episode_id==ids[99] else e for e in entries])
    with reading(conn) as resolver:assert resolver.validate(proof)
    changed=[e for e in entries if not(e.scheme=='seasonal' and e.episode_id==ids[99])]
    changed.append(IndexEntry('seasonal',2,100,ids[99]))
    republish(indexed,entries=changed)
    with reading(conn) as resolver:assert not resolver.validate(proof)


def test_source_changes_revoke_only_that_origin_and_do_not_replay(indexed):
    conn,*_=indexed;claim=indexed[-1]
    with reading(conn) as resolver:proof=resolver.resolve(claim)
    with writing(conn):conn.execute("UPDATE resource_origin SET title=title||' changed' WHERE id=?",(claim.origin_id,))
    with reading(conn) as resolver:
        result=resolver.resolve(claim)
        assert result.status==ResolutionStatus.CONFLICT and not resolver.validate(proof)
    assert conn.execute('SELECT count(*) FROM delivery_reservation').fetchone()[0]==0


def test_atomic_publication_cas_and_partial_failure(indexed):
    conn,store,series,ids,entries,manifest,snap,_=indexed
    with writing(conn):
        with pytest.raises(EpisodeIdentityError,match='revision_conflict'):
            store.publish(series,0,entries,manifest=manifest,fetched_at=datetime.now(timezone.utc).isoformat())
        with pytest.raises(sqlite3.IntegrityError):
            store.publish(series,1,[*entries,entries[0]],manifest=manifest,fetched_at=datetime.now(timezone.utc).isoformat())
    assert conn.execute('SELECT active_snapshot_id FROM episode_series WHERE id=?',(series,)).fetchone()[0]==snap
    assert conn.execute('SELECT count(*) FROM episode_index_snapshot').fetchone()[0]==1
    assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]


def test_primary_and_output_absence_are_distinct_from_ambiguous_numbering(indexed):
    conn,*_=indexed;claim=indexed[-1]
    with writing(conn):conn.execute('UPDATE episode_series SET primary_tmdb_id=NULL WHERE id=?',(claim.series_id,))
    with reading(conn) as resolver:
        assert resolver.resolve(claim).reason=='primary_tmdb_required'
    with writing(conn):
        conn.execute('UPDATE episode_series SET primary_tmdb_id=229192 WHERE id=?',(claim.series_id,))
        conn.execute("UPDATE episode_external_alias SET state='withdrawn' WHERE episode=54 AND season=1")
    with reading(conn) as resolver:
        assert resolver.resolve(claim).status==ResolutionStatus.INCOMPLETE
        assert resolver.resolve(replace(claim,mode='continuous')).reason=='native_output_coordinate_missing'


def test_register_native_identity_does_not_silently_reassign_existing_content(indexed):
    conn,store,*_=indexed
    with writing(conn):
        with pytest.raises(EpisodeIdentityError,match='coordinate_conflict'):
            store.register_native(NativeCoordinate(229192,1,54),tmdb_episode_id=7777)
        with pytest.raises(EpisodeIdentityError,match='explicit_relink'):
            store.register_native(NativeCoordinate(229192,2,1),tmdb_episode_id=1054)
    assert conn.execute('SELECT count(*) FROM episode_identity').fetchone()[0]==101


def test_migration_failure_rolls_back_and_old_facts_unchanged(tmp_path):
    from app.migrations import v95_episode_identity
    c=sqlite3.connect(tmp_path/'migration.sqlite')
    c.execute('CREATE TABLE schema_migration(version TEXT PRIMARY KEY,applied_at TEXT)')
    c.execute('CREATE TABLE business(value TEXT)');c.execute("INSERT INTO business VALUES('preserved')");c.commit()
    c.execute('CREATE TABLE episode_index_entry(sentinel TEXT)');c.commit();c.execute('BEGIN')
    with pytest.raises(sqlite3.OperationalError):v95_episode_identity.apply(c)
    c.rollback()
    assert c.execute("SELECT name FROM sqlite_master WHERE name='episode_series'").fetchone() is None
    assert c.execute('SELECT value FROM business').fetchone()[0]=='preserved'
    c.close()


def test_package_proofs_are_stored_per_coordinate_not_overwritten(indexed):
    from app.contracts.episode_identity import resolution_leaf
    conn,store,series,ids,*_=indexed
    _,origin=ResourceCatalog(conn).ingest('telegram','沧元图 S02E01-E02','https://115.com/s/two-episodes')
    claim=SourceClaim(series,origin,source_fingerprint(conn,origin),(1,2),2,'seasonal')
    with writing(conn):
        result=EpisodeResolver(conn).resolve(claim)
        store.record_resolution(result,confirmed_by='file')
    rows=conn.execute('SELECT claim_episode,proof_json FROM episode_source_resolution WHERE origin_id=? ORDER BY claim_episode',(origin,)).fetchall()
    assert [r['claim_episode'] for r in rows]==[1,2]
    import json
    assert [json.loads(r['proof_json'])['claim']['episodes'] for r in rows]==[[1],[2]]
    with reading(conn) as resolver:
        assert resolver.validate(resolution_leaf(result,1))
        assert resolver.validate(resolution_leaf(result,2))
    assert result.targets==tuple(sorted([ids[54],ids[55]]))


def test_bulk_resolution_uses_bounded_sql_queries(indexed):
    conn=indexed[0];statements=[]
    conn.set_trace_callback(statements.append)
    with reading(conn) as resolver:
        result=resolver.resolve(replace(indexed[-1],mode='native',season=1,episodes=tuple(range(1,101))))
        assert result.status==ResolutionStatus.RESOLVED and len(result.targets)==100
    conn.set_trace_callback(None)
    assert sum(s.lstrip().upper().startswith('SELECT') for s in statements)<=10


def test_terminal_count_index_preserves_existing_null_and_cutoff_semantics(indexed):
    conn=indexed[0]
    sql="""SELECT count(*) FROM pipeline_task
        WHERE state IN ('adopted','cancelled','completed')
        AND COALESCE(completed_at,updated_at)>COALESCE(
            (SELECT media_cleared_before FROM job_center_clear_state WHERE id=1),'')"""
    from app.db import SubscriptionRepo
    from app.pipeline_store import PipelineStore
    SubscriptionRepo(conn).add({'id':'count-sub','title':'计数验证','kind':'tv','tmdb_id':42,'enabled':False})
    store=PipelineStore(conn)
    for number,state in enumerate(('completed','adopted','cancelled','failed'),1):
        task,_=store.create_task({'id':'count-sub','title':'计数验证','kind':'tv','tmdb_id':42},1,number)
        with conn:
            conn.execute('UPDATE pipeline_task SET state=?,completed_at=?,updated_at=? WHERE id=?',
                         (state,None if number%2 else '2026-01-01','2026-02-01',task['id']))
    indexed_count=conn.execute(sql).fetchone()[0]
    assert indexed_count==3
    plan=' '.join(row['detail'] for row in conn.execute('EXPLAIN QUERY PLAN '+sql))
    assert 'pipeline_terminal_clearable' in plan
    with conn:conn.execute('DROP INDEX pipeline_terminal_clearable')
    assert conn.execute(sql).fetchone()[0]==indexed_count
    with conn:
        conn.execute("UPDATE job_center_clear_state SET media_cleared_before='2026-01-15' WHERE id=1")
    without=conn.execute(sql).fetchone()[0]
    from app.migrations.v96_terminal_task_count_index import apply
    # Recreate only the new index; the version fact is already recorded.
    with conn:
        conn.execute('DELETE FROM schema_migration WHERE version=?',('v96_terminal_task_count_index',))
        apply(conn)
    assert without==conn.execute(sql).fetchone()[0]==2

def test_readonly_episode_audit_groups_only_same_confirmed_episode_and_scope(indexed, tmp_path):
    import json
    from tools.episode_identity_audit import main

    conn, store, series, ids, *_ = indexed
    common = {'series_id': series, 'delivery_scope': 'tv-stock-1080p'}
    cases = [
        {**common, 'id': 'continuous', 'season': 1, 'episode': 54, 'mode': 'continuous'},
        {**common, 'id': 'seasonal', 'season': 2, 'episode': 1, 'mode': 'seasonal'},
        {**common, 'id': 'ambiguous', 'season': 2, 'episode': 1},
        {**common, 'id': 'special', 'season': 0, 'episode': 100},
        {**common, 'id': 'regular', 'season': 1, 'episode': 100},
        {**common, 'id': 'different-scope', 'season': 2, 'episode': 1,
         'mode': 'seasonal', 'delivery_scope': 'tv-stock-4k'},
        {**common, 'id': 'conflict', 'season': 99, 'episode': 1},
    ]
    before = tuple(conn.iterdump())
    case_file = tmp_path / 'cases.json'
    case_file.write_text(json.dumps(cases), encoding='utf-8')
    database = tmp_path / 'identity.sqlite'

    from contextlib import redirect_stdout
    from io import StringIO
    out = StringIO()
    with redirect_stdout(out):
        assert main([str(database), str(case_file)]) == 0

    result = json.loads(out.getvalue())
    assert result['counts_by_status'] == {'resolved': 5, 'ambiguous': 1, 'conflict': 1}
    assert result['overlap_candidates'] == [{
        'delivery_scope': 'tv-stock-1080p', 'episode_id': ids[54],
        'output': {'tmdb_id': 229192, 'season': 1, 'episode': 54},
        'case_ids': ['continuous', 'seasonal'],
    }]
    rows = {row['id']: row for row in result['cases']}
    assert rows['ambiguous']['canonical'] is None
    assert rows['special']['canonical']['season'] == 0
    assert rows['special']['canonical']['episode_id'] != rows['regular']['canonical']['episode_id']
    assert not store.execution_enabled()
    assert tuple(conn.iterdump()) == before


def test_readonly_episode_audit_does_not_group_stale_metadata(indexed, tmp_path):
    from tools.episode_identity_audit import audit

    conn, _store, series, *_ = indexed
    republish(indexed, fetched_at=(datetime.now(timezone.utc)-timedelta(hours=7)).isoformat())
    common = {'series_id': series, 'delivery_scope': 'same', 'mode': 'continuous'}
    before = tuple(conn.iterdump())
    result = audit(tmp_path / 'identity.sqlite', [
        {**common, 'id': 'continuous', 'episode': 54},
        {**common, 'id': 'seasonal', 'mode': 'seasonal', 'season': 2, 'episode': 1},
    ])
    assert result['counts_by_status'] == {'metadata_incomplete': 2}
    assert not result['overlap_candidates']
    assert tuple(conn.iterdump()) == before


def test_readonly_episode_audit_never_creates_a_missing_database(tmp_path):
    from tools.episode_identity_audit import audit

    missing = tmp_path / 'absent.sqlite'
    with pytest.raises(sqlite3.OperationalError):
        audit(missing, [{'id': 'case', 'series_id': 'series', 'episode': 1, 'delivery_scope': 'same'}])
    assert not missing.exists()


@pytest.mark.parametrize('episode', [True, 0, '54', {'value': 54}])
def test_readonly_episode_audit_rejects_invalid_episode_before_opening_db(tmp_path, episode):
    from tools.episode_identity_audit import audit

    missing = tmp_path / 'absent.sqlite'
    with pytest.raises(ValueError, match='positive episode number'):
        audit(missing, [{'id': 'case', 'series_id': 'series', 'episode': episode, 'delivery_scope': 'same'}])
    assert not missing.exists()
