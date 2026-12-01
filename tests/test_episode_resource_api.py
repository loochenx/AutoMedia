"""Resource numbering preview is read-only; confirmation is scoped and CAS."""
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.contracts.episode_api import NumberingChoice
from app.contracts.episode_identity import EpisodeIdentityError
from app.routes.episode_resources import create_router
from app.services.episode_identity.resource_view import resource_resolution_page
from app.services.episode_identity.source_projection import project_source_page
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_provider_publication import published as published
from test_episode_provider_publication import observation,republish
from app.contracts.episode_identity import ExpectedEpisodeTarget,NativeCoordinate
from test_episode_source_store import prepare


def test_preview_exposes_dual_indices_native_output_and_no_internal_proof(published):
    conn,series,_,_=published
    resource,_,ids=prepare(published,'沧元图S02E01')
    conn.execute('BEGIN')
    original=resource_resolution_page(conn,resource)
    assert original.items[0].status == 'ambiguous'
    preview=resource_resolution_page(conn,resource,statement_id=ids[0],declared_episode=1,
        preview=NumberingChoice(mode='seasonal',variantId='group:split'))
    row=preview.items[0]
    assert preview.preview and row.status == 'resolved'
    assert row.primaryTmdbId == 229192 and row.declaredSeason == 2
    target=row.targets[0]
    assert target.output.tmdbId == 229192 and (target.output.season,target.output.episode) == (1,54)
    assert (target.continuous[0].season,target.continuous[0].episode) == (1,54)
    assert (target.seasonal[0].season,target.seasonal[0].episode) == (2,1)
    assert conn.execute('SELECT count(*) FROM episode_statement_choice').fetchone()[0] == 0
    body=preview.model_dump_json()
    assert 'sha256' not in body and 'proof_json' not in body and 'files_json' not in body
    assert all('split' not in option.label for option in preview.seriesOptions[0].options)
    conn.rollback()
    conn.execute('BEGIN IMMEDIATE');project_source_page(conn,series,checkpoint=lambda:None);conn.commit()
    conn.execute('BEGIN');assert not resource_resolution_page(conn,resource).pending;conn.rollback()


def test_numbering_page_keyset_and_revision_scope_prevent_stale_pagination(published):
    conn,_,_,_=published
    resource,_,ids=prepare(published,'沧元图S01E01-E03')
    conn.execute('BEGIN')
    first=resource_resolution_page(conn,resource,limit=1)
    second=resource_resolution_page(conn,resource,limit=1,cursor=first.nextCursor)
    assert first.items[0].declaredEpisode == 1 and second.items[0].declaredEpisode == 2
    conn.rollback()
    conn.execute('BEGIN IMMEDIATE')
    EpisodeSourceStore(conn).confirm(ids[0],expected_revision=1,mode='native',source_tmdb_id=229192,episodes=(1,))
    conn.commit()
    conn.execute('BEGIN')
    with pytest.raises(EpisodeIdentityError,match='cursor_invalid'):
        resource_resolution_page(conn,resource,limit=1,cursor=first.nextCursor)
    conn.rollback()


