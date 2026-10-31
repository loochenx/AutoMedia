"""Freshness is scoped to the proof's real numbering and output providers."""
from dataclasses import replace
from datetime import datetime,timedelta,timezone

import pytest

from app.contracts.episode_identity import CoordinateQuery,EpisodeIdentityError,ResolutionStatus,coordinate_leaf
from app.db import SubscriptionRepo
from app.job_center.episode_identity_jobs import EpisodeIdentityJobDependencies,EpisodeIdentityJobs
from app.job_center.store import JobStore
from app.services.episode_identity import EpisodeResolver
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from test_episode_associations import add_secondary,command
from app.services.episode_identity.associations import associate_series
from test_episode_provider_publication import published as published,observation
from test_episode_source_store import prepare
from app.services.episode_identity.source_store import EpisodeSourceStore


def associate_unmapped(published):
    conn,series,_,_=published
    value=add_secondary(conn)
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**command(conn));conn.commit()
    return conn,series,value


def test_unrelated_stale_namespace_does_not_block_confirmed_group_or_primary_native_output(published):
    conn,series,secondary=associate_unmapped(published)
    older=(datetime.now(timezone.utc)-timedelta(hours=7)).isoformat()
    value=replace(secondary,fetched_at=older,seasons=tuple(replace(s,synced_at=older) for s in secondary.seasons))
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(value,expected_revision=1);publish_observations(conn,987654);conn.commit()
    conn.execute('BEGIN')
    resolver=EpisodeResolver(conn)
    assert resolver.resolve_coordinates(CoordinateQuery(series,(1,),2,'seasonal',variant_id='group:split')).matches[0].output.episode==54
    assert resolver.resolve_coordinates(CoordinateQuery(series,(100,),1,'native',source_tmdb_id=229192)).status==ResolutionStatus.RESOLVED
    assert resolver.resolve_coordinates(CoordinateQuery(series,(100,),None)).status==ResolutionStatus.INCOMPLETE
    assert resolver.resolve_coordinates(CoordinateQuery(series,(1,),2,'native',source_tmdb_id=987654)).status==ResolutionStatus.INCOMPLETE
    conn.rollback()


def test_manually_selected_scheme_cannot_bypass_expired_output_metadata(published):
    conn,series,claim,_=published
    conn.execute('BEGIN')
    resolver=EpisodeResolver(conn)
    future=datetime.now(timezone.utc)+timedelta(hours=7)
    query=CoordinateQuery(series,(1,),2,'seasonal',variant_id='group:split')
    assert resolver.resolve_coordinates(query,now=future).status==ResolutionStatus.INCOMPLETE
    assert resolver.resolve(replace(claim,episodes=(1,),mode='seasonal',variant_id='group:split'),now=future).status==ResolutionStatus.INCOMPLETE
    conn.rollback()


def test_batched_coordinates_keep_each_numbers_freshness_dependency_separate(published):
    conn,series,_,_=published
    secondary=add_secondary(conn,season=1)
    conn.execute('BEGIN IMMEDIATE');associate_series(conn,**command(conn));conn.commit()
    older=(datetime.now(timezone.utc)-timedelta(hours=7)).isoformat()
    value=replace(secondary,fetched_at=older,seasons=tuple(replace(s,synced_at=older) for s in secondary.seasons))
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(value,expected_revision=1);publish_observations(conn,987654);conn.commit()
    claims=[]
    for number in (1,100):
        _,_,ids=prepare(published,f'沧元图{number}',url=f'https://115.com/s/freshness-{number}')
        conn.execute('BEGIN')
        claims.append(replace(EpisodeSourceStore(conn).claim(ids[0]),mode='continuous'))
        conn.rollback()
    conn.execute('BEGIN')
    resolver=EpisodeResolver(conn)
    numeric=resolver.resolve_coordinates(CoordinateQuery(series,(1,100),None,'continuous'))
    assert coordinate_leaf(numeric,1).status==ResolutionStatus.INCOMPLETE
    assert coordinate_leaf(numeric,100).status==ResolutionStatus.RESOLVED
    batched=resolver.resolve_many(claims)
    assert batched==[resolver.resolve(claim) for claim in claims]
    assert batched[0].status==ResolutionStatus.INCOMPLETE and batched[1].status==ResolutionStatus.RESOLVED
    conn.rollback()


def test_unknown_variant_dependencies_wait_for_rebuild_instead_of_using_another_provider(published):
    conn,series,_,snapshot=published
    with conn:conn.execute("DELETE FROM episode_index_variant_owner WHERE snapshot_id=? AND variant_id='group:split'",(snapshot,))
    conn.execute('BEGIN')
    result=EpisodeResolver(conn).resolve_coordinates(CoordinateQuery(series,(1,),2,'seasonal',variant_id='group:split'))
    assert result.status==ResolutionStatus.INCOMPLETE and result.reason=='index_variant_dependencies_pending'
    conn.rollback()


def test_missing_derivation_is_durably_queued_without_network_in_scheduler(published):
    conn,_,_,snapshot=published
    SubscriptionRepo(conn).add({'id':'sub','title':'沧元图','kind':'tv','tmdb_id':229192,'enabled':True})
    jobs=JobStore(conn);handler=EpisodeIdentityJobs(EpisodeIdentityJobDependencies(conn,jobs,lambda _:None,None))
    assert not [identifier for identifier in handler.enqueue_due() if jobs.get(identifier)['kind']=='episode_metadata_sync']
    with conn:conn.execute('DELETE FROM episode_index_derivation WHERE snapshot_id=?',(snapshot,))
    ids=handler.enqueue_due()
    metadata=[identifier for identifier in ids if jobs.get(identifier)['kind']=='episode_metadata_sync']
    assert len(metadata)==1
    assert not [identifier for identifier in handler.enqueue_due() if jobs.get(identifier)['kind']=='episode_metadata_sync']


@pytest.mark.parametrize('limit',['bytes','variants'])
def test_publication_budget_rolls_back_the_new_head_aliases_and_snapshot(published,monkeypatch,limit):
    from app.services.episode_identity import publication
    conn,_,_,snapshot=published
    before=tuple(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in ('episode_index_snapshot','episode_provider_snapshot','episode_identity','episode_index_variant_owner'))
    monkeypatch.setattr(publication,'MAX_PUBLISHED_OBSERVATION_BYTES' if limit=='bytes' else 'MAX_PUBLISHED_VARIANTS',1)
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError,match='publication_limit'):
        with conn:
            EpisodeMetadataStore(conn).save(observation(count=101),expected_revision=1)
            publish_observations(conn,229192)
    assert tuple(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in ('episode_index_snapshot','episode_provider_snapshot','episode_identity','episode_index_variant_owner'))==before
    assert conn.execute('SELECT active_snapshot_id FROM episode_series').fetchone()[0]==snapshot
