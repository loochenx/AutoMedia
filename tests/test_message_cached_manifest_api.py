"""The real HTTP boundary: cached facts can enable preview, never implicit consent."""
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.contracts.torrent_manifest import verify_torrent_manifest
from app.routes.message import create_router
from test_message_intake import _pioneer_torrent, engine as engine, pioneer, movie


@pytest.fixture
def scenario(engine, monkeypatch):
    from app.services import external_manifests, message_torrent_history

    show = pioneer(engine)
    url, encoded = _pioneer_torrent()
    evidence = verify_torrent_manifest(url, encoded)
    variants = {"registered_history": None, "source_payload": None}
    # These are facts returned by the separately tested, offline cache readers.
    # The DB boundary, scope checks, catalog writer, receipts and HTTP routes are real.
    monkeypatch.setattr(message_torrent_history, "resolve_verified_history",
                        lambda *args: variants["registered_history"])
    monkeypatch.setattr(external_manifests, "resolve_registered_feed", lambda *args: variants["source_payload"])
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)), prefix="/api/v1")
    with TestClient(app) as client:
        yield engine.conn, client, show["id"], url, evidence, variants


def preview(client, url, ids):
    response = client.post("/api/v1/message/preview", json={"subscriptionIds": ids, "text": url})
    assert response.status_code == 200
    return response.json()["rows"][0]


def selection(row):
    match, = row["matches"]
    target, = match["fills"]
    return {"url": row["url"], "action": "offline_download", "subscriptionId": match["subscriptionId"],
            "torrentFingerprint": row["torrentScope"]["fingerprint"], "taskIds": [target["taskId"]]}


@pytest.mark.parametrize("provider", ["registered_history", "source_payload"])
def test_cached_preview_then_explicit_commit_then_read_only_receipt_replay(scenario, provider):
    conn, client, sub, url, evidence, sources = scenario
    cold = preview(client, url, [sub])
    assert cold["issue"] == "torrent_metadata_required" and not cold["matches"]
    sources[provider] = evidence
    row = preview(client, url, [sub])
    assert row["torrentScope"]["evidenceSource"] == provider
    assert row["torrentScope"]["fileCount"] == 4
    assert row["torrentScope"]["mainSize"] == 346630728
    assert row["matches"][0]["fills"][0]["episode"] == 6
    assert not conn.execute("SELECT 1 FROM resource_candidate").fetchone()
    choice = selection(row)
    op = str(uuid4())
    body = {"text": url, "selections": [choice], "operationId": op}
    for payload in [
        {k: v for k, v in body.items() if k != "operationId"},
        {**body, "selections": [{k: v for k,v in choice.items() if k != "torrentFingerprint"}]},
        {**body, "selections": [{**choice, "torrentFingerprint": "a"*64}]},
    ]:
        assert client.post("/api/v1/message/commit", json=payload).status_code == 400
    sources[provider] = None
    assert client.post("/api/v1/message/commit", json=body).status_code == 400
    assert not conn.execute("SELECT 1 FROM resource_command").fetchone()
    assert not conn.execute("SELECT 1 FROM resource_candidate").fetchone()
    sources[provider] = evidence
    result = client.post("/api/v1/message/commit", json=body)
    assert result.status_code == 200 and result.json()["attachedTaskCount"] == 1
    sources[provider] = None
    assert client.post("/api/v1/message/commit", json=body).json() == result.json()
    assert client.get("/api/v1/message/operations/" + op).json() == result.json()
    assert client.post("/api/v1/message/commit", json={**body, "operationId": str(uuid4())}).status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM resource_candidate").fetchone()[0] == 1
    assert conn.execute("SELECT source_key FROM resource_origin WHERE provider='manual_identity'").fetchone()[0].startswith(f"torrent-scope-v1:{provider}:")
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_ambiguous_context_and_conflicting_attestations_are_not_a_cache_hit(scenario, engine):
    conn, client, sub, url, proof, sources = scenario
    film = movie(engine)["id"]
    sources.update(registered_history=proof, source_payload=replace(proof, main_size=3))
    assert preview(client, url, [sub])["issue"] == "torrent_metadata_required"
    sources["source_payload"] = None
    for text, ids in [(url + "&xs=https://example.invalid", [sub]), (url, [sub, film])]:
        assert not preview(client, text, ids).get("torrentScope")
    assert not conn.execute("SELECT 1 FROM resource_candidate").fetchone()


