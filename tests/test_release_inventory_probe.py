"""A frozen degraded inventory must not hide a new candidate API failure."""

import io
import json
import sqlite3
import urllib.error
from datetime import timedelta

import pytest

from app.application.asset_inventory import register_root, scan_root
from app.config import AppConfig
from app.db import Database
from app.services.filesystem_catalog.store import utcnow
from tools.nas_release_probe import assert_library_api


@pytest.fixture
def baseline(tmp_path):
    conn = sqlite3.connect(tmp_path / "source.sqlite")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    media = tmp_path / "media"
    media.mkdir()
    root = register_root(conn, media, initialize_marker=True, mount_confirmed=True)
    assert scan_root(conn, root["id"])["status"] == "published"
    root = dict(conn.execute("SELECT * FROM asset_root WHERE id=?", (root["id"],)).fetchone())
    config = AppConfig(localMediaRoot=str(media), inventory={
        "source": "filesystem", "rootId": root["id"], "bindingVersion": root["binding_version"],
    })
    yield conn, root, config
    conn.close()


class Client:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def open(self, request, *, timeout):
        assert request.full_url == "http://127.0.0.1:1158/api/v1/library?limit=1"
        assert timeout == 5
        body = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
        if self.status != 200:
            raise urllib.error.HTTPError(request.full_url, self.status, "probe", {}, io.BytesIO(body))
        return io.BytesIO(body)


def degrade(conn, root, mode):
    if mode == "stale":
        conn.execute("UPDATE asset_scan SET finished_at=? WHERE id=?",
                     ((utcnow() - timedelta(hours=1)).isoformat(), root["published_scan_id"]))
    elif mode == "binding_changed":
        conn.execute("UPDATE asset_root SET health='unavailable',reason='root_binding_changed'")
    elif mode == "unscanned":
        conn.execute("UPDATE asset_root SET published_scan_id=NULL,health='initializing'")
    conn.commit()


@pytest.mark.parametrize("mode", ["stale", "binding_changed", "unscanned"])
def test_already_degraded_frozen_data_accepts_exact_domain_response(baseline, mode):
    conn, root, config = baseline
    degrade(conn, root, mode)
    conn.execute("PRAGMA query_only=ON")
    changes = conn.total_changes
    result = assert_library_api(Client(503, {"code": "inventory_not_current"}), conn, config)
    assert result == {"state": "unavailable", "code": "inventory_not_current", "baselineVerified": True}
    assert conn.total_changes == changes


def test_unconfigured_installation_can_still_upgrade(baseline):
    conn, _, _ = baseline
    result = assert_library_api(Client(503, {"code": "inventory_not_configured"}), conn, AppConfig())
    assert result["code"] == "inventory_not_configured"


@pytest.mark.parametrize("code", ["inventory_not_current", "inventory_binding_unavailable"])
def test_healthy_frozen_baseline_rejects_candidate_degradation(baseline, code):
    conn, _, config = baseline
    with pytest.raises(urllib.error.HTTPError):
        assert_library_api(Client(503, {"code": code}), conn, config)


@pytest.mark.parametrize("status,body", [
    (401, {"code": "inventory_not_current"}),
    (404, {"code": "inventory_not_current"}),
    (500, {"code": "inventory_not_current"}),
    (503, {"code": "inventory_binding_unavailable"}),
    (503, {"code": "unexpected_error"}),
    (503, {}), (503, b"<html>unavailable</html>"), (503, []),
])
def test_degraded_baseline_does_not_bypass_other_failures(baseline, status, body):
    conn, root, config = baseline
    degrade(conn, root, "binding_changed")
    with pytest.raises(urllib.error.HTTPError):
        assert_library_api(Client(status, body), conn, config)


def test_valid_current_inventory_contract(baseline):
    conn, _, config = baseline
    page = {"items": [], "total": 0, "inventory": {"state": "current"}}
    assert assert_library_api(Client(200, page), conn, config)["state"] == "current"


@pytest.mark.parametrize("page", [
    {}, {"items": [], "total": True},
    {"items": [], "total": 0, "inventory": {"state": "stale"}},
    {"items": [{}], "total": 0, "inventory": {"state": "current"}},
])
def test_success_status_with_invalid_library_contract_is_rejected(baseline, page):
    conn, _, config = baseline
    with pytest.raises(AssertionError):
        assert_library_api(Client(200, page), conn, config)
