"""Local read models keep root, media identity, episode and file scopes distinct."""

from dataclasses import asdict
from datetime import timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from app.application.asset_inventory import catalog_transaction
from app.contracts.assets import AssetObservation, MediaIdentity, FilesystemInventory
from app.services.filesystem_catalog.library import AssetLibraryQuery
from app.services.filesystem_catalog.store import CatalogStateError
from test_asset_catalog import TIME, catalog as catalog, connect, publish, registered


def observation(ref, *, kind="movie", tmdb=101, season=None, episode=None, status="verified"):
    key = MediaIdentity(kind, tmdb, season, episode) if status == "verified" else None
    return AssetObservation(ref, "a" * 64, 123, 456, status, "managed", key, "nfo")


def seed(conn, root_id, observations):
    root = conn.execute("SELECT path FROM asset_root WHERE id=?", (root_id,)).fetchone()[0]
    merged = {}
    for row in conn.execute("SELECT v.observation_json FROM media_asset a JOIN asset_version v ON v.id=a.current_version_id WHERE a.root_id=?", (root_id,)):
        raw = json.loads(row[0])
        raw["identity"] = MediaIdentity(**raw["identity"]) if raw["identity"] else None
        merged[raw["path"]] = AssetObservation(**raw)
    merged.update({item.path: item for item in observations})
    return publish(conn, root_id, FilesystemInventory(root, TIME.isoformat(), TIME.isoformat(), True, 0, list(merged.values()), []))


