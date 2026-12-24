"""One bounded native share read: only exact present, independent episode matches."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from app.application import manual_wash_acquisition as intake
from app.application import manual_wash_discovery as discovery
from app.contracts.manual_wash import WashManifestRequest
from app.repositories import write_transaction
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeResolver
from app.services.episode_identity.source_store import EpisodeSourceStore
from app.services.episode_identity.store import EpisodeIdentityStore
from app.services.pan115 import Pan115Client
from test_manual_wash_batches import consent, seed_two_real_episodes
from test_manual_wash_native_pipeline import native
from test_v6_upgrades import library as _library

library_fixture = pytest.fixture(name="library")(_library.__wrapped__)


@pytest.fixture
def source(library, monkeypatch):
    conn, engine, _, _, browser = library
    _, originals = seed_two_real_episodes(library, monkeypatch, phases=("old",))
    catalog = ResourceCatalog(conn)
    url = "https://115.com/s/wash-partial-source"
    resource, origin = catalog.ingest("rss", "沧元图 S01E01-E03 1080p SDR HEVC", url)
    catalog.bind_resource_to_media(
        resource,
        tmdb_id=229192,
        media_kind="tv",
        title="沧元图",
        season=1,
        episodes=[1, 2, 3],
        coverage_kind="episode",
    )
    with write_transaction(conn):
        store = EpisodeSourceStore(conn)
        (statement,) = store.prepare(
            origin, conn.execute("SELECT id FROM episode_series").fetchone()[0]
        )
        EpisodeIdentityStore(conn).record_resolution(
            EpisodeResolver(conn).resolve(store.claim(statement)), confirmed_by="resolver"
        )
    engine.config.tempDir, engine.config.targetDir = "/incoming", "/media"
    req = dict(kind="tv", tmdbId=229192, season=1, scope="season", goal="1080p_sdr_hevc")
    got = browser.post("/wash/catalog-sources", json=req)
    assert got.status_code == 200, got.text
    (found,) = got.json()["items"]
    assert found["possibleEpisodes"] == 2
    body = dict(workspace=req, sourceId=found["id"], operationId=str(uuid4()), confirm=True)
    return conn, engine, browser, originals, req, body, url


def row(n, *, fid=None, name=None):
    return {
        "fid": fid or str(120 + n),
        "cid": "0",
        "n": name or f"沧元图.S01E{n:02}.1080p.SDR.HEVC.mkv",
        "s": str(100 + n),
    }


class Wire:
    def __init__(self, url, files, count=None, change=lambda: None):
        self.share, self.access = Pan115Client._share_credentials(url)
        self.files, self.count, self.change = files, count, change
        self.calls = []

    def __call__(self, request):
        self.calls.append((request.method, request.url.path))
        assert request.method == "GET" and request.url.path == "/share/snap"
        assert dict(request.url.params) == {
            "share_code": self.share,
            "receive_code": self.access,
            "cid": "0",
            "offset": "0",
            "limit": "100",
        }
        self.change()
        return httpx.Response(
            200,
            json={
                "state": True,
                "count": len(self.files) if self.count is None else self.count,
                "data": self.files,
            },
        )


@pytest.mark.parametrize("case", ["missing", "duplicate_resolved"])
def test_verified_partial_source_exposes_only_unique_actual_members(source, monkeypatch, case):
    conn, engine, browser, originals, req, body, url = source
    files = [row(1)]
    if case == "duplicate_resolved":
        files += [row(2), row(2, fid="128", name="沧元图.S01E02.1080p.SDR.HEVC.alternate.mkv")]
    wire = Wire(url, files)
    previous_items = conn.execute("SELECT COUNT(*) FROM upgrade_item").fetchone()[0]
    old_acquisitions = tuple(conn.execute("SELECT * FROM upgrade_acquisition ORDER BY id"))
    old_transfers = tuple(conn.execute("SELECT * FROM transfer_job ORDER BY id"))

    async def scenario():
        provider, coordinator = native(conn, monkeypatch, wire)
        engine.drive = lambda key: ({"id": "d", "kind": "pan115"}, provider)
        try:
            result = await discovery.inspect_one(engine, WashManifestRequest.model_validate(body))
            assert result.verifiedEpisodes == 1
            replay = await discovery.inspect_one(engine, WashManifestRequest.model_validate(body))
            assert replay == result
        finally:
            await coordinator.close()

    asyncio.run(scenario())
    assert wire.calls == [("GET", "/share/snap")]
    verify = json.loads(
        conn.execute("SELECT scope_json FROM upgrade_acquisition_preview").fetchone()[0]
    )["members"]
    assert len(verify) == 1 and verify[0]["file"]["fid"] == "121"
    assert conn.execute("SELECT COUNT(*) FROM upgrade_item").fetchone()[0] == previous_items + 1
    w = browser.post("/wash/workspace", json=req).json()
    assert w["plan"]["episodeKeys"] == ["S01E01"] and w["plan"]["additionalBytes"] == 101
    preview = browser.post(
        "/wash/preview",
        json={"workspace": req, "maxAdditionalBytes": 101, "expectedPlanHash": w["planHash"]},
    )
    assert preview.status_code == 200 and preview.json()["canConfirm"], preview.text
    assert not conn.execute("SELECT 1 FROM wash_batch").fetchone()
    assert tuple(conn.execute("SELECT * FROM upgrade_acquisition ORDER BY id")) == old_acquisitions
    assert tuple(conn.execute("SELECT * FROM transfer_job ORDER BY id")) == old_transfers
    assert not conn.execute(
        "SELECT 1 FROM transfer_job WHERE transfer_job.url=?", (url,)
    ).fetchone()
    assert all(k.read_bytes() == v for k, v in originals.items())


@pytest.mark.parametrize(
    "case",
    ["incomplete", "unresolved_video", "malformed_duplicate_fid", "account_changed", "all_absent"],
)
def test_full_scope_failures_never_keep_an_apparently_good_partial_member(
    source, monkeypatch, case
):
    conn, engine, browser, originals, req, body, url = source
    files = [row(1)]
    count = None

    def change():
        pass

    if case == "incomplete":
        count = 2  # Provider claims another row but only one complete page arrives.
    elif case == "unresolved_video":
        files.append(row(2, name="numbering-unknown.mkv"))
    elif case == "malformed_duplicate_fid":
        files.append(row(2, fid="121"))
    elif case == "all_absent":
        files = [row(3)]
    elif case == "account_changed":

        def change():
            with conn:
                conn.execute(
                    "INSERT INTO cloud_drive_config(drive_id,key,value) VALUES('d','auth-revision','changed-test')"
                )

    wire = Wire(url, files, count, change)
    previous_items = conn.execute("SELECT COUNT(*) FROM upgrade_item").fetchone()[0]

    async def scenario():
        provider, coordinator = native(conn, monkeypatch, wire)
        engine.drive = lambda key: ({"id": "d", "kind": "pan115"}, provider)
        try:
            with pytest.raises(ValueError):
                await discovery.inspect_one(engine, WashManifestRequest.model_validate(body))
        finally:
            await coordinator.close()

    asyncio.run(scenario())
    assert wire.calls == [("GET", "/share/snap")]
    assert conn.execute("SELECT COUNT(*) FROM upgrade_item").fetchone()[0] == previous_items
    assert not conn.execute("SELECT 1 FROM upgrade_acquisition_preview").fetchone()
    assert browser.post("/wash/workspace", json=req).json()["plan"]["episodeKeys"] == []
    assert all(k.read_bytes() == v for k, v in originals.items())


def test_previously_signed_full_batch_is_never_silently_shrunk(source, monkeypatch):
    conn, engine, browser, originals, req, body, url = source
    wire = Wire(url, [row(1), row(2)])

    async def scenario():
        provider, coordinator = native(conn, monkeypatch, wire)
        engine.drive = lambda key: ({"id": "d", "kind": "pan115"}, provider)
        try:
            result = await discovery.inspect_one(engine, WashManifestRequest.model_validate(body))
            assert result.verifiedEpisodes == 2
            w = browser.post("/wash/workspace", json=req).json()
            assert w["plan"]["episodeKeys"] == ["S01E01", "S01E02"]
            p = browser.post(
                "/wash/preview",
                json={
                    "workspace": req,
                    "maxAdditionalBytes": 203,
                    "expectedPlanHash": w["planHash"],
                },
            ).json()
            r = browser.post("/wash/batches", json=consent(p))
            assert r.status_code == 202, r.text
            group = conn.execute("SELECT * FROM wash_group").fetchone()
            wire.files = [row(1)]  # Same source, but the signed second file disappeared.
            assert await intake.step(engine)
            assert (
                conn.execute(
                    "SELECT state FROM upgrade_acquisition WHERE id=?", (group["transfer_id"],)
                ).fetchone()[0]
                == "blocked"
            )
            current = conn.execute("SELECT * FROM wash_group WHERE id=?", (group["id"],)).fetchone()
            assert current["frozen_json"] == group["frozen_json"]
            assert (
                conn.execute("SELECT COUNT(*) FROM wash_member WHERE state='failed'").fetchone()[0]
                == 2
            )
        finally:
            await coordinator.close()

    asyncio.run(scenario())
    assert wire.calls == [("GET", "/share/snap"), ("GET", "/share/snap")]
    assert all(k.read_bytes() == v for k, v in originals.items())


def test_newer_partial_manifest_cannot_reintroduce_absent_member_from_older_ticket(
    source, monkeypatch
):
    conn, engine, browser, originals, req, body, url = source
    wire = Wire(url, [row(1), row(2)])

    async def scenario():
        provider, coordinator = native(conn, monkeypatch, wire)
        engine.drive = lambda key: ({"id": "d", "kind": "pan115"}, provider)
        try:
            result = await discovery.inspect_one(engine, WashManifestRequest.model_validate(body))
            assert result.verifiedEpisodes == 2
            w = browser.post("/wash/workspace", json=req).json()
            original = browser.post(
                "/wash/preview",
                json={
                    "workspace": req,
                    "maxAdditionalBytes": 203,
                    "expectedPlanHash": w["planHash"],
                },
            ).json()
            assert original["canConfirm"]
            previously = conn.execute(
                "SELECT id,scope_json FROM upgrade_acquisition_preview"
            ).fetchone()
            # Simulate the small overlap between the old ticket's expiry and
            # the earlier-started request's cooldown. The old token is valid.
            with conn:
                conn.execute(
                    "UPDATE wash_source_check SET next_allowed='2000-01-01T00:00:00+00:00',started_at='2000-01-01T00:00:00+00:00'"
                )
            wire.files = [row(1)]
            result = await discovery.inspect_one(
                engine, WashManifestRequest.model_validate(dict(body, operationId=str(uuid4())))
            )
            assert result.verifiedEpisodes == 1
            assert (
                conn.execute(
                    "SELECT scope_json FROM upgrade_acquisition_preview WHERE id=?",
                    (previously["id"],),
                ).fetchone()[0]
                == previously["scope_json"]
            )
            assert browser.post("/wash/workspace", json=req).json()["plan"]["episodeKeys"] == [
                "S01E01"
            ]
            assert browser.post("/wash/batches", json=consent(original)).status_code == 409
            assert not conn.execute("SELECT 1 FROM wash_batch").fetchone()
        finally:
            await coordinator.close()

    asyncio.run(scenario())
    assert wire.calls == [("GET", "/share/snap"), ("GET", "/share/snap")]
    assert all(k.read_bytes() == v for k, v in originals.items())
