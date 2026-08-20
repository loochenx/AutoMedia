from app.api_utils import public_poster_url, tmdb_poster_path


def test_public_poster_url_normalizes_known_sources():
    assert public_poster_url("/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg") == (
        "https://image.tmdb.org/t/p/w342/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg"
    )
    assert public_poster_url("/api/v1/library/poster/server/item") == (
        "/api/v1/library/poster/server/item"
    )
    assert public_poster_url("https://image.tmdb.org/t/p/w500/poster.jpg") == (
        "https://image.tmdb.org/t/p/w500/poster.jpg"
    )


def test_public_poster_url_rejects_unknown_or_unsafe_sources():
    assert public_poster_url(None) is None
    assert public_poster_url("") is None
    assert public_poster_url("/api/v1/settings") is None
    assert public_poster_url("/../secrets.json") is None
    assert public_poster_url("http://image.tmdb.org/t/p/w342/poster.jpg") is None
    assert public_poster_url("https://example.com/poster.jpg") is None
    assert public_poster_url("javascript:alert(1)") is None


def test_tmdb_poster_path_accepts_only_what_belongs_in_that_column():
    # subscription.poster_path 存的是 TMDB 相对路径；订阅接口曾把前端的展示 URL
    # 原样存了进去，于是 poster_path 指回那个本来就没有海报的 Emby 条目。
    assert tmdb_poster_path("/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg") == (
        "/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg"
    )
    assert tmdb_poster_path("  /poster.jpg  ") == "/poster.jpg"
    assert tmdb_poster_path("/api/v1/library/poster/FnEmby/14943") is None
    assert tmdb_poster_path("https://image.tmdb.org/t/p/w342/poster.jpg") is None
    assert tmdb_poster_path("") is None
    assert tmdb_poster_path(None) is None
    assert tmdb_poster_path(123) is None
