"""Keep player identity and season scope exact before any application call."""

import pytest

from app.contracts.moviepilot import (
    MoviePilotSubscriptionError,
    parse_moviepilot_subscription,
)


def payload(**changes):
    return {
        "media_source": "themoviedb", "media_id": "969681", "tmdbid": "969681",
        "name": "测试电影", "type": "电影", "year": "2026", **changes,
    }


def test_movie_translates_known_fields_without_inventing_dates_or_options():
    result = parse_moviepilot_subscription(payload(name=" 测试电影 "))
    assert result.command.title == "测试电影"
    assert result.command.tmdb_id == 969681 and result.command.kind == "movie"
    assert result.command.season is None and result.year == "2026"
    assert result.command.release_date is None and result.command.first_air_date is None
    assert result.command.resolution is None and result.command.quality is None


@pytest.mark.parametrize("season", [0, "0", 1, "1"])
def test_tv_requires_an_explicit_season_and_preserves_specials(season):
    result = parse_moviepilot_subscription(payload(
        media_id="213375", tmdbid=213375, type="电视剧", season=season,
    ))
    assert result.command.kind == "tv" and result.command.tmdb_id == 213375
    assert result.command.season == int(season)


@pytest.mark.parametrize("changes", [
    {"media_source": "douban"}, {"media_source": None},
    {"media_id": "tmdb:969681"}, {"media_id": True}, {"media_id": 969681.0},
    {"media_id": "０１"}, {"media_id": "01"}, {"media_id": 0},
    {"media_id": str(2**63)}, {"tmdbid": "213375"}, {"tmdbid": None},
    {"type": "系列"}, {"type": []}, {"type": "tv"},
    {"type": "电视剧"}, {"type": "电视剧", "season": None},
    {"type": "电视剧", "season": ""}, {"type": "电视剧", "season": -1},
    {"type": "电视剧", "season": True}, {"season": 0},
    {"name": " "}, {"name": None}, {"year": 2026}, {"year": "2026-01-01"},
])
def test_unsupported_or_ambiguous_identity_is_rejected(changes):
    with pytest.raises(MoviePilotSubscriptionError):
        parse_moviepilot_subscription(payload(**changes))


@pytest.mark.parametrize("field", [
    "id", "username", "enabled", "state", "save_path", "password", "token",
])
def test_player_cannot_inject_ownership_runtime_or_credentials(field):
    with pytest.raises(MoviePilotSubscriptionError) as caught:
        parse_moviepilot_subscription(payload(**{field: "not-for-errors"}))
    assert "not-for-errors" not in str(caught.value)


def test_optional_year_and_redundant_tmdb_field_can_be_omitted():
    values = payload()
    values.pop("tmdbid")
    values.pop("year")
    result = parse_moviepilot_subscription(values)
    assert result.command.tmdb_id == 969681 and result.year is None
