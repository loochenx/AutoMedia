from app.api_utils import public_poster_url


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
