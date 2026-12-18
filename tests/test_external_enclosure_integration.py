"""Registered feed attachment evidence never asks 115 or runs during preview / confirm."""
import asyncio
import base64
from datetime import timedelta
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.contracts.external_sources import ExternalSourceCreate, ExternalSourceUpdate
from app.routes.message import create_router
from app.services import external_sources as sources
from app.services.external_feed import FeedClient, _xml
from app.services.external_manifests import resolve_registered_feed
from app.pipeline_store import iso, utcnow
from test_message_cached_manifest_api import preview
from test_message_intake import _pioneer_torrent, engine as engine, pioneer
from test_torrent_manifest import _args, _info

FEED = "https://release.example.org/api"
PAYLOAD = "https://release.example.org/download?id=8&key=DO_NOT_PERSIST"


def entry(link, enclosure=PAYLOAD, attrs=""):
    return (f'<item><title>Pioneer One S01E06</title><link>{escape(link)}</link>'
            f'<enclosure url="{escape(enclosure)}" length="432000000" type="application/x-bittorrent"/>{attrs}</item>')


def rss(*items):
    return ('<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>' + ''.join(items)
            + '</channel></rss>').encode()


@pytest.fixture
def scenario(engine, monkeypatch):
    show = pioneer(engine)
    url, metainfo = _pioneer_torrent()
    responses = {"body": rss(entry(url)), "raw": base64.b64decode(metainfo)}
    attempted = []

    async def feed(self, params, validators=None):
        if params.get("t") == "caps":
            return _xml(b'<caps><searching><search available="yes"/></searching></caps>'), httpx.Headers()
        return ((_xml(responses["body"]), httpx.Headers({"ETag": "current"}))
                if responses["body"] is not None else None)

    async def enclosure(url):
        attempted.append(str(url))
        return responses["raw"]

    monkeypatch.setattr(FeedClient, "_get", feed)
    monkeypatch.setattr(sources, "read_enclosure", enclosure)
    return show, url, attempted, responses


def fetch(engine, source, *, title=None):
    return asyncio.run(sources.fetch_source(engine.conn, source["id"], query=title))


def bind(engine, show):
    for row in engine.conn.execute("SELECT DISTINCT resource_id FROM resource_origin WHERE provider IN ('rss','torznab')"):
        engine.resources.bind_work_identity(row[0], show)
    engine.conn.commit()


@pytest.mark.parametrize("kind", ["rss", "torznab"])
def test_opt_in_and_same_item_no_new_network_in_preview(engine, scenario, kind):
    show, url, requests, _ = scenario
    title = show["title"] if kind == "torznab" else None
    source = sources.save_source(engine.conn, ExternalSourceCreate(name="Official publisher", kind=kind, url=FEED, token="PRIVATE-RSS-KEY"))
    assert not source["enclosureEnabled"]
    assert fetch(engine, source, title=title) == 1
    assert requests == []
    updated = sources.save_source(engine.conn, ExternalSourceUpdate(enclosurePath="/download"), source["id"])
    assert updated["enclosureEnabled"] and updated["tokenConfigured"]
    assert "enclosurePath" not in updated and "PRIVATE-RSS-KEY" not in str(updated)
    fetch(engine, source, title=title)
    bind(engine, show)
    assert requests == [PAYLOAD]
    assert resolve_registered_feed(engine.conn, url, [show["id"]])
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)), prefix="/api/v1")
    with TestClient(app) as client:
        row = preview(client, url, [show["id"]])
    assert row["torrentScope"]["evidenceSource"] == "source_payload" and row["matches"][0]["fills"][0]["episode"] == 6
    assert requests == [PAYLOAD]
    assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()
    assert not engine.conn.execute("SELECT 1 FROM resource_candidate").fetchone()
    assert "DO_NOT_PERSIST" not in "\n".join(engine.conn.iterdump())
    fetch(engine, source, title=title)
    assert len(requests) == 1
    revoked = sources.save_source(engine.conn, ExternalSourceUpdate(enclosurePath=None), source["id"])
    assert not revoked["enclosureEnabled"] and revoked["tokenConfigured"]
    assert not resolve_registered_feed(engine.conn, url, [show["id"]])
    fetch(engine, source, title=title)
    assert len(requests) == 1


@pytest.mark.parametrize("variant", ["cross_origin", "wrong_path", "duplicate", "weak_mime", "fake_markup", "conflict", "plain"])
def test_only_strict_dual_metadata_from_one_registered_item_reaches_network(engine, scenario, variant):
    _, url, requests, remote = scenario
    good = entry(url)
    wrong = "a" * 40
    entries = {
        "cross_origin": entry(url, "https://other.example.org/download"),
        "wrong_path": entry(url, "https://release.example.org/download/stranger"),
        "duplicate": good + good,
        "weak_mime": good.replace("application/x-bittorrent", "application/octet-stream"),
        "fake_markup": good.replace("<enclosure", "<torznab:enclosure"),
        "conflict": entry(url, attrs=f'<torznab:attr name="infohash" value="{wrong}"/>'),
        "plain": good.replace("<enclosure", "<link"),
    }
    remote["body"] = rss(entries[variant])
    source = sources.save_source(engine.conn, ExternalSourceCreate(name="Registered", kind="torznab", url=FEED, enclosurePath="/download"))
    fetch(engine, source, title="Pioneer One")
    assert requests == []
    assert not engine.conn.execute("SELECT 1 FROM external_atom_manifest").fetchone()