def test_registered_first_party_fixture_to_http_confirm_without_an_upload(engine, monkeypatch):
    """Transport is a local feed fixture. Genuine Atom -> DB -> UI API -> intent."""
    import asyncio
    import httpx
    from app.contracts.external_sources import ExternalSourceCreate
    from app.services.external_feed import FeedClient, _xml
    from app.services.external_sources import fetch_source, save_source
    from test_registered_atom_manifest import doc

    url, encoded = _pioneer_torrent()
    sub = pioneer(engine)
    source = save_source(engine.conn, ExternalSourceCreate(name="Fixture distributor", kind="rss", url="https://feed.invalid/atom"))
    body = doc(url, encoded).replace("测试剧 S01E06".encode(), b"Pioneer One S01E06")
    network = []

    async def fixture_feed(self, params, validators=None):
        network.append("scheduled feed")
        return _xml(body), httpx.Headers({"ETag": "example"})

    monkeypatch.setattr(FeedClient, "_get", fixture_feed)
    assert asyncio.run(fetch_source(engine.conn, source["id"])) == 1
    # Emulate an existing work binding, not a new hidden grant of download scope.
    item = engine.conn.execute("SELECT resource_id FROM resource_origin WHERE provider='rss'").fetchone()[0]
    engine.resources.bind_work_identity(item, sub)
    engine.conn.commit()

    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)), prefix="/api/v1")
    with TestClient(app) as client:
        row = preview(client, url, [sub["id"]])
        assert row["torrentScope"]["evidenceSource"] == "source_payload"
        assert row["torrentScope"]["mainSize"] == 346630728 and row["torrentScope"]["fileCount"] == 4
        target = selection(row)
        result = client.post("/api/v1/message/commit", json={"text": url, "operationId": str(uuid4()), "selections": [target]})
        assert result.status_code == 200 and result.json()["attachedTaskCount"] == 1
        assert network == ["scheduled feed"]
        assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_archive_confirmation_cannot_silently_use_registered_history(scenario):
    """An expired exact-archive grant stays expired even if local facts match."""
    conn, client, sub, url, evidence, sources = scenario
    sources["registered_history"] = evidence
    choice = selection(preview(client, url, [sub]))
    op = str(uuid4())
    ordinary = {"text": url, "operationId": op, "selections": [choice]}

    rejected = client.post("/api/v1/message/commit", json={**ordinary, "registeredArchive": True})
    assert rejected.status_code == 410
    assert not conn.execute("SELECT 1 FROM resource_command").fetchone()
    assert not conn.execute("SELECT 1 FROM resource_candidate").fetchone()

    result = client.post("/api/v1/message/commit", json=ordinary)
    assert result.status_code == 200 and result.json()["attachedTaskCount"] == 1
    assert client.post("/api/v1/message/commit", json={**ordinary, "registeredArchive": True}).status_code == 409
    assert conn.execute("SELECT count(*) FROM resource_command").fetchone()[0] == 1
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


