"""Offline wash entry point: no provider, task, transfer, file, or legacy-rule mutations."""

import asyncio
from datetime import datetime, timezone
import json

import pytest
from pydantic import ValidationError

from app.application import manual_wash as wash, upgrade_acquisition as acq
from app.application.verified_media_specs import current_fingerprint, record_inspected_tracks
from app.contracts.manual_wash import WashWorkspaceRequest as Request
from test_v6_verified_media_specs import media, hdr
from test_v6_upgrades import library as _library, acquisition_scope as _acquisition_scope

# pytest registers the original fixture names via explicit aliases.
library_fixture = pytest.fixture(name="library")(_library.__wrapped__)
acquisition_fixture = pytest.fixture(name="acquisition_scope")(_acquisition_scope.__wrapped__)


MOVIE = {"kind": "movie", "tmdbId": 13, "scope": "movie"}
TV = {"kind": "tv", "tmdbId": 13, "scope": "season", "season": 1}
GOAL = "4k_hdr10_hevc"


def publish(conn, root):
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE asset_scan SET status='published',finished_at=?,started_at=? WHERE id='s'",
        (now, now),
    )
    conn.execute("UPDATE asset_root SET health='healthy',published_scan_id='s' WHERE id=?", (root,))
    conn.commit()


def receipt(conn, root):
    # Fixture for an immutable previous replacement in the same physical slot.
    conn.execute(
        "INSERT INTO asset_version SELECT 'old',asset_id,'old-fp',observation_json,scan_id,created_at FROM asset_version WHERE id='v'"
    )
    conn.execute(
        "INSERT INTO upgrade_run VALUES('done',?,NULL,NULL,'{}','completed',2,'now')", (root,)
    )
    conn.execute(
        "INSERT INTO upgrade_item VALUES('item','done','a','old','1',NULL,'completed','ok')"
    )
    evidence = dict(
        binding_version=1, dest="/library/A.1080p.mkv", new=dict(id="1", fid="1", drive_id="d")
    )
    conn.execute(
        "INSERT INTO upgrade_receipt VALUES('rc','item','old','v',?,'now')", (json.dumps(evidence),)
    )
    conn.commit()


@pytest.mark.parametrize(
    "extra",
    [
        {**TV, "season": None},
        {**TV, "scope": "series"},
        {**MOVIE, "season": 1},
        {**MOVIE, "scope": "series"},
        {**TV, "kind": "movie"},
        {**MOVIE, "budget": 100},
        {**MOVIE, "goal": "2160p"},
        {**MOVIE, "sourceIds": ["x"]},
        {**MOVIE, "goal": GOAL, "mode": "custom", "sourceIds": ["x", "x"]},
    ],
)
def test_scope_is_explicit(extra):
    with pytest.raises(ValidationError):
        Request(**extra)


@pytest.mark.parametrize(
    "fmt,target,ok",
    [
        (wash.Format(720, "H.264", "SDR", 8, 1280, 720), GOAL, True),
        (wash.Format(2160, "H.265", "DV", 10, 3840, 2160), GOAL, False),
        (wash.Format(2160, "H.265", "HDR", 10, 3840, 2160), GOAL, False),
        (wash.Format(2160, "H.265", "HDR10", 10, 3840, 2160), GOAL, False),
        (wash.Format(2160, "H.265", "SDR", 10, 3840, 2160), "1080p_sdr_hevc", False),
        (wash.Format(1080, "H.264", "SDR", 8, 1920, 1080), "1080p_sdr_hevc", True),
        (None, GOAL, False),
    ],
)
def test_protect_old(fmt, target, ok):
    assert wash._eligible(fmt, target) is ok


def test_recommend_and_manual_supplement_compare_only_unique_exact_files():
    a, b, c = (wash.Choice(s, "acquire", "declared") for s in "abc")
    for n in (1, 2, 3, 4, 5):
        a.add(f"S01E{n:02}", str(n), 100 * n)
    for n in (4, 5, 6):
        b.add(f"S01E{n:02}", str(n), 100 * n)
    c.add("S01E01", "ambiguous", 12)
    c.add("S01E07", "ambiguous", 12)
    pool = {"a": a, "b": b, "c": c}

    def select(req):
        return wash.select_plan(Request(**TV, goal=GOAL, **req), pool, 8, True)

    sources, plan = select({})
    assert [s.id for s in sources] == ["a", "b"]
    assert [len(g.episodeKeys) for g in plan.groups] == [5, 1]
    assert plan.additionalBytes == 2100 and plan.retained == 2
    _, one = select(dict(mode="custom", sourceIds=["b"]))
    assert one.episodeKeys == ["S01E04", "S01E05", "S01E06"] and one.additionalBytes == 1500
    _, both = select(dict(mode="custom", sourceIds=["b", "a"]))
    assert [len(g.episodeKeys) for g in both.groups] == [3, 3]
    assert select(dict(mode="custom"))[1].unavailableReason == "select_source"
    with pytest.raises(ValueError):
        select(dict(mode="custom", sourceIds=["a", "unknown"]))