@pytest.fixture
def library(catalog, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    root_id = registered(catalog, root)
    observations = [
        observation("电影/A (wrong tmdb-999)/a.strm"),
        observation("电影/A (wrong tmdb-999)/a-4k.strm"),
        observation("剧集/B/Season 0/S00E01.strm", kind="tv", tmdb=202, season=0, episode=1),
        observation("剧集/B/Season 1/S01E01.strm", kind="tv", tmdb=202, season=1, episode=1),
        observation("动漫/B/Season 1/S01E01.strm", kind="tv", tmdb=202, season=1, episode=1),
        observation("电影/Conflict/c.strm", status="unidentified"),
    ]
    seed(catalog, root_id, observations)
    return AssetLibraryQuery(catalog), root_id


def test_stats_distinguish_media_episodes_and_multiple_files(library):
    query, root_id = library
    result = query.stats(root_id, now=TIME)
    assert {field: result[field] for field in (
        "file_count", "verified_file_count", "unresolved_file_count", "movie_count", "tv_count",
        "media_count", "episode_count", "special_episode_count", "additional_version_count",
    )} == dict(zip(("file_count", "verified_file_count", "unresolved_file_count", "movie_count", "tv_count",
                    "media_count", "episode_count", "special_episode_count", "additional_version_count"),
                   (6, 5, 1, 1, 1, 2, 2, 1, 2), strict=True))
    assert result["root"]["inventory_state"] == "unknown"
    assert result["can_assert_missing"] is False
    assert not query.conn.in_transaction


def test_identity_comes_from_verified_observation_not_folder_label(library):
    query, root_id = library
    page = query.media_page(root_id, kind="movie", now=TIME)
    assert page["total"] == 1
    item = page["items"][0]
    assert item["tmdb_id"] == 101 and item["file_count"] == 2
    assert item["label"] == "A (wrong tmdb-999)" and item["label_source"] == "path"
    assert item["status"] == "indexed"
    assert query.media_page(root_id, tmdb_id=999, now=TIME)["total"] == 0


def test_episode_zero_and_variants_are_not_dropped(library):
    query, root_id = library
    rows = query.episodes(root_id, 202, now=TIME)["items"]
    assert [(row["season"], row["episode"], row["file_count"]) for row in rows] == [(0, 1, 1), (1, 1, 2)]
    assert query.episodes(root_id, 202, season=0, now=TIME)["items"] == [rows[0]]
    files = query.files(root_id, "tv", 202, now=TIME)
    assert files["total"] == 3 and len({row["id"] for row in files["items"]}) == 3
    assert all(row["version_id"] and row["sha256"] for row in files["items"])


def test_kind_and_category_filters_never_mix_media_namespaces(library):
    query, root_id = library
    seed(query.conn, root_id, [observation("电影/a.strm"), observation("剧集/a.strm", kind="tv", tmdb=101, season=1, episode=1)])
    assert query.media_page(root_id, tmdb_id=101, now=TIME)["total"] == 2
    assert query.media_page(root_id, kind="movie", tmdb_id=101, now=TIME)["total"] == 1
    assert query.media_page(root_id, category="剧集", now=TIME)["items"][0]["kind"] == "tv"


def test_roots_do_not_share_presence_even_with_same_identity(library, tmp_path):
    query, root_id = library
    other = tmp_path / "other"
    other.mkdir()
    other_id = registered(query.conn, other)
    seed(query.conn, other_id, [observation("剧集/B/S01E99.strm", kind="tv", tmdb=202, season=1, episode=99)])
    assert query.episodes(other_id, 202, now=TIME)["items"][0]["episode"] == 99
    assert all(item["episode"] != 99 for item in query.episodes(root_id, 202, now=TIME)["items"])


def test_full_sql_pagination_is_stable_and_counts_before_paging(library):
    query, root_id = library
    seed(query.conn, root_id, [observation(f"电影/{i}/a.strm", tmdb=i + 1) for i in range(205)])
    first = query.media_page(root_id, kind="movie", limit=200, now=TIME)
    second = query.media_page(root_id, kind="movie", offset=200, limit=200, now=TIME)
    assert first["total"] == second["total"] == 205
    assert len(first["items"]) == 200 and len(second["items"]) == 5
    assert [item["tmdb_id"] for item in first["items"] + second["items"]] == list(range(1, 206))


def test_empty_pages_keep_filtered_totals(library):
    query, root_id = library
    for result in (query.media_page(root_id, offset=99, now=TIME),
                   query.episodes(root_id, 202, offset=99, now=TIME),
                   query.files(root_id, "movie", 101, offset=99, now=TIME)):
        assert result["total"] == 2 and result["items"] == []
    assert query.media_page(root_id, tmdb_id=999, now=TIME)["total"] == 0


def test_nonpresent_versions_do_not_contribute_to_presence(library):
    query, root_id = library
    with catalog_transaction(query.conn):
        query.conn.execute("UPDATE media_asset SET state='missing_candidate' WHERE path LIKE '%a-4k.strm'")
    stats = query.stats(root_id, now=TIME)
    assert stats["nonpresent_file_count"] == 1 and stats["verified_file_count"] == 4
    assert stats["additional_version_count"] == 1
    assert query.files(root_id, "movie", 101, now=TIME)["total"] == 1


def test_scan_issues_and_latest_observations_do_not_use_old_good_versions(library):
    query, root_id = library
    asset = query.files(root_id, "movie", 101, now=TIME)["items"][0]
    with catalog_transaction(query.conn):
        query.conn.execute("INSERT INTO asset_scan_issue VALUES (?,0,?,'identity_conflict')", (asset["last_seen_scan_id"], asset["path"]))
    assert query.files(root_id, "movie", 101, now=TIME)["total"] == 1
    with catalog_transaction(query.conn):
        query.conn.execute("UPDATE asset_scan_observation SET observation_json=json_set(observation_json,'$.identity',NULL,'$.status','unidentified') WHERE scan_id=? AND path!=? AND path LIKE '电影/A%'", (asset["last_seen_scan_id"], asset["path"]))
    assert query.files(root_id, "movie", 101, now=TIME)["total"] == 0


def test_issue_for_the_same_path_in_an_old_scan_does_not_quarantine_new_facts(library):
    query, root_id = library
    asset = query.files(root_id, "movie", 101, now=TIME)["items"][0]
    with catalog_transaction(query.conn):
        query.conn.execute("INSERT INTO asset_scan_issue VALUES (?,0,?,'old_issue')", (asset["last_seen_scan_id"], asset["path"]))
    assert query.files(root_id, "movie", 101, now=TIME)["total"] == 1
    seed(query.conn, root_id, [])
    assert query.files(root_id, "movie", 101, now=TIME)["total"] == 2


@pytest.mark.parametrize("identity", [
    {"kind": "movie", "tmdb_id": True}, {"kind": "movie", "tmdb_id": "101"},
    {"kind": "movie", "tmdb_id": 0}, {"kind": "movie", "tmdb_id": 101, "season": 1},
    {"kind": "tv", "tmdb_id": 101, "season": 0, "episode": 0},
    {"kind": "tv", "tmdb_id": 101, "season": 1, "episode": "2"},
])
def test_malformed_identity_is_quarantined_not_coerced(library, identity):
    query, root_id = library
    raw = asdict(observation("电影/a.strm"))
    raw["identity"] = identity
    with catalog_transaction(query.conn):
        query.conn.execute("UPDATE asset_scan_observation SET observation_json=?", (json.dumps(raw),))
    assert query.media_page(root_id, now=TIME)["total"] == 0


def test_unhealthy_or_stale_roots_never_authorize_missing_actions(library):
    query, root_id = library
    result = query.stats(root_id, now=TIME + timedelta(hours=1))
    assert result["can_assert_missing"] is False and not result["root"]["is_fresh"]
    with catalog_transaction(query.conn):
        query.conn.execute("UPDATE asset_root SET health='unavailable'")
    assert query.episodes(root_id, 202, now=TIME)["root"]["inventory_state"] == "unknown"
    assert "missing_episode_count" not in result


def test_read_query_does_not_touch_files_or_require_emby_tables(library, monkeypatch):
    query, root_id = library
    def forbidden(*args, **kwargs):
        raise AssertionError("filesystem access during inventory read")
    monkeypatch.setattr(Path, "open", forbidden)
    assert query.stats(root_id, now=TIME)["media_count"] == 2
    assert query.media_page(root_id, now=TIME)["total"] == 2


def test_read_snapshot_survives_concurrent_publish_and_does_not_commit_owner(library, tmp_path):
    query, root_id = library
    other = connect(tmp_path / "catalog.sqlite")
    try:
        with query.catalog.snapshot():
            before = query.stats(root_id, now=TIME)
            with catalog_transaction(other):
                other.execute("UPDATE asset_root SET health='unavailable'")
            after = query.stats(root_id, now=TIME)
            assert before == after
        assert query.stats(root_id, now=TIME)["root"]["health"] == "unavailable"
        query.conn.execute("BEGIN")
        query.conn.execute("UPDATE asset_root SET reason='owner-change'")
        query.stats(root_id, now=TIME)
        assert query.conn.in_transaction
        query.conn.rollback()
        assert query.stats(root_id, now=TIME)["root"]["reason"] == ""
    finally:
        other.close()


def test_query_accepts_readonly_database_and_unknown_root_is_explicit(library, tmp_path):
    _, root_id = library
    conn = sqlite3.connect((tmp_path / "catalog.sqlite").as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        assert AssetLibraryQuery(conn).stats(root_id, now=TIME)["file_count"] == 6
        with pytest.raises(CatalogStateError, match="root_not_registered"):
            AssetLibraryQuery(conn).stats("absent", now=TIME)
    finally:
        conn.close()