def test_route_confirmation_is_resource_scoped_and_preserves_old_url_contracts(published):
    conn,_,_,_=published
    resource,origin,ids=prepare(published,'沧元图S02E01')
    database=conn.execute('PRAGMA database_list').fetchone()['file']
    request_conn=sqlite3.connect(database,check_same_thread=False);request_conn.row_factory=sqlite3.Row
    app=FastAPI();app.include_router(create_router(SimpleNamespace(db_conn=SimpleNamespace(connection=lambda:request_conn))),prefix='/api/v1/resources')
    try:
        with TestClient(app) as client:
            base=f'/api/v1/resources/{resource}/episode-resolution'
            assert client.get(base).status_code == 200
            preview=client.get(base,params={'statementId':ids[0],'declaredEpisode':1,'previewMode':'seasonal','previewVariantId':'group:split'})
            assert preview.status_code == 200 and preview.json()['preview']
            target=preview.json()['items'][0]['targets'][0]
            payload={'statementId':ids[0],'originId':origin,'episodes':[1],'expectedRevision':1,'mode':'seasonal','variantId':'group:split',
                     'expectedTargets':[{'declaredEpisode':1,'episodeId':target['episodeId'],'output':target['output']}]}
            response=client.put(base,json=payload)
            assert response.status_code == 200 and response.json() == {'statementId':ids[0],'revision':2,'status':'resolved'}
            assert client.put(base,json=payload).status_code == 409
            assert client.put(base,json={**payload,'expectedRevision':2,'originId':'another-origin'}).status_code == 409
            assert client.get(base+'?limit=51').status_code == 422
            assert client.get(base+'?previewMode=incorrect').status_code == 422
            assert client.get(base+'?previewMode=auto&previewSourceTmdbId=229192').status_code == 400
            current=client.get(base).json()['items'][0]
            assert current['selected']['mode']=='seasonal' and current['targets'][0]['output']['episode']==54
            assert client.get('/api/v1/resources/missing/episode-resolution').status_code == 404
            assert conn.execute('SELECT count(*) FROM transfer_job').fetchone()[0] == 0
    finally:request_conn.close()


def test_new_routes_inherit_administrator_authentication_and_csrf(monkeypatch):
    from test_api_auth import authenticated_client
    client,csrf=authenticated_client(monkeypatch)
    try:
        path='/api/v1/resources/missing/episode-resolution'
        payload={'originId':'origin','statementId':'0'*36,'episodes':[1],'expectedRevision':1,'mode':'auto'}
        assert client.put(path,json=payload).status_code == 403
        assert client.put(path,json=payload,headers={'X-CSRF-Token':csrf}).status_code == 404
        client.cookies.clear()
        assert client.get(path).status_code == 401
        assert client.put(path,json=payload,headers={'X-CSRF-Token':csrf}).status_code == 401
    finally:client.__exit__(None,None,None)


def test_confirmation_checks_relevant_target_in_addition_to_source_revision(published):
    conn,_,_,_=published
    resource,_,ids=prepare(published,'沧元图S02E01')
    conn.execute('BEGIN')
    before=resource_resolution_page(conn,resource,preview=NumberingChoice(mode='seasonal',variantId='group:split')).items[0]
    original=before.targets[0]
    expected=(ExpectedEpisodeTarget(1,original.episodeId,NativeCoordinate(229192,1,54)),)
    conn.rollback()
    value=observation()
    changed=replace(value.groups[0],segments=(
        replace(value.groups[0].segments[0],episodes=(replace(value.seasons[0].episodes[65],order=0),)),
        replace(value.groups[0].segments[1],episodes=(replace(value.seasons[0].episodes[66],order=0),)),
    ))
    republish(conn,replace(value,groups=(changed,)))
    conn.execute('BEGIN IMMEDIATE')
    with pytest.raises(EpisodeIdentityError,match='target_changed'):
        EpisodeSourceStore(conn).confirm(ids[0],expected_revision=1,mode='seasonal',variant_id='group:split',episodes=(1,),expected_targets=expected)
    assert conn.execute('SELECT count(*) FROM episode_statement_choice').fetchone()[0]==0
    conn.rollback()


def test_unrelated_index_growth_does_not_reject_an_unchanged_reviewed_target(published):
    conn,_,_,_=published
    resource,_,ids=prepare(published,'沧元图S02E01')
    conn.execute('BEGIN')
    before=resource_resolution_page(conn,resource,preview=NumberingChoice(mode='seasonal',variantId='group:split')).items[0]
    expected=(ExpectedEpisodeTarget(1,before.targets[0].episodeId,NativeCoordinate(229192,1,54)),)
    conn.rollback()
    republish(conn,observation(count=101))
    conn.execute('BEGIN IMMEDIATE')
    result=EpisodeSourceStore(conn).confirm(ids[0],expected_revision=1,mode='seasonal',variant_id='group:split',episodes=(1,),expected_targets=expected)
    assert result['revision']==2
    conn.rollback()