@pytest.mark.parametrize("wrong", [True, False])
def test_wrong_btih_or_timed_out_attachment_never_writes_a_proof(engine, scenario, wrong):
    show, url, requests, remote = scenario
    remote["raw"] = base64.b64decode(_args(_info())[1]) if wrong else None
    source = sources.save_source(engine.conn, ExternalSourceCreate(name="Registered", kind="rss", url=FEED, enclosurePath="/download"))
    fetch(engine, source)
    bind(engine, show)
    fetch(engine, source)
    assert len(requests) == 1  # same-source rate budget survives timeouts and parser failures
    assert not resolve_registered_feed(engine.conn, url, [show["id"]])
    assert not engine.conn.execute("SELECT 1 FROM external_atom_manifest").fetchone()
    assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_feed_validator_never_renews_enclosure_proof_and_url_change_revokes_opt_in(engine, scenario):
    show, url, requests, remote = scenario
    source = sources.save_source(engine.conn, ExternalSourceCreate(name="Registered", kind="rss", url=FEED, enclosurePath="/download"))
    fetch(engine, source)
    bind(engine, show)
    assert len(requests) == 1
    engine.conn.execute("UPDATE external_atom_manifest SET checked_at=?", (iso(utcnow() - timedelta(hours=25)),))
    engine.conn.commit()
    remote["body"] = None  # normal 304, not proof of separately fetched bytes
    fetch(engine, source)
    assert not resolve_registered_feed(engine.conn, url, [show["id"]])
    changed = sources.save_source(engine.conn, ExternalSourceUpdate(url="https://other.example.org/api"), source["id"])
    assert not changed["enclosureEnabled"]


def test_attachment_rate_limit_stops_batch_without_affecting_source_search(engine, scenario, monkeypatch):
    _, url, seen, remote = scenario
    second, _ = _args(_info())
    remote["body"] = rss(entry(url), entry(second, PAYLOAD.replace("id=8", "id=9")))

    async def busy(candidate):
        seen.append(str(candidate))
        raise sources.EnclosureSourceBusy()

    monkeypatch.setattr(sources, "read_enclosure", busy)
    source = sources.save_source(engine.conn, ExternalSourceCreate(name="Configured", kind="rss", url=FEED, enclosurePath="/download"))
    assert fetch(engine, source) == 2
    assert seen == [PAYLOAD]
    assert not engine.conn.execute("SELECT 1 FROM external_atom_manifest").fetchone()
    assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_configuration_change_during_download_revokes_proof(engine, scenario, monkeypatch):
    _, _, _, remote = scenario
    source = sources.save_source(engine.conn, ExternalSourceCreate(name="Configured", kind="rss", url=FEED, enclosurePath="/download"))

    async def changed(candidate):
        sources.save_source(engine.conn, ExternalSourceUpdate(enclosurePath=None), source["id"])
        return remote["raw"]

    monkeypatch.setattr(sources, "read_enclosure", changed)
    with pytest.raises(sources.ExternalSourceError, match="已变更"):
        fetch(engine, source)
    assert not engine.conn.execute("SELECT 1 FROM external_atom_manifest").fetchone()
    assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()


@pytest.mark.parametrize("query", ["ticket=FAKE-SOURCE-TOKEN", "ticket=%46AKE-SOURCE-TOKEN",
                                   "ticket=%2546AKE-FEED-KEY", "prefix=beforeFAKE-FEED-KEYafter"])
def test_enclosure_skips_configured_secrets_before_transport(engine, scenario, query, caplog):
    _, url, requests, responses = scenario
    source = sources.save_source(engine.conn, ExternalSourceCreate(
        name="Local fixture", kind="rss", url=FEED + "?access=FAKE-FEED-KEY", token="FAKE-SOURCE-TOKEN",
        enclosurePath="/download"))
    responses["body"] = rss(entry(url, "https://release.example.org/download?" + query))
    assert fetch(engine, source) == 1
    assert requests == []
    assert "FAKE-" not in caplog.text and "/download?" not in caplog.text
    assert not engine.conn.execute("SELECT 1 FROM external_atom_manifest").fetchone()


def test_form_encoded_token_preserves_literal_plus_and_space(engine, scenario):
    from urllib.parse import urlencode
    _, url, requests, responses = scenario
    token = "DEMO prefix+suffix"
    source = sources.save_source(engine.conn, ExternalSourceCreate(
        name="Local fixture", kind="rss", url=FEED, token=token, enclosurePath="/download"))
    responses["body"] = rss(entry(url, "https://release.example.org/download?" + urlencode({"ticket": token})))
    assert fetch(engine, source) == 1
    assert requests == []
    assert not engine.conn.execute("SELECT 1 FROM external_atom_manifest").fetchone()
