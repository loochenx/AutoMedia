"""Typed management routes keep preview offline and writes atomic/idempotent."""
from dataclasses import asdict
import json
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.routes.episode_associations import create_router
from app.services.episode_identity.associations import EpisodePair
from app.contracts.episode_identity import NativeCoordinate
from test_episode_associations import add_secondary,command
from test_episode_provider_publication import published as published


@pytest.fixture
def client(published,monkeypatch):
    from app.services import episode_identity
    monkeypatch.setattr(episode_identity,'EXECUTION_SUPPORTED',True)
    conn=published[0]
    path=conn.execute('PRAGMA database_list').fetchone()[2]
    request=sqlite3.connect(path,check_same_thread=False);request.row_factory=sqlite3.Row
    app=FastAPI();app.include_router(create_router(SimpleNamespace(db_conn=SimpleNamespace(connection=lambda:request))),prefix='/api/v1')
    with TestClient(app) as client:
        yield client
    assert not request.in_transaction
    request.close()


def payload(request):
    def native(coordinate):
        raw=asdict(coordinate);return {'tmdbId':raw['tmdb_id'],'season':raw['season'],'episode':raw['episode']}
    return {'primaryTmdbId':request['primary_tmdb_id'],'secondaryTmdbId':request['secondary_tmdb_id'],
        'confirmedPrimaryTmdbId':request['primary_tmdb_id'],'expectedPrimaryRevision':request['expected_primary_revision'],
        'expectedSecondaryRevision':request['expected_secondary_revision'],
        'pairs':[{'source':native(pair.source),'target':native(pair.target)} for pair in request['pairs']]}


def test_work_view_uses_cached_small_fields_and_never_exports_internal_evidence(published,client):
    conn,series,_,_=published
    result=client.get('/api/v1/episode-identities/229192')
    assert result.status_code==200
    body=result.json()
    assert body['seriesId']==series and body['requestedTmdbId']==body['primaryTmdbId']==229192
    assert body['members'][0]['nativeEpisodeCount']==100 and body['members'][0]['mappedEpisodeCount']==100
    assert body['members'][0]['metadataFresh'] and body['members'][0]['metadataComplete']
    assert body['executionState']=='disabled' and body['commandsEnabled']
    assert not any(token in result.text for token in ('sha256','manifest_json','proof_json','cookie'))
    assert conn.execute('SELECT count(*) FROM episode_series_association').fetchone()[0]==0
    assert client.get('/api/v1/episode-identities/777777').status_code==404


def test_explicit_primary_native_pairs_and_withdrawal_have_stable_idempotent_results(published,client):
    conn,_,_,_=published;add_secondary(conn)
    request=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    base=f"/api/v1/episode-identities/associations/{request['command_id']}"
    response=client.put(base,json=payload(request))
    assert response.status_code==200,response.text
    assert response.json()['state']=='active' and not response.json()['idempotent']
    revision=conn.execute('SELECT revision FROM episode_series WHERE id=?',(published[1],)).fetchone()[0]
    repeated=client.put(base,json=payload(request))
    assert repeated.status_code==200 and repeated.json()['idempotent']
    assert conn.execute('SELECT revision FROM episode_series WHERE id=?',(published[1],)).fetchone()[0]==revision
    view=client.get('/api/v1/episode-identities/987654').json()
    assert view['requestedTmdbId']==987654 and view['primaryTmdbId']==229192
    assert len(view['members'])==2 and len(view['associations'])==1
    assert next(row for row in view['members'] if row['tmdbId']==987654)['mappedEpisodeCount']==1
    withdrawn=client.put(base+'/withdraw',json={'expectedRevision':1})
    assert withdrawn.status_code==200 and withdrawn.json()['revision']==2
    repeated=client.put(base+'/withdraw',json={'expectedRevision':1})
    assert repeated.status_code==200 and repeated.json()['idempotent']
    assert client.get('/api/v1/episode-identities/987654').json()['primaryTmdbId']==987654


