"""The new resolver receives real provider IDs/order, never date-sorted guesses."""
import asyncio

import httpx

from app.services.tmdb import TMDBClient


def client_for(payload, monkeypatch):
    client = TMDBClient('synthetic-key')
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    monkeypatch.setattr(client, '_httpx_client', lambda: httpx.AsyncClient(transport=transport))
    return client


def test_season_rows_preserve_provider_episode_id_and_explicit_specials(monkeypatch):
    client = client_for({'episodes': [
        {'id': 555, 'season_number': 0, 'episode_number': 7, 'air_date': '2020-01-01'},
        {'season_number': 1, 'episode_number': 2},
    ]}, monkeypatch)
    episodes = asyncio.run(client.season_episodes(229192, 1))
    assert episodes[0]['id'] == 555 and episodes[0]['season'] == 0
    assert episodes[1]['id'] is None


def test_group_rows_preserve_actual_order_and_missing_order(monkeypatch):
    client = client_for({'groups': [
        {'id': 'segment', 'order': 2, 'episodes': [
            {'id': 555, 'order': 3, 'season_number': 1, 'episode_number': 54},
            {'id': 556, 'order': 0, 'season_number': 1, 'episode_number': 53},
        ]},
        {'episodes': [{'season_number': 1, 'episode_number': 55}]},
    ]}, monkeypatch)
    groups = asyncio.run(client.episode_group('group'))
    assert groups[0]['id'] == 'segment' and groups[0]['providerOrder'] == 2
    assert [(row['id'], row['order']) for row in groups[0]['episodes']] == [(555, 3), (556, 0)]
    assert groups[1]['providerOrder'] is None
    assert groups[1]['episodes'][0]['id'] is groups[1]['episodes'][0]['order'] is None


def test_identity_manifest_can_include_s00_without_changing_default_scope(monkeypatch):
    client = client_for({'id': 229192, 'name': '剧集', 'seasons': [
        {'season_number': 0, 'episode_count': 1},
        {'season_number': 1, 'episode_count': 100},
        {'season_number': 2},
    ]}, monkeypatch)
    default = asyncio.run(client.media_details('tv', 229192))
    full = asyncio.run(client.media_details('tv', 229192, include_specials=True))
    assert [row['season'] for row in default['seasons']] == [1, 2]
    assert [row['season'] for row in full['seasons']] == [0, 1, 2]
    assert full['seasons'][1]['episodeCountKnown'] is True
    assert full['seasons'][2]['episodeCountKnown'] is False


def test_season_list_keeps_unknown_ids_and_detects_filtered_or_wrong_season_rows(monkeypatch):
    client = client_for({'season_number':1,'episodes':[
        {'episode_number':1,'season_number':1},
        {'id':556,'episode_number':2,'season_number':0},
        {'id':557,'episode_number':0,'season_number':1},
    ]},monkeypatch)
    value = asyncio.run(client.season_details(229192,1))
    assert value['rawEpisodeCount'] == 3 and value['episodeRowsComplete'] is False
    assert value['episodes'][0]['id'] is None
    assert value['episodes'][1]['season'] == 0
    assert len(value['episodes']) == 2


def test_manifest_does_not_turn_a_missing_season_number_into_s00(monkeypatch):
    client = client_for({'id':229192,'first_air_date':'2020-01-01','seasons':[
        {'season_number':1,'episode_count':1},{'episode_count':20},
    ]},monkeypatch)
    value = asyncio.run(client.media_details('tv',229192,include_specials=True))
    assert value['seasonRowsComplete'] is False
    assert value['firstAirDate'] == '2020-01-01'
    assert [s['season'] for s in value['seasons']] == [1]


def test_group_catalog_preserves_unknown_counts_instead_of_proving_empty_group(monkeypatch):
    client = client_for({'results':[{'id':'group','type':7}]},monkeypatch)
    values = asyncio.run(client.episode_groups(229192))
    assert values[0]['countsKnown'] is False


def test_group_filtered_rows_leave_a_count_evidence(monkeypatch):
    client = client_for({'groups':[{'id':'part','order':1,'episodes':[
        {'id':555,'season_number':1,'episode_number':54,'order':0},
        {'id':556,'season_number':1,'episode_number':0,'order':1},
    ]}]},monkeypatch)
    values = asyncio.run(client.episode_group('group'))
    assert values[0]['rawEpisodeCount'] == 2 and len(values[0]['episodes']) == 1
