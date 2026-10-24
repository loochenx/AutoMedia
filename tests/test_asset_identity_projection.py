"""Content decoding preserves strict identity types and never caches live state."""

import json
import sqlite3

import pytest

from app.services.filesystem_catalog import projection
from app.services.filesystem_catalog.projection import project_observation


@pytest.mark.parametrize('raw', [
    json.dumps({'identity':{'kind':'movie','tmdb_id':101},'status':'verified','path':'a.strm','metadata':{'plot':'简介'*500}}),
    json.dumps({'identity':{'kind':'tv','tmdb_id':202,'season':0,'episode':1},'status':'verified','path':'b.strm'}),
    json.dumps({'identity':{'kind':'tv','tmdb_id':True,'season':False,'episode':'1'},'status':'verified','path':'b.strm'}),
    json.dumps({'identity':{'kind':'movie','tmdb_id':101.0},'status':'verified','path':'a.strm'}),
    '{"identity":{"kind":"movie","tmdb_id":101,"tmdb_id":202},"path":"first","path":"second","status":"verified"}',
    '{"identity":null,"path":"a.strm","status":"unidentified"}',
    '{"identity":"unknown","path":"a.strm","status":"verified"}',
    '[]', '{}', 'not JSON', '{"metadata":{"bad":NaN}}', '{"identity":{}}', None,
])
def test_cached_projection_matches_canonical_sqlite_identity(raw):
    conn = sqlite3.connect(':memory:')
    try:
        expected = conn.execute("""WITH observation AS (
            SELECT CASE WHEN json_valid(?) THEN ? ELSE '{}' END AS data
        ), fields AS (SELECT
            json_extract(data,'$.identity.kind') AS kind,
            json_extract(data,'$.identity.tmdb_id') AS tmdb,
            json_extract(data,'$.identity.season') AS season,
            json_extract(data,'$.identity.episode') AS episode,
            json_type(data,'$.identity.tmdb_id') AS tmdb_type,
            json_type(data,'$.identity.season') AS season_type,
            json_type(data,'$.identity.episode') AS episode_type FROM observation)
        SELECT kind,tmdb,season,episode FROM fields WHERE tmdb_type='integer' AND tmdb>0
            AND ((kind='movie' AND season IS NULL AND episode IS NULL) OR
                (kind='tv' AND season_type='integer' AND season>=0 AND episode_type='integer' AND episode>0))
        """, (raw,raw)).fetchone()
        assert project_observation(raw).identity == expected
    finally:
        conn.close()


def test_projection_key_includes_metadata_and_returns_immutable_values():
    for tmdb, title in ((101,'first'),(202,'changed'),(101,'first')):
        raw = json.dumps({'identity':{'kind':'movie','tmdb_id':tmdb},'path':'same.strm',
                         'status':'verified','metadata':{'title':title}})
        first = project_observation(raw)
        assert first is project_observation(raw)
        assert first.identity == ('movie',tmdb,None,None)
        assert json.loads(first.metadata_json)['title'] == title
        with pytest.raises(AttributeError):
            first.path = 'other.strm'
    raw = '{"identity":{"kind":"movie","tmdb_id":101},"metadata":{"title":"changed"}}'
    assert json.loads(project_observation(raw).metadata_json)['title'] == 'changed'


def test_projection_cache_evicts_to_its_byte_budget(monkeypatch):
    monkeypatch.setattr(projection,'_cache',projection.OrderedDict())
    monkeypatch.setattr(projection,'_cache_bytes',0)
    monkeypatch.setattr(projection,'_LIMIT_BYTES',2400)
    values = [json.dumps({'identity':{'kind':'movie','tmdb_id':n},'path':str(n)}) for n in range(1,20)]
    for raw in values:
        assert project_observation(raw).identity[1] > 0
        assert projection._cache_bytes <= 2400
    assert values[0] not in projection._cache
    assert values[-1] in projection._cache
    assert project_observation(values[0]).identity[1] == 1
