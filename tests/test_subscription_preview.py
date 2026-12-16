from app.application.subscription_preview import subscription_range_preview


def row(n, date, season=1):
    return {"episode": n, "season": season, "air_date": date}


def test_scope_counts_only_aired_and_verified_inventory():
    rows = [row(1, "2001-01-01"), row(2, "2001-01-01"), row(3, "2099-01-01")]
    estimate = subscription_range_preview(rows, {(1, 1), (1, 3), (2, 2)}, 1, 2)
    assert (estimate.airedCount, estimate.presentCount, estimate.missingCount) == (1, 0, 1)
    assert estimate.followFromEpisode == 3


def test_no_inventory_never_claims_missing():
    estimate = subscription_range_preview([row(1, "2099-01-01")], None, 1, 1)
    assert estimate.followFromEpisode == 1
    assert estimate.inventoryState == "unavailable"
    assert estimate.presentCount is None and estimate.missingCount is None


def test_unknown_or_noncontiguous_schedule_is_not_a_follow_boundary():
    for rows in (
        [row(1, None), row(2, "2001-01-01")],
        [row(1, "2099-01-01"), row(2, "2001-01-01")],
        [row(2, "2001-01-01")],
        [row(1, "2001-01-01"), row(1, "2001-01-01")],
    ):
        assert subscription_range_preview(rows, set(), 1, 1).followFromEpisode is None
    assert subscription_range_preview([], set(), 1, 1).airedCount is None


def test_get_preview_uses_schedule_and_inventory_without_subscription_writer():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.routes.discovery import create_router

    async def read_episodes(tmdb_id, season):
        assert (tmdb_id, season) == (123, 2)
        return [row(1, "2001-01-01", 2), row(2, "2099-01-01", 2)]

    dependencies = SimpleNamespace(
        tmdb_client=SimpleNamespace(season_episodes=read_episodes),
        library=lambda: SimpleNamespace(present_episodes=lambda _: {(2, 1)}),
    )
    app = FastAPI()
    app.include_router(create_router(dependencies))
    with TestClient(app) as client:
        response = client.get("/discovery/tv/123/seasons/2/subscription-preview")
    assert response.status_code == 200
    assert response.json() == {
        "scheduleState": "known", "inventoryState": "current",
        "airedCount": 1, "presentCount": 1, "missingCount": 0, "followFromEpisode": 2,
    }