def test_stale_revision_and_invalid_primary_confirmation_cannot_modify_the_graph(published,client):
    conn,_,_,_=published;add_secondary(conn)
    request=command(conn)
    body=payload(request);base=f"/api/v1/episode-identities/associations/{request['command_id']}"
    assert client.put(base,json={**body,'confirmedPrimaryTmdbId':987654}).status_code==422
    assert client.put(base,json={**body,'primaryTmdbId':True}).status_code==422
    assert client.put(base,json={**body,'expectedPrimaryRevision':999}).status_code==409
    assert conn.execute('SELECT count(*) FROM episode_series_association').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_content_redirect').fetchone()[0]==0


@pytest.mark.parametrize('gate',['unsupported','hold'])
def test_compatibility_and_disabled_execution_code_never_enable_new_identity_commands(published,client,monkeypatch,gate):
    conn,_,_,_=published;add_secondary(conn)
    if gate=='unsupported':monkeypatch.setattr('app.services.episode_identity.EXECUTION_SUPPORTED',False)
    else:monkeypatch.setenv('AUTOMEDIA_ASSET_DELIVERY_HOLD','true')
    request=command(conn)
    response=client.put(f"/api/v1/episode-identities/associations/{request['command_id']}",json=payload(request))
    assert response.status_code==409
    assert not client.get('/api/v1/episode-identities/229192').json()['commandsEnabled']
    assert conn.execute('SELECT count(*) FROM episode_series_association').fetchone()[0]==0


def test_source_and_output_coordinate_types_are_strict(published,client):
    conn,_,_,_=published;add_secondary(conn)
    request=command(conn,[EpisodePair(NativeCoordinate(987654,2,1),NativeCoordinate(229192,1,54))])
    body=payload(request)
    body['pairs'][0]['source']['season']=False
    assert client.put(f"/api/v1/episode-identities/associations/{request['command_id']}",json=body).status_code==422
    assert json.loads(conn.execute('SELECT manifest_json FROM episode_index_snapshot WHERE id=(SELECT active_snapshot_id FROM episode_series WHERE id=?)',(published[1],)).fetchone()[0])['schema']==2


def test_native_episode_pages_are_typed_bounded_and_read_only(published,client):
    response=client.get('/api/v1/episode-identities/229192/episodes?limit=2')
    assert response.status_code==200
    body=response.json()
    assert len(body['items'])==2 and body['nextCursor'] and body['metadataFresh']
    assert body['items'][0]['target']['output']=={'tmdbId':229192,'season':1,'episode':1}
    assert not any(key in response.text for key in ('sha256','provider_id','observation_json'))
    assert client.get('/api/v1/episode-identities/229192/episodes?limit=51').status_code==422
    assert client.get('/api/v1/episode-identities/229192/episodes?cursor=broken').status_code==409
    assert client.get('/api/v1/episode-identities/99999999999999999999').status_code==422
    assert client.get('/api/v1/episode-identities/229192/episodes?season=99999999999999999999').status_code==422


def test_sync_only_queues_deduplicated_work_and_pause_blocks_it(published,client,monkeypatch):
    conn=published[0]
    first=client.post('/api/v1/episode-identities/555555/sync')
    assert first.status_code==202
    repeated=client.post('/api/v1/episode-identities/555555/sync')
    assert repeated.json()['jobId']==first.json()['jobId'] and repeated.json()['deduplicated']
    job=conn.execute('SELECT * FROM job_run WHERE id=?',(first.json()['jobId'],)).fetchone()
    assert job['kind']=='episode_metadata_sync' and job['source']=='manual' and job['target_id']=='555555'
    assert not conn.execute('SELECT 1 FROM episode_provider_head WHERE tmdb_id=555555').fetchone()
    assert client.post('/api/v1/episode-identities/99999999999999999999/sync').status_code==422
    monkeypatch.setenv('AUTOMEDIA_ASSET_DELIVERY_HOLD','true')
    assert client.post('/api/v1/episode-identities/666666/sync').status_code==409
    assert not conn.execute("SELECT 1 FROM job_run WHERE target_id='666666'").fetchone()