def test_initial_goal_and_no_write(library):
    conn, engine, drive, path, client = library
    before = path.read_bytes()
    result = client.post("/wash/workspace", json=MOVIE).json()
    assert result["plan"]["unavailableReason"] == "inventory_unavailable"
    publish(conn, engine.config.inventory["rootId"])
    result = client.post("/wash/workspace", json=MOVIE).json()
    assert result["goal"] is None and result["canExecute"] is False
    assert result["inventory"] == dict(
        present=1, missing=0, unverified=1, quality=[dict(label="规格未验证", count=1)]
    )
    assert result["plan"]["unavailableReason"] == "goal_required"
    assert client.post("/wash/workspace", json={**MOVIE, "scope": "season"}).status_code == 422
    assert not drive.calls and path.read_bytes() == before
    for table in ("upgrade_run", "transfer_job", "resource_command", "upgrade_rule"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_tv_metadata_unavailable_unknown_gap_and_no_expansion(library):
    conn, engine, _, _, client = library
    root = engine.config.inventory["rootId"]
    publish(conn, root)
    one = client.post("/wash/workspace", json=TV).json()
    assert one["inventory"]["missing"] is None and one["plan"]["missingEpisodeKeys"] is None
    conn.execute(
        "INSERT INTO episode_provider_snapshot VALUES('ss',13,1,'{}','hash',1,'now','now')"
    )
    conn.execute("INSERT INTO episode_provider_head VALUES(13,1,'ss')")
    for s, e, date in ((1, 4, "2000-01-01"), (1, 5, "2099-01-01"), (2, 1, "2000-01-01")):
        conn.execute(
            "INSERT INTO episode_provider_episode VALUES('ss',13,?,?,NULL,NULL,?,'observed')",
            (s, e, date),
        )
    conn.commit()
    one = client.post("/wash/workspace", json={**TV, "goal": GOAL}).json()
    all_ = client.post(
        "/wash/workspace", json={"kind": "tv", "scope": "series", "tmdbId": 13, "goal": GOAL}
    ).json()
    assert one["seasons"] == [1, 2] and one["inventory"]["missing"] == 1
    assert all_["inventory"]["missing"] == 2 and all_["plan"]["episodeKeys"] == []
    assert one["plan"]["missingEpisodeKeys"] == ["S01E04"]
    assert all_["plan"]["missingEpisodeKeys"] == ["S01E04", "S02E01"]
    conn.execute("UPDATE episode_provider_snapshot SET complete=0")
    conn.commit()
    assert client.post("/wash/workspace", json=TV).json()["inventory"]["missing"] is None


def test_bounded_local_evidence_and_declared_not_verified(acquisition_scope):
    (conn, engine, drive, path, client), scope = acquisition_scope
    root, run, item, res = scope
    publish(conn, root)
    receipt(conn, root)
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media())
    goal = {**MOVIE, "goal": GOAL}
    before = path.read_bytes()
    initial = client.post("/wash/workspace", json=goal).json()
    assert initial["inventory"]["unverified"] == 0 and initial["plan"]["episodeKeys"] == []

    class Simulated:
        async def walk_share(self, *args, **kwargs):
            return {
                "files": [
                    dict(
                        fileId="123",
                        name="测试电影.2020.2160p.HDR10.HEVC.mkv",
                        size=2097,
                        parents=[],
                    )
                ]
            }

    # Existing fixture source explicitly claims SDR: the selected file claims
    # HDR10. Never advertise that disagreement as a matching declaration.
    asyncio.run(acq.prepare(conn, *scope, "d", Simulated()))
    conflict = client.post("/wash/workspace", json=goal).json()
    assert conflict["plan"]["episodeKeys"] == [] and not conflict["sources"]
    # New fixture source consistently labeled. A changed origin needs a fresh
    # verified manifest rather than applying a previous ticket to new evidence.
    from app.resource_catalog import ResourceCatalog

    catalog = ResourceCatalog(conn)
    resource, _ = catalog.ingest(
        "telegram", "测试电影 (2020) 2160p HDR10 HEVC", "https://115.com/s/wash-approved-synthetic"
    )
    catalog.bind_resource_to_media(
        resource, tmdb_id=13, media_kind="movie", title="测试电影", release_date="2020-01-01"
    )
    ticket = asyncio.run(acq.prepare(conn, root, run, item, resource, "d", Simulated()))
    r = client.post("/wash/workspace", json=goal)
    assert r.status_code == 200, r.text
    (source,) = r.json()["sources"]
    assert source["action"] == "acquire" and source["evidence"] == "declared"
    assert r.json()["plan"]["additionalBytes"] == 2097 and r.json()["plan"]["episodeKeys"] == [
        "movie"
    ]
    assert (
        client.post(
            "/wash/workspace", json={**goal, "mode": "custom", "sourceIds": [source["id"]]}
        ).json()["plan"]
        == r.json()["plan"]
    )
    assert (
        not drive.calls
        and path.read_bytes() == before
        and not conn.execute("SELECT 1 FROM transfer_job").fetchone()
    )
    assert (
        "mock-share-secret" not in r.text
        and "xyz1" not in r.text
        and ticket["previewId"] not in r.text
    )
    conn.execute("UPDATE upgrade_acquisition_preview SET expires_at='2000-01-01'")
    conn.commit()
    assert (
        client.post(
            "/wash/workspace", json={**goal, "mode": "custom", "sourceIds": [source["id"]]}
        ).status_code
        == 409
    )
    assert client.post("/wash/workspace", json=goal).json()["plan"]["episodeKeys"] == []