@pytest.mark.parametrize("end", ["removed", "expired"])
def test_consumed_archive_grant_never_becomes_upload_history(engine, tmp_path, monkeypatch, end):
    import base64
    from datetime import UTC, datetime, timedelta
    from hashlib import sha256
    import json
    from unittest.mock import AsyncMock

    from app.contracts.torrent_manifest import magnet_info_hash
    from app.services import registered_torrent
    from app.services.message_torrent_history import resolve_verified_history

    from test_message_intake import waiting
    show = waiting(engine, sub_id=str(uuid4()), title="Pioneer One", kind="tv", season=1, tmdb=33050, episodes=[(1, 6)])
    url, encoded = _pioneer_torrent()
    raw = base64.b64decode(encoded)
    path = tmp_path / "torrent-archive-grant.json"
    grant = dict(subscriptionId=show["id"], infoHash=magnet_info_hash(url).hex(), fileSha256=sha256(raw).hexdigest(),
                 url="https://fixture.example.org/item.torrent", expiresAt=(datetime.now(UTC) + timedelta(minutes=10)).isoformat())
    path.write_text(json.dumps(grant))
    path.chmod(0o600)
    transport = AsyncMock(return_value=raw)
    monkeypatch.setattr(registered_torrent.AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(registered_torrent, "_attempts", {})
    monkeypatch.setattr(registered_torrent, "read_enclosure", transport)
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)), prefix="/api/v1")
    with TestClient(app) as client:
        row = preview(client, url, [show["id"]])
        choice = selection(row)
        op = str(uuid4())
        ordinary = {"text": url, "operationId": op, "selections": [choice]}
        accepted = client.post("/api/v1/message/commit", json={**ordinary, "registeredArchive": True})
        assert accepted.status_code == 200 and accepted.json()["attachedTaskCount"] == 1
        assert engine.conn.execute("SELECT source_key FROM resource_origin WHERE provider='manual_identity'").fetchone()[0].startswith("torrent-scope-v1:registered_archive:")
        if end == "removed":
            path.unlink()
        else:
            path.write_text(json.dumps({**grant, "expiresAt": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}))
        assert resolve_verified_history(engine.conn, url, [show["id"]]) is None
        assert not preview(client, url, [show["id"]]).get("torrentScope")
        rejected = client.post("/api/v1/message/commit", json={**ordinary, "operationId": str(uuid4())})
        assert rejected.status_code == 400
        assert client.get("/api/v1/message/operations/" + op).json() == accepted.json()
        assert client.post("/api/v1/message/commit", json={**ordinary, "registeredArchive": True}).json() == accepted.json()
        assert engine.conn.execute("SELECT count(*) FROM resource_command").fetchone()[0] == 1
        assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()
        transport.assert_awaited_once()


def test_uploaded_provenance_is_positive_and_legacy_receipts_remain_readable(engine):
    """Do not infer old unmarked uploads from operator-selected task/receipt state."""
    import json
    from app.services.message_torrent_history import resolve_verified_history

    show = pioneer(engine)
    url, encoded = _pioneer_torrent()
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)), prefix="/api/v1")
    with TestClient(app) as client:
        data = client.post("/api/v1/message/preview", json={"text": url, "subscriptionIds": [show["id"]], "torrentMetadata": encoded}).json()
        op = str(uuid4())
        accepted = client.post("/api/v1/message/commit", json={"text": url, "operationId": op,
            "selections": [selection(data["rows"][0])], "torrentMetadata": encoded})
        assert accepted.status_code == 200
        assert resolve_verified_history(engine.conn, url, [show["id"]]) == verify_torrent_manifest(url, encoded)
        row = engine.conn.execute("SELECT id,source_key,metadata_json FROM resource_origin WHERE provider='manual_identity'").fetchone()
        meta = json.loads(row["metadata_json"])
        assert meta.pop("manifestProvenance") == "user_upload_v1"
        assert row["source_key"].startswith("torrent-scope-v1:user_upload_v1:")
        # Simulate the old indistinguishable v6.1.2/v6.1.3 format. No positive backfill.
        with engine.conn:
            engine.conn.execute("UPDATE resource_origin SET source_key=?,metadata_json=? WHERE id=?",
                (row["source_key"].replace("user_upload_v1:", ""), json.dumps(meta), row["id"]))
        assert resolve_verified_history(engine.conn, url, [show["id"]]) is None
        assert client.get("/api/v1/message/operations/" + op).json() == accepted.json()
