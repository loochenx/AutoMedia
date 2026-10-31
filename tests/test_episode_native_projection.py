"""Finite display coordinates and cursor consistency across mapping edits."""
from dataclasses import replace
from datetime import datetime,timedelta,timezone

import pytest

from app.contracts.episode_identity import EpisodeIdentityError,NativeCoordinate
from app.services.episode_identity.associations import EpisodePair,associate_series
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.native_view import native_page
from app.services.episode_identity.projection import project_targets
from app.services.episode_identity.publication import publish_observations
from test_episode_associations import add_secondary,command
from test_episode_provider_publication import published as published,observation


def test_related_local_native_number_never_becomes_a_second_canonical_continuous_number(published):
    conn,_,_,_=published
    add_secondary(conn,season=1)
    conn.execute('BEGIN IMMEDIATE')
    associate_series(conn,**command(conn,[EpisodePair(NativeCoordinate(987654,1,1),NativeCoordinate(229192,1,54))]))
    conn.commit();conn.execute('BEGIN')
    page=native_page(conn,987654)
    item=page.items[0]
    assert item.native.tmdbId==987654 and item.native.episode==1
    assert item.mappingState=='mapped' and item.target.output.episode==54
    assert [(c.season,c.episode) for c in item.target.continuous]==[(1,54)]
    assert [(c.season,c.episode) for c in item.target.seasonal]==[(2,1)]
    conn.rollback()


def test_keyset_pages_keep_gaps_and_specials_and_refuse_changed_metadata_cursor(published):
    conn,_,_,_=published
    conn.execute('BEGIN')
    first=native_page(conn,229192,limit=1)
    second=native_page(conn,229192,limit=1,cursor=first.nextCursor)
    assert first.items[0].native.episode==1 and second.items[0].native.episode==2
    assert not native_page(conn,229192,season=0).items
    assert not native_page(conn,229192,episode=101).items
    with pytest.raises(EpisodeIdentityError,match='cursor_changed'):
        native_page(conn,229192,season=0,cursor=first.nextCursor)
    conn.rollback();conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(observation(count=101),expected_revision=1);publish_observations(conn,229192);conn.commit()
    conn.execute('BEGIN')
    with pytest.raises(EpisodeIdentityError,match='cursor_changed'):
        native_page(conn,229192,cursor=first.nextCursor)
    conn.rollback()


def test_missing_or_changed_provider_identity_is_visible_without_showing_an_old_target(published):
    conn,_,_,_=published
    value=observation()
    season=value.seasons[0]
    changed=replace(value,seasons=(replace(season,episodes=(replace(season.episodes[0],provider_id=None),
        replace(season.episodes[1],provider_id=123456789),*season.episodes[2:])),))
    conn.execute('BEGIN IMMEDIATE')
    EpisodeMetadataStore(conn).save(changed,expected_revision=1);publish_observations(conn,229192);conn.commit()
    conn.execute('BEGIN')
    items=native_page(conn,229192,limit=2).items
    assert items[0].mappingState=='pending' and items[0].target is None
    assert items[1].mappingState=='conflict' and items[1].target is None
    conn.rollback()


def test_native_view_retains_stale_facts_without_claiming_they_are_fresh_or_hiding_missing_fields(published):
    conn,_,_,_=published
    older=(datetime.now(timezone.utc)-timedelta(hours=7)).isoformat()
    with conn:conn.execute('UPDATE episode_provider_snapshot SET fetched_at=?',(older,))
    conn.execute('BEGIN')
    page=native_page(conn,229192)
    assert not page.metadataFresh and page.items and page.metadataComplete
    assert page.metadataRevision==1 and page.items[0].title
    conn.rollback()


def test_page_query_count_is_bounded_and_variant_lookup_uses_content_index(published):
    conn,_,_,_=published
    conn.execute('BEGIN')
    counts=[]
    for size in (1,50):
        statements=[];conn.set_trace_callback(statements.append)
        page=native_page(conn,229192,limit=size)
        conn.set_trace_callback(None)
        assert len(page.items)==size
        counts.append(len(statements))
    assert counts[0]==counts[1] and counts[1]<=6
    plan=conn.execute("EXPLAIN QUERY PLAN SELECT * FROM episode_index_variant WHERE episode_id=?",(page.items[0].target.episodeId,)).fetchall()
    assert any('episode_index_variant_content' in row[3] for row in plan)
    with pytest.raises(EpisodeIdentityError,match='projection_limit'):project_targets(conn,{str(n) for n in range(1001)})
    conn.rollback()