def test_hdr_generic_hlg_and_explicit_hdr10_are_distinct(library):
    conn, _, _, _, _ = library
    fp = current_fingerprint(conn, "2")
    metadata = {
        k: "1/2"
        for k in (
            "red_x",
            "red_y",
            "green_x",
            "green_y",
            "blue_x",
            "blue_y",
            "white_point_x",
            "white_point_y",
            "min_luminance",
            "max_luminance",
        )
    }
    metadata.update(
        red_x="32/50",
        green_x="15/50",
        blue_x="75/500",
        min_luminance="1/100",
        max_luminance="1000/1",
    )
    payload = hdr(side_data_list=[{"side_data_type": "Mastering display metadata", **metadata}])
    record_inspected_tracks(conn, "2", fp, payload)
    assert wash._format(conn, "2").dynamic == "HDR10"
    record_inspected_tracks(conn, "2", fp, hdr())
    assert wash._format(conn, "2").dynamic == "HDR"  # earlier evidence was too coarse
    conn.execute("UPDATE cloud_file SET size=size+1 WHERE id='2'")
    conn.commit()
    assert wash._format(conn, "2") is None


def test_exact_reuse_is_zero_additional_bytes_and_revoked_binding_is_not_a_choice(
    acquisition_scope,
):
    from app.resource_catalog import ResourceCatalog

    (conn, _, drive, path, client), (root, run, item, _) = acquisition_scope
    publish(conn, root)
    receipt(conn, root)
    # Old movie is 720p; the separately obtained, measured candidate is 4K
    # HEVC HDR10. Select proof via a genuine entry-point-generated permission.
    record_inspected_tracks(conn, "1", current_fingerprint(conn, "1"), media(1280, 720))
    catalog = ResourceCatalog(conn)
    resource, _ = catalog.ingest(
        "telegram", "测试电影 (2020) 2160p HDR10", "https://115.com/s/wash-reuse-synthetic"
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
    # Simulated, already completed receipt. Read-only workspace never calls a drive.
    conn.execute(
        "UPDATE transfer_job SET state='completed',receive_phase='completed' WHERE id=?", (key,)
    )
    conn.execute("UPDATE upgrade_acquisition SET state='candidate' WHERE id=?", (key,))
    identity = json.dumps(saved["identity"], sort_keys=True)
    conn.execute(
        "INSERT INTO cloud_file VALUES('got','d','obtained',?,?,?,?,?,'system','candidate',?,'now')",
        (
            key,
            "/temp/" + selected.name,
            "/temp/" + selected.name,
            selected.size,
            "private",
            identity,
        ),
    )
    conn.execute(
        "UPDATE upgrade_acquisition_member SET cloud_file_id='got',outcome='candidate' WHERE acquisition_id=?",
        (key,),
    )
    conn.commit()
    conn.execute(
        "UPDATE transfer_job SET discovered_files_json=? WHERE id=?",
        (
            json.dumps(
                [dict(id="obtained", path="/temp/" + selected.name, size=250, pickcode="private")]
            ),
            key,
        ),
    )
    conn.commit()
    # Exact acquisition succeeded but no quality proof yet. Do not label this
    # file as validated just because its filename says HDR10.
    assert not client.post("/wash/workspace", json={**MOVIE, "goal": GOAL}).json()["sources"]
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
    record_inspected_tracks(
        conn,
        "got",
        current_fingerprint(conn, "got"),
        hdr(side_data_list=[dict(side_data_type="Mastering display metadata", **p)]),
    )
    result = client.post("/wash/workspace", json={**MOVIE, "goal": GOAL})
    assert result.status_code == 200, result.text
    assert (
        result.json()["plan"]["episodeKeys"] == ["movie"]
        and result.json()["plan"]["additionalBytes"] == 0
    )
    (source,) = result.json()["sources"]
    assert source["evidence"] == "verified" and source["action"] == "reuse"
    conn.execute("DELETE FROM resource_media_binding WHERE resource_id=?", (resource,))
    conn.commit()
    assert not client.post("/wash/workspace", json={**MOVIE, "goal": GOAL}).json()["sources"]
    assert not drive.calls and path.exists()


def test_real_season_scope_never_substitutes_gap_or_other_season(library):
    conn, engine, drive, path, client = library
    root = engine.config.inventory["rootId"]
    publish(conn, root)
    data = json.loads(
        conn.execute("SELECT observation_json FROM asset_version WHERE id='v'").fetchone()[0]
    )
    conn.execute(
        "INSERT INTO episode_provider_snapshot VALUES('scope',13,1,'{}','hash',1,'now','now')"
    )
    conn.execute("INSERT INTO episode_provider_head VALUES(13,1,'scope')")
    for s, e in ((1, 1), (1, 2), (1, 3), (2, 1)):
        conn.execute(
            "INSERT INTO episode_provider_episode VALUES('scope',13,?,?,NULL,NULL,'2000-01-01','observed')",
            (s, e),
        )
        if (s, e) == (1, 3):
            continue
        asset = f"a{s}_{e}"
        v = f"v{s}_{e}"
        fid = f"f{s}_{e}"
        p = f"S{s:02d}E{e:02d}.strm"
        (path.parent / p).write_bytes(path.read_bytes())
        identity = dict(kind="tv", tmdb_id=13, season=s, episode=e)
        observation = dict(data, path=p, identity=identity)
        conn.execute(
            "INSERT INTO media_asset(id,root_id,path,first_seen_scan_id,last_seen_scan_id) VALUES(?,?,?,'s','s')",
            (asset, root, p),
        )
        conn.execute(
            "INSERT INTO asset_version VALUES(?,?,?,?,'s','now')",
            (v, asset, v, json.dumps(observation)),
        )
        conn.execute("UPDATE media_asset SET current_version_id=? WHERE id=?", (v, asset))
        conn.execute(
            "INSERT INTO cloud_file VALUES(?,'d',?,NULL,?,?,10,'private','system','delivered',?,'now')",
            (fid, fid, p, p, json.dumps(identity, sort_keys=True)),
        )
        conn.execute("INSERT INTO cloud_file_reference VALUES(?,'asset',?,1)", (fid, v))
    conn.commit()
    first = client.post("/wash/workspace", json={**TV, "goal": "1080p_sdr_hevc"}).json()
    assert (
        first["seasons"] == [1, 2]
        and first["inventory"]["present"] == 2
        and first["inventory"]["missing"] == 1
    )
    assert first["inventory"]["unverified"] == 2 and first["plan"]["retained"] == 2
    whole = client.post(
        "/wash/workspace", json={"kind": "tv", "tmdbId": 13, "scope": "series", "goal": GOAL}
    ).json()
    assert whole["inventory"]["present"] == 3 and whole["inventory"]["missing"] == 1
    assert not whole["sources"] and not whole["plan"]["episodeKeys"] and not drive.calls
