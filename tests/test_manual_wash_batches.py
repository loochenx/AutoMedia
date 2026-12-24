"""Real SQLite/router/STRM batch tests. No network or physical provider calls."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import sqlite3
from threading import Barrier
from uuid import uuid4

import pytest

from app.application import manual_wash_batches as batches, upgrade_acquisition as acq
from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
from app.contracts.manual_wash import WashConsent
from app.migrations import execute_statements, run_post_v15_migrations
from app.repositories import write_transaction
from app.resource_catalog import ResourceCatalog
from test_manual_wash_workspace import MOVIE, GOAL, publish, receipt
from test_v6_upgrades import acquisition_scope as _acquisition_scope, library as _library
from test_v6_verified_media_specs import media, hdr

library_fixture = pytest.fixture(name="library")(_library.__wrapped__)
acquisition_fixture = pytest.fixture(name="acquisition_scope")(_acquisition_scope.__wrapped__)


@pytest.fixture
def runtime(acquisition_scope, monkeypatch):
    (conn, engine, drive, path, client), (root, run, item, _) = acquisition_scope
    monkeypatch.setattr(batches, "preview_key", lambda: b"unit-only-no-provider-signing-key")
    publish(conn, root)
    receipt(conn, root)
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media(1280, 720))
    catalog = ResourceCatalog(conn)
    resource, _ = catalog.ingest(
        "telegram", "测试电影 (2020) 2160p HDR10 HEVC", "https://115.com/s/wash-reuse-synthetic"
    )
    catalog.bind_resource_to_media(
        resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01"
    )
    selected = acq.ShareFile("9", "测试电影.2020.2160p.HEVC.HDR10.mkv", 250)
    scope = (root, run, item, resource)
    key = acq.authorize(conn, *scope, selected, acq.preview(conn, *scope, selected), "/temp")
    saved = json.loads(
        conn.execute("SELECT scope_json FROM upgrade_acquisition WHERE id=?", (key,)).fetchone()[0]
    )
    path_before = path.read_bytes()
    received = [
        dict(id="obtained", path="/temp/" + selected.name, size=selected.size, pickcode="private")
    ]
    conn.execute(
        "UPDATE transfer_job SET state='completed',receive_phase='completed',discovered_files_json=? WHERE id=?",
        (json.dumps(received), key),
    )
    conn.execute("UPDATE upgrade_acquisition SET state='candidate' WHERE id=?", (key,))
    conn.execute(
        "INSERT INTO cloud_file VALUES('got','d','obtained',?,?,?,?,?,'system','candidate',?,'now')",
        (
            key,
            received[0]["path"],
            received[0]["path"],
            selected.size,
            "private",
            json.dumps(saved["identity"], sort_keys=True),
        ),
    )
    p = {
        "red_x": "32/50",
        "red_y": "16/50",
        "green_x": "15/50",
        "green_y": "30/50",
        "blue_x": "75/500",
        "blue_y": "6/100",
        "white_point_x": "3127/10000",
        "white_point_y": "3290/10000",
        "min_luminance": "1/10000",
        "max_luminance": "1000/1",
    }
    conn.commit()
    record_inspected_tracks(
        conn,
        "got",
        current_fingerprint(conn, "got"),
        hdr(side_data_list=[dict(side_data_type="Mastering display metadata", **p)]),
    )

    def untouched():
        assert path.read_bytes() == path_before
        assert not drive.calls
        assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM upgrade_run").fetchone()[0] == 2
        assert not conn.execute("SELECT 1 FROM organize_plan").fetchone()
        assert not conn.execute("SELECT 1 FROM upgrade_rule").fetchone()

    return conn, engine, client, path, untouched


def enable(runtime, monkeypatch):
    _, engine, _, _, _ = runtime
    engine.manual_wash_worker_ready = True
    monkeypatch.setenv(batches.ENV_SWITCH, "1")


def preview(runtime, mutate=None, *, reserved=False):
    _, _, client, _, _ = runtime
    request = {**MOVIE, "goal": GOAL}
    current = client.post("/wash/workspace", json=request)
    assert current.status_code == 200, current.text
    current = current.json()
    assert current["plan"]["episodeKeys"] == ([] if reserved else ["movie"])
    assert current["plan"]["additionalBytes"] == 0
    if reserved:
        assert not current["sources"] and current["plan"]["retainedMembers"] == [
            {"episodeKey": "movie", "reason": "active_batch"}
        ]
    body = dict(
        workspace=request,
        expectedPlanHash=current["planHash"],
        maxAdditionalBytes=0,
        deadlineHours=6,
    )
    if mutate:
        body.update(mutate)
    response = client.post("/wash/preview", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def consent(p, op=None):
    return dict(
        previewId=p["previewId"],
        intentHash=p["intentHash"],
        operationId=op or str(uuid4()),
        confirm=True,
    )


def test_readonly_preview_and_explicit_worker_gate(runtime, monkeypatch):
    conn, engine, client, _, untouched = runtime
    monkeypatch.setenv(batches.ENV_SWITCH, "1")
    p = preview(runtime)
    assert not p["canConfirm"] and p["unavailableReason"] == "execution_disabled"
    assert not conn.execute("SELECT 1 FROM wash_batch").fetchone()
    assert not conn.execute("SELECT 1 FROM wash_operation").fetchone()
    assert client.post("/wash/batches", json=consent(p)).status_code == 409
    enable(runtime, monkeypatch)
    # Cannot convert an originally non-confirmable preview into authority.
    assert client.post("/wash/batches", json=consent(p)).status_code == 409
    p = preview(runtime)
    assert p["canConfirm"] and p["protectionUntil"] is None
    assert not conn.execute("SELECT 1 FROM wash_batch").fetchone()
    assert "private" not in json.dumps(p) and "obtained" not in json.dumps(p)
    assert (
        client.post(
            "/wash/preview",
            json={
                "workspace": MOVIE,
                "expectedPlanHash": p["workspace"]["planHash"],
                "maxAdditionalBytes": 0,
            },
        ).status_code
        == 409
    )
    untouched()


def test_idempotent_confirm_alias_and_restart(runtime, monkeypatch):
    conn, engine, client, _, untouched = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    cmd = consent(p)
    accepted = client.post("/wash/batches", json=cmd)
    assert accepted.status_code == 202, accepted.text
    result = accepted.json()
    assert result["state"] == "queued" and result["counts"]["queued"] == 1
    assert result["canCancel"] and result["members"][0]["canRestore"] is False
    key = result["id"]
    assert client.post("/wash/batches", json=cmd).json()["id"] == key
    alternative = consent(p)
    assert client.post("/wash/batches", json=alternative).json()["id"] == key
    assert conn.execute("SELECT count(*) FROM wash_batch").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM wash_member").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM wash_event").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM wash_operation").fetchone()[0] == 2
    # A different valid nonce against a still-active target cannot create a duplicate.
    stale = preview(runtime, reserved=True)
    assert not stale["canConfirm"] and stale["unavailableReason"] == "active_batch"
    assert client.post("/wash/batches", json=consent(stale, cmd["operationId"])).status_code == 409
    other = sqlite3.connect(conn.execute("PRAGMA database_list").fetchone()[2])
    other.row_factory = sqlite3.Row
    try:
        receipt_after_restart = batches.by_operation(
            other, engine.config.inventory, alternative["operationId"]
        )
        assert receipt_after_restart.id == key
        assert receipt_after_restart.counts.queued == 1
    finally:
        other.close()
    assert client.get("/wash/batches/operations/" + cmd["operationId"]).json()["id"] == key
    assert (
        client.get("/wash/batches?kind=movie&tmdbId=13&scope=movie").json()["items"][0]["id"] == key
    )
    assert client.get("/wash/batches?kind=tv&tmdbId=13&scope=season&season=1").json() == {
        "items": []
    }
    assert client.get("/wash/batches/operations/no-record-123").status_code == 404
    untouched()


def test_competing_previews_same_asset_and_parallel_nonce(runtime, monkeypatch):
    conn, engine, _, _, untouched = runtime
    enable(runtime, monkeypatch)
    p1, p2 = preview(runtime), preview(runtime)
    assert p1["canConfirm"] and p2["canConfirm"]
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    cfg = dict(engine.config.inventory)
    folder = engine.config.localMediaRoot
    barrier = Barrier(3)

    def consume(raw):
        own = sqlite3.connect(db, timeout=10)
        own.row_factory = sqlite3.Row
        own.execute("PRAGMA foreign_keys=ON")
        try:
            barrier.wait(timeout=10)
            try:
                return batches.authorize(own, WashConsent.model_validate(raw), cfg, folder, True).id
            except batches.WashConflict:
                return None
        finally:
            own.close()

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(consume, x) for x in (consent(p1), consent(p1), consent(p2))]
        outcomes = [f.result(timeout=15) for f in futures]
    found = {r for r in outcomes if r}
    assert len(found) == 1 and sum(x is not None for x in outcomes) in {1, 2}
    assert conn.execute("SELECT count(*) FROM wash_batch").fetchone()[0] == 1
    untouched()


@pytest.mark.parametrize(
    "mutation",
    [
        "account",
        "version",
        "file",
        "identity",
        "old_artifact",
        "ownership",
        "receipt",
        "quality",
        "root",
    ],
)
def test_stale_evidence_fails_closed(runtime, monkeypatch, mutation):
    conn, engine, client, path, _ = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    assert p["canConfirm"]
    if mutation == "account":
        conn.execute("INSERT INTO cloud_drive_config VALUES('d','changed','synthetic')")
    elif mutation == "version":
        conn.execute("UPDATE media_asset SET current_version_id='old' WHERE id='a'")
    elif mutation == "file":
        conn.execute("UPDATE cloud_file SET size=size+1 WHERE id='got'")
    elif mutation == "identity":
        # Wrong-season or wrong-episode cloud binding must never become an intent.
        conn.execute(
            "UPDATE cloud_file SET identity_json=? WHERE id='got'",
            (json.dumps(dict(kind="tv", tmdb_id=13, season=2, episode=36)),),
        )
    elif mutation == "old_artifact":
        path.write_bytes(b"changed externally after preview")
    elif mutation == "ownership":
        conn.execute("UPDATE cloud_file SET ownership='user' WHERE id='1'")
    elif mutation == "receipt":
        conn.execute(
            "UPDATE upgrade_receipt SET evidence_json=json_set(evidence_json,'$.binding_version',2)"
        )
    elif mutation == "quality":
        record_inspected_tracks(conn, "got", current_fingerprint(conn, "got"), media(1280, 720))
    else:
        engine.config.inventory["bindingVersion"] += 1
    conn.commit()
    assert client.post("/wash/batches", json=consent(p)).status_code == 409
    assert not conn.execute("SELECT 1 FROM wash_batch").fetchone()
    assert not conn.execute("SELECT 1 FROM wash_operation").fetchone()


def test_signature_tamper_old_token_expiry_and_same_operation_replay(runtime, monkeypatch):
    conn, _, client, _, untouched = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    body = consent(p)
    body["previewId"] = str(uuid4())  # legacy ticket cannot grant batch authority
    assert client.post("/wash/batches", json=body).status_code == 409
    body = consent(p)
    body["previewId"] = p["previewId"][:-1] + ("A" if p["previewId"][-1] != "A" else "B")
    assert client.post("/wash/batches", json=body).status_code == 409
    body = consent(p)
    body["intentHash"] = "0" * 64
    assert client.post("/wash/batches", json=body).status_code == 409
    body = consent(p)
    accepted = client.post("/wash/batches", json=body).json()
    another = preview(runtime, reserved=True)
    future = batches.now_utc() + timedelta(minutes=11)
    monkeypatch.setattr(batches, "now_utc", lambda: future)
    assert client.post("/wash/batches", json=body).json()["id"] == accepted["id"]
    assert client.post("/wash/batches", json=consent(p)).json()["id"] == accepted["id"]
    assert client.post("/wash/batches", json=consent(another)).status_code == 409
    untouched()


def test_account_long_deadline_stops_confirmation_and_dispatch(runtime, monkeypatch):
    conn, engine, client, _, untouched = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    future = batches.now_utc() + timedelta(days=2)
    conn.execute(
        """INSERT INTO pan115_runtime_state(drive_id,circuit_state,circuit_until,risk_count,updated_at)
                    VALUES('d','closed',?,0,?)""",
        (future.isoformat(), batches.now_utc().isoformat()),
    )
    conn.commit()
    assert client.post("/wash/batches", json=consent(p)).status_code == 409
    later = batches.now_utc() + timedelta(hours=2)
    monkeypatch.setattr(batches, "now_utc", lambda: later)
    assert preview(runtime)["unavailableReason"] == "account_blocked"
    assert (
        conn.execute("SELECT circuit_until FROM pan115_runtime_state").fetchone()[0]
        == future.isoformat()
    )
    untouched()


def test_current_exact_existing_adapter_and_cancel_without_provider(runtime, monkeypatch):
    conn, engine, client, _, untouched = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    accepted = client.post("/wash/batches", json=consent(p))
    assert accepted.status_code == 202, accepted.text
    member = conn.execute("SELECT id FROM wash_member").fetchone()[0]
    cfg = engine.config.inventory
    folder = engine.config.localMediaRoot
    with write_transaction(conn):
        prepared = batches.prepare_existing_member(conn, cfg, folder, member, worker_ready=True)
        assert prepared["candidate"]["id"] == "got" and prepared["current"]["id"] == "1"
        assert prepared["goal"] == GOAL and prepared["evidence"]["old_receipt"]
    conn.execute("UPDATE cloud_file SET ownership='unknown' WHERE id='got'")
    conn.commit()
    with pytest.raises(batches.WashConflict), write_transaction(conn):
        batches.prepare_existing_member(conn, cfg, folder, member, worker_ready=True)
    key = accepted.json()["id"]
    cmd = dict(operationId=str(uuid4()), confirm=True)
    r = client.post(f"/wash/batches/{key}/cancel", json=cmd)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "cancelled" and r.json()["counts"]["cancelled"] == 1
    assert (
        not r.json()["canCancel"]
        and client.post(f"/wash/batches/{key}/cancel", json=cmd).json() == r.json()
    )
    assert conn.execute("SELECT active FROM wash_group").fetchone()[0] == 0
    # Replay original consent cannot reopen the cancelled batch.
    assert client.post("/wash/batches", json=consent(p)).json()["state"] == "cancelled"
    assert (
        conn.execute("SELECT count(*) FROM wash_event WHERE event='cancelled'").fetchone()[0] == 1
    )
    untouched()


def test_cancel_does_not_release_claimed_unknown_result(runtime, monkeypatch):
    conn, _, client, _, untouched = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    r = client.post("/wash/batches", json=consent(p))
    assert r.status_code == 202, r.text
    # Simulated worker's already durable claim. Do not pretend it completed,
    # release its target, or authorize another source after its result is unknown.
    conn.execute("UPDATE wash_member SET state='waiting',reason='original_request_unknown'")
    conn.commit()
    key = r.json()["id"]
    result = client.post(
        f"/wash/batches/{key}/cancel", json={"operationId": str(uuid4()), "confirm": True}
    ).json()
    assert result["state"] == "waiting" and result["counts"]["waiting"] == 1
    assert result["members"][0]["decisionId"] is None
    assert conn.execute("SELECT active FROM wash_group").fetchone()[0] == 1
    assert preview(runtime, reserved=True)["unavailableReason"] == "active_batch"
    untouched()


def test_schema_migration_is_additive_and_immmutable(runtime, monkeypatch):
    conn, engine, client, _, untouched = runtime
    # Reproduce upgrading a v6.3.13 database with its real v136 display proof,
    # immutable old upgrade receipts and only the unpublished new schema absent.
    from app.services.episode_identity.display_evidence import remember_verified

    root = engine.config.inventory["rootId"]
    stamp = conn.execute("SELECT finished_at FROM asset_scan WHERE id='s'").fetchone()[0]
    with conn:
        conn.execute("INSERT INTO episode_inventory_backfill VALUES(?,'s',NULL,?)", (root, stamp))
        remember_verified(conn, root, "s")
    assert conn.execute("SELECT count(*) FROM inventory_display_evidence").fetchone()[0] == 1
    marker = conn.execute(
        "SELECT applied_at FROM schema_migration WHERE version='v136_inventory_display_evidence'"
    ).fetchone()[0]
    legacy = (
        "inventory_display_evidence",
        "upgrade_rule",
        "upgrade_run",
        "upgrade_item",
        "upgrade_receipt",
        "transfer_job",
        "cloud_file",
    )
    before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in legacy}
    execute_statements(
        conn,
        """
        DROP TABLE wash_review_operation; DROP TABLE wash_source_check; DROP TABLE wash_acquisition_evidence;
        DROP TABLE wash_event; DROP TABLE wash_operation; DROP TABLE wash_member;
        DROP TABLE wash_group; DROP TABLE wash_batch;
        DELETE FROM schema_migration WHERE version IN ('v137_manual_wash_batches','v138_manual_wash_execution','v139_manual_wash_acquisition','v140_manual_wash_followups');
    """,
    )
    conn.commit()
    applied = [r[0] for r in conn.execute("SELECT version FROM schema_migration")]
    run_post_v15_migrations(conn, applied)
    after = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in legacy}
    assert before == after
    assert (
        conn.execute(
            "SELECT applied_at FROM schema_migration WHERE version='v136_inventory_display_evidence'"
        ).fetchone()[0]
        == marker
    )
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    enable(runtime, monkeypatch)
    p = preview(runtime)
    r = client.post("/wash/batches", json=consent(p))
    assert r.status_code == 202, r.text
    with pytest.raises(sqlite3.IntegrityError), write_transaction(conn):
        conn.execute("UPDATE wash_batch SET goal='1080p_sdr_hevc'")
    with pytest.raises(sqlite3.IntegrityError), write_transaction(conn):
        conn.execute("UPDATE wash_member SET version_id='old'")
    untouched()


def seed_two_real_episodes(
    library, monkeypatch, *, phases=("old", "new"), series_dir=False, numbers=(1, 2)
):
    """Two synthetic episodes share one received pack; stale native proof never washes."""
    from hashlib import sha256
    from app.application.upgrade_episode_proof import exact_source_proof
    from app.domain import resource_share_hash, resource_url_hash
    from app.services import strm
    from app.services.episode_identity import EpisodeResolver
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations
    from app.services.episode_identity.source_store import EpisodeSourceStore
    from app.services.episode_identity.store import EpisodeIdentityStore
    from test_episode_provider_publication import observation

    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    monkeypatch.setattr(batches, "preview_key", lambda: b"local-test-secret")
    monkeypatch.setenv(batches.ENV_SWITCH, "1")
    engine.manual_wash_worker_ready = True
    publish(conn, root)
    with write_transaction(conn):
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn, 229192)
        conn.execute("INSERT INTO episode_inventory_backfill VALUES(?,'s',NULL,'now')", (root,))
        conn.execute("INSERT INTO cloud_drive_instance VALUES('d','模拟','pan115',1,'now')")
    source = EpisodeSourceStore(conn)
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    catalogue = ResourceCatalog(conn)
    root_folder = path.parent
    if series_dir:
        (root_folder / "movie.nfo").write_text("<movie><tmdbid>13</tmdbid></movie>")
        root_folder = root_folder / "series"
        root_folder.mkdir()
        (root_folder / "tvshow.nfo").write_text("<tvshow><tmdbid>229192</tmdbid></tvshow>")
    all_paths = {}
    ids = {}
    for n in numbers:
        eid = conn.execute(
            "SELECT episode_id FROM episode_external_alias WHERE tmdb_id=229192 AND season=1 AND episode=? AND state='active'",
            (n,),
        ).fetchone()[0]
        ids[n] = eid
        label = f"S01E{n:02}"
        asset, version, previous = f"a-{n}", f"v-{n}", f"old-v-{n}"
        identity = dict(kind="tv", tmdb_id=229192, season=1, episode=n)
        physical = "/library/old-" + label + ".mkv"
        local_path = root_folder / (label + ".strm")
        signed = strm.build_strm_url(
            engine.config.redirectBaseURL, physical, "old-pick-" + str(n), "d"
        )
        local_path.write_text(signed)
        all_paths[local_path] = signed.encode()
        digest = sha256(signed.encode()).hexdigest()
        relative_path = local_path.relative_to(path.parent).as_posix()
        obs = dict(identity=identity, status="verified", path=relative_path, sha256=digest)
        if series_dir:
            obs.update(ownership="managed", identity_source="tvshow_nfo")
        conn.execute(
            "INSERT INTO media_asset(id,root_id,path,first_seen_scan_id,last_seen_scan_id) VALUES(?,?,?,'s','s')",
            (asset, root, relative_path),
        )
        for v in (previous, version):
            conn.execute(
                "INSERT INTO asset_version VALUES(?,?,?,?,'s','now')",
                (v, asset, v, json.dumps(obs)),
            )
        conn.execute("UPDATE media_asset SET current_version_id=? WHERE id=?", (version, asset))
        conn.execute(
            "INSERT INTO episode_asset_identity VALUES(?,?,229192,1,?,'now')", (version, eid, n)
        )
        conn.execute(
            "INSERT INTO episode_inventory_asset VALUES(?,1,'s',229192,1,?,?)", (version, n, digest)
        )
    conn.commit()
    for phase in phases:
        quality = {"old": "720p SDR HEVC", "new": "1080p SDR HEVC", "third": "2160p HDR10 HEVC"}[
            phase
        ]
        phase_numbers = (numbers[-1],) if phase == "third" else numbers
        scope_text = f"S01E{phase_numbers[0]:02}" + (
            f"-E{phase_numbers[-1]:02}" if len(phase_numbers) > 1 else ""
        )
        url = "https://115.com/s/synthetic-" + phase + "-pack"
        resource, origin = catalogue.ingest("rss", "沧元图 " + scope_text + " " + quality, url)
        catalogue.bind_resource_to_media(
            resource,
            tmdb_id=229192,
            media_kind="tv",
            title="沧元图",
            season=1,
            episodes=list(phase_numbers),
            coverage_kind="episode",
        )
        with write_transaction(conn):
            (statement,) = source.prepare(origin, series)
            claim = source.claim(statement)
            resolved = EpisodeResolver(conn).resolve(claim)
            EpisodeIdentityStore(conn).record_resolution(resolved, confirmed_by="resolver")
        run = "run-" + phase
        conn.execute(
            "INSERT INTO upgrade_run VALUES(?,?,NULL,NULL,?,'preview',1,'now')",
            (run, root, json.dumps(dict(kind="tv", tmdbId=229192, resolution=1080))),
        )
        members = []
        for n in phase_numbers:
            proof = exact_source_proof(conn, ids[n], origin, claim.source_sha256)
            label = f"S01E{n:02}"
            item = phase + str(n)
            file = dict(
                fid="share-" + item,
                name=f"沧元图.{label}.{quality.replace(' ', '.')}.mkv",
                size=100 + n,
            )
            identity = dict(kind="tv", tmdb_id=229192, season=1, episode=n)
            conn.execute(
                "INSERT INTO upgrade_item VALUES(?,?,?,?,NULL,NULL,'search','ok')",
                (item, run, "a-" + str(n), ("old-v-" if phase == "old" else "v-") + str(n)),
            )
            members.append(
                dict(
                    root_id=root,
                    run_id=run,
                    item_id=item,
                    drive_id="d",
                    resource_id=resource,
                    origin_id=origin,
                    origin_sha256=claim.source_sha256,
                    version_id=("old-v-" if phase == "old" else "v-") + str(n),
                    share_hash=resource_share_hash(url),
                    url_hash=resource_url_hash(url),
                    episode_id=ids[n],
                    source_dependency=proof.dependency_sha256,
                    source_statement=proof.claim.declaration_id,
                    identity=identity,
                    file=file,
                )
            )
        group = acq._insert_permission(conn, members, url, "/incoming")
        received = []
        for m in members:
            n = m["identity"]["episode"]
            item = m["item_id"]
            cloud_id = phase + "-cloud-" + str(n)
            original = "/incoming/" + m["file"]["name"]
            physical = "/library/old-S01E" + f"{n:02}" + ".mkv" if phase == "old" else original
            size = m["file"]["size"]
            pick = phase + "-pick-" + str(n)
            conn.execute(
                "INSERT INTO cloud_file VALUES(?,?,?,?,?,?,?,?,?,?,?,'now')",
                (
                    cloud_id,
                    "d",
                    item,
                    group,
                    original,
                    physical,
                    size,
                    pick,
                    "system",
                    "delivered" if phase == "old" else "candidate",
                    json.dumps(m["identity"], sort_keys=True),
                ),
            )
            received.append(dict(id=item, path=original, size=size, pickcode=pick))
            conn.execute(
                "UPDATE upgrade_acquisition_member SET cloud_file_id=?,outcome='candidate' WHERE acquisition_id=? AND item_id=?",
                (cloud_id, group, item),
            )
            if phase == "old":
                v = "v-" + str(n)
                conn.execute(
                    "INSERT INTO cloud_file_reference VALUES(?,'asset',?,1)", (cloud_id, v)
                )
                conn.execute(
                    "UPDATE upgrade_item SET state='completed',file_id=? WHERE id=?",
                    (cloud_id, item),
                )
                evidence = dict(
                    binding_version=1, new=dict(id=cloud_id, fid=item, drive_id="d"), dest=physical
                )
                conn.execute(
                    "INSERT INTO upgrade_receipt VALUES(?,?,?,?,?,'now')",
                    ("receipt-" + item, item, "old-v-" + str(n), v, json.dumps(evidence)),
                )
        conn.execute(
            "UPDATE transfer_job SET state='completed',receive_phase='completed',discovered_files_json=? WHERE id=?",
            (json.dumps(received), group),
        )
        conn.execute("UPDATE upgrade_acquisition SET state='candidate' WHERE id=?", (group,))
        if phase == "old":
            conn.execute("UPDATE upgrade_run SET state='completed' WHERE id=?", (run,))
        conn.commit()
        for n in phase_numbers:
            file = phase + "-cloud-" + str(n)
            if phase == "third":
                payload = hdr(
                    side_data_list=[
                        dict(
                            side_data_type="Mastering display metadata",
                            red_x="32/50",
                            red_y="16/50",
                            green_x="15/50",
                            green_y="30/50",
                            blue_x="75/500",
                            blue_y="6/100",
                            white_point_x="3127/10000",
                            white_point_y="3290/10000",
                            min_luminance="1/10000",
                            max_luminance="1000/1",
                        )
                    ]
                )
            else:
                payload = media(1280, 720) if phase == "old" else media(1920, 1080)
            record_inspected_tracks(conn, file, current_fingerprint(conn, file), payload)
    return ids, all_paths


def test_real_season_group_exact_old_receipts_partial_cancel_and_historical_misbinding(
    library, monkeypatch
):
    conn, engine, drive, path, client = library
    ids, all_paths = seed_two_real_episodes(library, monkeypatch)
    req = dict(kind="tv", tmdbId=229192, scope="season", season=1, goal="1080p_sdr_hevc")
    response = client.post("/wash/workspace", json=req)
    assert response.status_code == 200, response.text
    w = response.json()
    assert w["plan"]["episodeKeys"] == ["S01E01", "S01E02"], w
    assert len(w["plan"]["groups"]) == 1 and w["inventory"]["missing"] == 98
    preview = client.post(
        "/wash/preview",
        json=dict(workspace=req, expectedPlanHash=w["planHash"], maxAdditionalBytes=0),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["canConfirm"], preview.text
    # Same signed plan may not silently shrink after a confirmed NAS gap.
    gap = path.parent / "S01E01.strm"
    gap.unlink()
    updated = client.post("/wash/workspace", json=req).json()
    assert updated["inventory"]["missing"] == 99 and updated["plan"]["episodeKeys"] == ["S01E02"]
    assert "S01E01" in updated["plan"]["missingEpisodeKeys"]
    assert not updated["plan"]["retainedMembers"]
    assert client.post("/wash/batches", json=consent(preview.json())).status_code == 409
    gap.write_bytes(all_paths[gap])
    refreshed = client.post("/wash/workspace", json=req).json()
    preview = client.post(
        "/wash/preview",
        json=dict(workspace=req, expectedPlanHash=refreshed["planHash"], maxAdditionalBytes=0),
    )
    assert preview.status_code == 200 and preview.json()["canConfirm"]
    accepted = client.post("/wash/batches", json=consent(preview.json()))
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["counts"]["total"] == 2
    assert conn.execute("SELECT count(*) FROM wash_group").fetchone()[0] == 1
    # Simulate a member already claimed with an unknown original result.
    conn.execute(
        "UPDATE wash_member SET state='waiting',reason='original_request_unknown' WHERE episode_key='S01E01'"
    )
    conn.commit()
    r = client.post(
        f"/wash/batches/{accepted.json()['id']}/cancel",
        json=dict(operationId=str(uuid4()), confirm=True),
    )
    assert r.status_code == 200, r.text
    assert r.json()["counts"]["waiting"] == 1 and r.json()["counts"]["cancelled"] == 1
    assert r.json()["state"] == "waiting"
    assert conn.execute("SELECT active FROM wash_group").fetchone()[0] == 1
    # E01 is still reserved; independently available E02 must remain
    # selectable in fresh snapshots (including when E01's original outcome
    # became terminal unknown). Its old signed two-member scope is unchanged.
    for state, reason in [
        ("waiting", "original_request_unknown"),
        ("failed", "original_request_unconfirmed"),
    ]:
        with conn:
            conn.execute(
                "UPDATE wash_member SET state=?,reason=? WHERE episode_key='S01E01'",
                (state, reason),
            )
        mixed = client.post("/wash/workspace", json=req).json()
        assert mixed["plan"]["episodeKeys"] == ["S01E02"]
        assert mixed["plan"]["retainedMembers"] == [
            {
                "episodeKey": "S01E01",
                "reason": "active_batch" if state == "waiting" else reason,
            }
        ]
        assert len(mixed["sources"]) == 1 and mixed["sources"][0]["episodes"] == ["S01E02"]
    # Exact acquired source actually belongs to another episode; stale old
    # binding/receipt/STRM are still internally consistent. The old version
    # must not become a valid wash target on the basis of those alone.
    wrong = ids[2]
    frozen = json.loads(
        conn.execute("SELECT scope_json FROM upgrade_acquisition WHERE item_id='old1'").fetchone()[
            0
        ]
    )
    frozen["members"][0]["episode_id"] = wrong
    conn.execute(
        "UPDATE upgrade_acquisition SET scope_json=? WHERE item_id='old1'", (json.dumps(frozen),)
    )
    conn.commit()
    revised = client.post("/wash/workspace", json=req).json()
    assert revised["plan"]["episodeKeys"] == ["S01E02"] and revised["inventory"]["unverified"] == 1
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 2
    assert not drive.calls and not conn.execute("SELECT 1 FROM organize_plan").fetchone()
    assert all(p.read_bytes() == value for p, value in all_paths.items())


def test_declared_manifest_is_readable_but_cannot_authorize_or_duplicate(runtime, monkeypatch):
    import asyncio

    conn, engine, client, _, _ = runtime
    enable(runtime, monkeypatch)
    root = engine.config.inventory["rootId"]
    run = conn.execute("SELECT id FROM upgrade_run WHERE state='preview'").fetchone()[0]
    item = conn.execute("SELECT id FROM upgrade_item WHERE run_id=?", (run,)).fetchone()[0]
    catalog = ResourceCatalog(conn)
    resource, _ = catalog.ingest(
        "rss", "测试电影 (2020) 2160p HDR10 HEVC", "https://115.com/s/second-synthetic"
    )
    catalog.bind_resource_to_media(
        resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01"
    )

    class Manifest:
        async def walk_share(self, *_args, **_kwargs):
            return {
                "files": [
                    dict(
                        fileId="next",
                        name="测试电影.2020.2160p.HDR10.HEVC.mkv",
                        size=900,
                        parents=[],
                    )
                ]
            }

    asyncio.run(acq.prepare(conn, root, run, item, resource, "d", Manifest()))
    goal = {**MOVIE, "goal": GOAL}
    initial = client.post("/wash/workspace", json=goal).json()
    declared = [v for v in initial["sources"] if v["action"] == "acquire"][0]
    custom = {**goal, "mode": "custom", "sourceIds": [declared["id"]]}
    w = client.post("/wash/workspace", json=custom).json()
    body = dict(workspace=custom, expectedPlanHash=w["planHash"], maxAdditionalBytes=900)
    p = client.post("/wash/preview", json=body).json()
    assert not p["canConfirm"] and p["unavailableReason"] == "acquisition_not_ready"
    assert p["workspace"]["plan"]["additionalBytes"] == 900
    insufficient = client.post("/wash/preview", json={**body, "maxAdditionalBytes": 899}).json()
    assert insufficient["unavailableReason"] == "budget_exceeded"
    assert client.post("/wash/batches", json=consent(p)).status_code == 409
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 1
    # An original request exists under a different legacy operation; the
    # same share may not remain a fresh proposal after that reservation.
    ticket = conn.execute("SELECT id FROM upgrade_acquisition_preview").fetchone()[0]
    acq.authorize_prepared(conn, root, run, item, ticket, 1, "/pending")
    assert client.post("/wash/preview", json=body).status_code == 409
    assert client.post("/wash/batches", json=consent(p)).status_code == 409
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 2
    assert not conn.execute("SELECT 1 FROM wash_batch").fetchone()


def test_adapter_stops_expired_or_global_risk_and_no_forged_completion(runtime, monkeypatch):
    conn, engine, client, _, untouched = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    r = client.post("/wash/batches", json=consent(p))
    assert r.status_code == 202, r.text
    member = conn.execute("SELECT id FROM wash_member").fetchone()[0]
    cfg, folder = engine.config.inventory, engine.config.localMediaRoot
    future = batches.now_utc() + timedelta(days=2)
    conn.execute(
        """INSERT INTO pan115_runtime_state(drive_id,circuit_state,circuit_until,risk_count,updated_at)
        VALUES('other-drive','open',?,1,?)""",
        (future.isoformat(), batches.now_utc().isoformat()),
    )
    conn.commit()
    with pytest.raises(batches.WashConflict), write_transaction(conn):
        batches.prepare_existing_member(conn, cfg, folder, member, worker_ready=True)
    assert (
        conn.execute(
            "SELECT circuit_until FROM pan115_runtime_state WHERE drive_id='other-drive'"
        ).fetchone()[0]
        == future.isoformat()
    )
    conn.execute("DELETE FROM pan115_runtime_state WHERE drive_id='other-drive'")
    conn.commit()
    deadline = batches.now_utc() + timedelta(hours=7)
    monkeypatch.setattr(batches, "now_utc", lambda: deadline)
    with pytest.raises(batches.WashConflict), write_transaction(conn):
        batches.prepare_existing_member(conn, cfg, folder, member, worker_ready=True)
    with pytest.raises(sqlite3.IntegrityError), write_transaction(conn):
        conn.execute(
            "UPDATE wash_member SET state='completed',receipt_id='fake',legacy_item_id='fake'"
        )
    assert client.get("/wash/batches/" + r.json()["id"]).json()["state"] == "queued"
    assert batches.settle_expired_unused(conn, cfg) == 1
    assert batches.settle_expired_unused(conn, cfg) == 0
    expired = client.get("/wash/batches/" + r.json()["id"]).json()
    assert (
        expired["state"] == "cancelled"
        and expired["members"][0]["reason"] == "authorization_expired"
    )
    untouched()


def test_release_guard_blocks_active_batch_even_without_legacy_queue(runtime, monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    from nas_release import ReleaseBusy, require_idle

    conn, _, client, _, untouched = runtime
    enable(runtime, monkeypatch)
    p = preview(runtime)
    r = client.post("/wash/batches", json=consent(p))
    assert r.status_code == 202, r.text
    key = r.json()["id"]
    with pytest.raises(ReleaseBusy) as err:
        require_idle(conn)
    assert err.value.jobs == 1 and err.value.job_ids == [key]
    cancel = client.post(
        f"/wash/batches/{key}/cancel", json=dict(operationId=str(uuid4()), confirm=True)
    )
    assert cancel.status_code == 200
    require_idle(conn)
    untouched()
