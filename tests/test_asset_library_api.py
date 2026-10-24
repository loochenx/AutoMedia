"""Authenticated local library endpoints remain separate from production reads."""

import asyncio
import pytest

import app.main as main
from app.application.asset_inventory import register_root
from unittest.mock import AsyncMock
from test_api_auth import authenticated_client
from test_asset_library import observation, seed


@pytest.fixture(autouse=True)
def fresh_runtime():
    # Other integration tests change AppPaths; bind API and setup to the same DB.
    asyncio.run(main.services.close())
    yield
    asyncio.run(main.services.close())


def test_local_library_api_reads_only_catalog_and_exposes_no_playback_url(monkeypatch, tmp_path):
    client, _ = authenticated_client(monkeypatch)
    try:
        conn = main.services.db_conn.connection()
        root = tmp_path / "api-media"
        root.mkdir()
        root_id = register_root(conn, root, initialize_marker=True, mount_confirmed=True)["id"]
        seed(conn, root_id, [observation("电影/A/a.strm"), observation("剧集/B/S00E01.strm", kind="tv", tmdb=202, season=0, episode=1)])
        prefix = f"/api/v1/assets/roots/{root_id}/library"
        paths = [prefix, prefix + "/stats", prefix + "/tv/202/episodes?season=0", prefix + "/movie/101/files"]
        responses = [client.get(path) for path in paths]
        for path, response in zip(paths, responses, strict=True):
            assert response.status_code == 200, (path, response.status_code, response.text)
        assert responses[0].json()["total"] == 2
        assert responses[1].json()["mediaCount"] == 2
        assert responses[2].json()["items"][0]["season"] == 0
        for response in responses:
            data = response.json()
            assert data["source"] == "filesystem_catalog" and data["canAssertMissing"] is False
            assert data["automationEnabled"] is False and data["mode"] == "filesystem"
            assert "pickcode" not in response.text and "redirect?" not in response.text
        assert client.get(prefix + "/tv/0/episodes").status_code == 422
        assert client.get(prefix + "/movie/-1/files").status_code == 422
        assert client.get(prefix + "?limit=201").status_code == 422
        assert client.get(prefix + "?kind=unknown").status_code == 422
        assert client.get("/api/v1/assets/roots/missing/library").status_code == 404
        client.cookies.clear()
        assert all(client.get(path).status_code == 401 for path in paths)
    finally:
        client.__exit__(None, None, None)


def test_delivery_scope_settings_reach_application_and_require_csrf(monkeypatch):
    from app.services.settings import SettingsApplicationService
    client, csrf = authenticated_client(monkeypatch)
    update = AsyncMock(return_value=(main.services.config, None))
    monkeypatch.setattr(SettingsApplicationService, "update", update)
    scope = {"enabled": True, "rootId": "root", "driveId": "drive", "kind": "tv", "tmdbId": 229192}
    try:
        assert client.patch("/api/v1/settings", json={"assetDelivery": scope}).status_code == 403
        update.assert_not_awaited()
        response = client.patch("/api/v1/settings", json={"assetDelivery": scope}, headers={"X-CSRF-Token": csrf})
        assert response.status_code == 200
        assert update.await_args.args[0] == {"assetDelivery": scope}
        assert client.get("/api/v1/settings").json()["assetDelivery"] == main.services.config.assetDelivery
    finally:
        client.__exit__(None, None, None)
