"""Durability, publication races and fail-closed behavior of the shadow catalog."""

import hashlib
import json
import os
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
from unittest.mock import AsyncMock

import pytest

from app.application.asset_inventory import catalog_transaction, register_root, scan_root
from app.contracts.assets import AssetObservation, MediaIdentity
from app.contracts.strm import redirect_signature
from app.migrations.v75_shadow_asset_catalog import apply
from app.migrations import v76_asset_scan_schedule
from app.migrations import v94_inventory_quarantine_index
from app.services.filesystem_catalog.binding import MARKER, register_binding
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.scanner import FilesystemScanner
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore


KEY = b"shadow-catalog-test-key-32-bytes!!"
TIME = datetime(2026, 10, 16, 0, 0, tzinfo=timezone.utc)


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "catalog.sqlite"
    conn = connect(path)
    with catalog_transaction(conn):
        conn.execute("CREATE TABLE schema_migration (version TEXT PRIMARY KEY, applied_at TEXT)")
        apply(conn)
        v76_asset_scan_schedule.apply(conn)
        v94_inventory_quarantine_index.apply(conn)
        from app.migrations import v95_episode_identity
        v95_episode_identity.apply(conn)
    yield conn
    conn.close()


def content(pickcode="pick1"):
    sig = redirect_signature("/Media/test.mkv", pickcode, "drive1", KEY)
    return f"http://nas:11580/redirect?path=/Media/test.mkv&pickcode={pickcode}&driveId=drive1&sig={sig}"


def media(tmp_path, count=1):
    root = tmp_path / "media"
    root.mkdir()
    for n in range(count):
        directory = root / f"Movie-{n} {{tmdb-{n + 1}}}"
        directory.mkdir()
        (directory / "movie.strm").write_text(content())
        (directory / "movie.nfo").write_text(f"<movie><tmdbid>{n + 1}</tmdbid></movie>")
    return root


def registered(conn, root):
    return register_root(conn, root, initialize_marker=True, mount_confirmed=True)["id"]


def publish(conn, root_id, inventory, now=TIME):
    store = CatalogStore(conn)
    with catalog_transaction(conn):
        scan_id = store.begin(root_id, now=now)
    with catalog_transaction(conn):
        store.stage(scan_id, inventory, now=now)
        store.publish(scan_id, now=now)
    return scan_id


def test_migration_is_atomic_additive_and_has_no_root_side_effects(tmp_path):
    conn = sqlite3.connect(tmp_path / "rollback.sqlite")
    conn.execute("CREATE TABLE schema_migration (version TEXT PRIMARY KEY, applied_at TEXT)")
    conn.execute("CREATE TABLE legacy (value TEXT)")
    conn.execute("INSERT INTO legacy VALUES ('preserved')")
    conn.commit()
    conn.execute("BEGIN")
    apply(conn)
    assert conn.in_transaction
    conn.rollback()
    assert conn.execute("SELECT * FROM legacy").fetchall() == [("preserved",)]
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name = 'asset_root'").fetchall()
    assert not conn.execute("SELECT * FROM schema_migration").fetchall()
    conn.close()


def test_registration_is_explicit_idempotent_and_does_not_create_missing_roots(catalog, tmp_path):
    root = media(tmp_path)
    with pytest.raises(CatalogReadError, match="mount_confirmation_required"):
        register_root(catalog, root, initialize_marker=True)
    with pytest.raises(CatalogReadError, match="root_marker_missing"):
        register_root(catalog, root)
    assert not (root / MARKER).exists()
    root_id = registered(catalog, root)
    marker = (root / MARKER).read_bytes()
    assert register_root(catalog, root)["id"] == root_id
    assert (root / MARKER).read_bytes() == marker
    child = root / "nested"
    child.mkdir()
    with pytest.raises(CatalogStateError, match="root_overlap"):
        registered(catalog, child)
    assert not (child / MARKER).exists()
    absent = tmp_path / "absent"
    with pytest.raises(CatalogReadError, match="root_unavailable"):
        registered(catalog, absent)
    assert not absent.exists()


@pytest.mark.parametrize("marker", [b"broken", b"[]", b'{"format":2,"root_id":"x"}'])
def test_existing_invalid_marker_is_never_overwritten(catalog, tmp_path, marker):
    root = media(tmp_path)
    (root / MARKER).write_bytes(marker)
    with pytest.raises(CatalogReadError, match="root_marker_invalid"):
        registered(catalog, root)
    assert (root / MARKER).read_bytes() == marker


def test_aliases_duplicate_markers_and_rebinding_are_rejected(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(CatalogReadError, match="root_path_unsafe"):
        register_binding(alias)
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / MARKER).write_bytes((root / MARKER).read_bytes())
    with pytest.raises(CatalogStateError, match="root_rebind_requires_review"):
        register_root(catalog, clone)
    (root / MARKER).unlink()
    with pytest.raises(CatalogReadError, match="root_marker_missing"):
        registered(catalog, root)
    assert not (root / MARKER).exists()
    assert CatalogStore(catalog).root(root_id)["binding_version"] == 1


def test_legacy_root_marker_is_preserved_without_creating_duplicate(catalog, tmp_path):
    from app.services.filesystem_catalog.binding import LEGACY_MARKER, verify_binding

    root = media(tmp_path)
    legacy_payload = json.dumps({"format": 1, "root_id": "11111111-1111-4111-8111-111111111111"}).encode() + b"\n"
    (root / LEGACY_MARKER).write_bytes(legacy_payload)
    first = register_root(catalog, root)
    assert first["id"] == "11111111-1111-4111-8111-111111111111"
    assert not (root / MARKER).exists()
    # Re-registering with initialize_marker=True must reuse the legacy marker, never mint a new UUID.
    second = register_root(catalog, root, initialize_marker=True, mount_confirmed=True)
    assert second["id"] == first["id"]
    assert second["marker_sha256"] == first["marker_sha256"]
    assert not (root / MARKER).exists()
    with RootReader(root) as reader:
        verify_binding(reader, first)


def test_btrfs_reboot_device_drift_preserves_binding_and_still_rejects_real_changes(catalog, tmp_path):
    from types import SimpleNamespace
    from app.services.filesystem_catalog.binding import inspect_binding, verify_binding

    root = media(tmp_path)
    first = register_root(catalog, root, initialize_marker=True, mount_confirmed=True)
    assert scan_root(catalog, first["id"], signing_key=KEY)["status"] == "published"
    with catalog_transaction(catalog):
        catalog.execute("UPDATE asset_root SET device = device + 1 WHERE id = ?", (first["id"],))
    shifted = CatalogStore(catalog).root(first["id"])
    assert shifted["device"] != first["device"]
    with RootReader(root) as reader:
        verify_binding(reader, shifted)
    assert register_root(catalog, root)["id"] == first["id"]
    rescanned = scan_root(catalog, first["id"], signing_key=KEY)
    assert rescanned["status"] == "published"
    assert CatalogStore(catalog).root(first["id"])["health"] == "healthy"

    # In-flight TOCTOU checks inside RootReader still detect mid-operation st_dev shifts.
    with RootReader(root) as reader:
        reader.initial = SimpleNamespace(st_dev=reader.initial.st_dev + 1, st_ino=reader.initial.st_ino)
        assert not reader.unchanged()
        with pytest.raises(CatalogReadError, match="root_changed"):
            inspect_binding(reader)

    # Real mount identity changes (inode) still fail closed.
    with catalog_transaction(catalog):
        catalog.execute("UPDATE asset_root SET inode = inode + 1 WHERE id = ?", (first["id"],))
    wrong_inode = CatalogStore(catalog).root(first["id"])
    with RootReader(root) as reader, pytest.raises(CatalogReadError, match="root_binding_changed"):
        verify_binding(reader, wrong_inode)
    with pytest.raises(CatalogStateError, match="root_rebind_requires_review"):
        register_root(catalog, root)
    failed = scan_root(catalog, first["id"], signing_key=KEY)
    assert failed["status"] == "rejected" and failed["reason"] == "root_binding_changed"


def test_committed_catalog_survives_restart_and_is_queryable_read_only(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = scan_root(catalog, root_id, signing_key=KEY)
    assert result["status"] == "published"
    assert {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    second = sqlite3.connect(f"file:{tmp_path / 'catalog.sqlite'}?mode=ro", uri=True)
    second.row_factory = sqlite3.Row
    second.execute("PRAGMA query_only = ON")
    query = CatalogQuery(second)
    with query.snapshot():
        status = query.root(root_id)
        assert status["health"] == "healthy" and status["inventory_state"] == "current"
        assert status["can_assert_missing"] is False and status["automation_enabled"] is False
        page = query.assets(root_id, kind="movie", tmdb_id=1)
        assert page["total"] == 1
        assert query.assets(root_id, season=0)["total"] == 0
    assert not second.in_transaction
    second.close()
    assert catalog.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not catalog.execute("PRAGMA foreign_key_check").fetchall()


def test_staging_does_not_publish_and_repeats_do_not_duplicate_versions(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    inventory = FilesystemScanner(root, signing_key=KEY).scan()
    query, store = CatalogQuery(catalog), CatalogStore(catalog)
    first = publish(catalog, root_id, inventory)
    original = query.assets(root_id)["items"][0]
    with catalog_transaction(catalog):
        second = store.begin(root_id, now=TIME + timedelta(minutes=1))
        store.stage(second, inventory, now=TIME + timedelta(minutes=1))
    assert query.root(root_id)["published_scan_id"] == first
    assert query.root(root_id)["inventory_state"] == "unknown"
    with catalog_transaction(catalog):
        assert store.publish(second, now=TIME + timedelta(minutes=1))
        assert store.publish(second, now=TIME + timedelta(minutes=1))
    assert query.assets(root_id)["items"][0]["id"] == original["id"]
    assert len(query.versions(original["id"])) == 1
    assert len(query.scans(root_id, limit=1)) == 1


def test_equal_size_and_mtime_replacement_has_independent_auditable_version(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    scan_root(catalog, root_id, signing_key=KEY)
    query = CatalogQuery(catalog)
    original = query.assets(root_id)["items"][0]
    path = next(root.rglob("*.strm"))
    info = path.stat()
    path.write_text(content("pick2"))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    scan_root(catalog, root_id, signing_key=KEY)
    current = query.assets(root_id)["items"][0]
    assert current["id"] == original["id"] and current["version_id"] != original["version_id"]
    assert current["observation"]["size"] == original["observation"]["size"]
    assert current["observation"]["mtime_ns"] == original["observation"]["mtime_ns"]
    assert len(query.versions(current["id"])) == 2


def test_stat_only_change_updates_observation_without_inventing_content_version(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    scan_root(catalog, root_id, signing_key=KEY)
    query = CatalogQuery(catalog)
    original = query.assets(root_id)["items"][0]
    path = next(root.rglob("*.strm"))
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    scan_root(catalog, root_id, signing_key=KEY)
    current = query.assets(root_id)["items"][0]
    assert current["version_id"] == original["version_id"]
    assert current["observation"]["mtime_ns"] == info.st_mtime_ns + 1_000_000_000
    assert len(query.versions(current["id"])) == 1


def test_metadata_conflict_is_quarantined_even_when_enumeration_completes(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    scan_root(catalog, root_id, signing_key=KEY)
    path = next(root.rglob("movie.nfo"))
    (path.parent / "tvshow.nfo").write_text("<tvshow><tmdbid>1</tmdbid></tvshow>")
    result = scan_root(catalog, root_id, signing_key=KEY)
    query = CatalogQuery(catalog)
    status = query.root(root_id)
    assert result["status"] == "published" and status["health"] == "healthy"
    assert status["inventory_state"] == "unknown" and status["quarantined_count"] == 1
    asset = query.assets(root_id)["items"][0]
    assert asset["observation"]["identity"] is None
    assert len(query.versions(asset["id"])) == 2
    assert query.issues(result["id"])["items"][0]["reason"] == "identity_conflict"
    report = json.dumps({"assets": query.assets(root_id), "issues": query.issues(result["id"])})
    assert "sig=" not in report and KEY.decode() not in report and "<tvshow>" not in report


@pytest.mark.parametrize("failure", ["missing_marker", "empty_replacement", "incomplete", "exception"])
def test_failed_scans_retain_last_published_inventory(catalog, tmp_path, monkeypatch, failure):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    first = scan_root(catalog, root_id, signing_key=KEY)
    scan = FilesystemScanner(root, signing_key=KEY).scan()
    if failure == "missing_marker":
        (root / MARKER).unlink()
    elif failure == "empty_replacement":
        root.rename(root.with_name("old-media"))
        root.mkdir()
    elif failure == "incomplete":
        scan = replace(scan, assets=[], complete=False, issues=[{"path": ".", "reason": "entry_unavailable"}])
        monkeypatch.setattr(FilesystemScanner, "scan", lambda self: scan)
    else:
        def fail(_self):
            raise RuntimeError("simulated interruption")
        monkeypatch.setattr(FilesystemScanner, "scan", fail)
    if failure == "exception":
        with pytest.raises(RuntimeError, match="simulated interruption"):
            scan_root(catalog, root_id, signing_key=KEY)
    else:
        assert scan_root(catalog, root_id, signing_key=KEY)["status"] != "published"
    status = CatalogQuery(catalog).root(root_id)
    assert status["published_scan_id"] == first["id"]
    assert status["inventory_state"] == "unknown" and status["counts"]["present"] == 1
    if failure in {"missing_marker", "empty_replacement"}:
        assert not (root / MARKER).exists()


def test_publication_rolls_back_all_rows_on_database_failure(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    first = scan_root(catalog, root_id, signing_key=KEY)
    path = next(root.rglob("*.strm"))
    path.write_text(content("pick2"))
    with catalog_transaction(catalog):
        catalog.execute("CREATE TRIGGER fail_version BEFORE INSERT ON asset_version BEGIN SELECT RAISE(ABORT, 'simulated database failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        scan_root(catalog, root_id, signing_key=KEY)
    query = CatalogQuery(catalog)
    assert query.root(root_id)["published_scan_id"] == first["id"]
    assert catalog.execute("SELECT COUNT(*) FROM asset_version").fetchone()[0] == 1
    assert query.scans(root_id)[0]["reason"] == "scan_interrupted"
    assert query.scans(root_id)[0]["strm_count"] == 1
    assert catalog.execute("SELECT COUNT(*) FROM asset_scan_observation").fetchone()[0] == 2


def test_namespace_change_after_enumeration_cannot_publish_missing_files(catalog, tmp_path, monkeypatch):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    first = scan_root(catalog, root_id, signing_key=KEY)
    read = RootReader.read
    changed = False

    def add_after_read(self, ref, limit):
        nonlocal changed
        result = read(self, ref, limit)
        if ref.endswith(".strm") and not changed:
            changed = True
            # The new file is absent from this scan's already-enumerated paths.
            (root / "new.strm").write_text(content())
        return result

    monkeypatch.setattr(RootReader, "read", add_after_read)
    failed = scan_root(catalog, root_id, signing_key=KEY)
    query = CatalogQuery(catalog)
    assert failed["status"] == "incomplete"
    assert query.root(root_id)["published_scan_id"] == first["id"]
    assert any(item["reason"] == "directory_changed_during_scan"
               for item in query.issues(failed["id"])["items"])


@pytest.mark.parametrize("crash_stage", ["running", "staged"])
def test_two_connections_coalesce_and_expired_worker_cannot_overwrite_newer_scan(catalog, tmp_path, crash_stage):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    store = CatalogStore(catalog)
    second = connect(tmp_path / "catalog.sqlite")
    other = CatalogStore(second)
    with catalog_transaction(catalog):
        expired = store.begin(root_id, now=TIME)
        if crash_stage == "staged":
            store.stage(expired, FilesystemScanner(root, signing_key=KEY).scan(), now=TIME)
    with pytest.raises(CatalogStateError, match="scan_already_running"), catalog_transaction(second):
        other.begin(root_id, now=TIME + timedelta(seconds=1))
    with catalog_transaction(second):
        current = other.begin(root_id, now=TIME + timedelta(minutes=11))
    inventory = FilesystemScanner(root, signing_key=KEY).scan()
    with catalog_transaction(second):
        other.stage(current, inventory, now=TIME + timedelta(minutes=11))
        assert other.publish(current, now=TIME + timedelta(minutes=11))
    with catalog_transaction(catalog):
        store.fail(expired, "late_worker")
        assert not store.publish(expired)
    assert store.scan(expired)["status"] == "abandoned"
    assert CatalogQuery(catalog).root(root_id)["health"] == "healthy"
    with pytest.raises(CatalogStateError, match="scan_not_running"), catalog_transaction(catalog):
        store.stage(expired, inventory)
    second.close()


def test_scan_heartbeat_publishes_after_original_lease_window(catalog, tmp_path, monkeypatch):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    inventory = FilesystemScanner(root, signing_key=KEY).scan()
    current = TIME

    def clock():
        return current

    def slow_scan(_self):
        nonlocal current
        for _ in range(4):
            current += timedelta(seconds=200)
            expected = current + timedelta(seconds=600)
            deadline = time.monotonic() + 2
            while datetime.fromisoformat(
                catalog.execute(
                    "SELECT lease_until FROM asset_scan WHERE root_id = ?", (root_id,)
                ).fetchone()[0]
            ) < expected:
                if time.monotonic() >= deadline:
                    raise AssertionError("heartbeat did not persist the renewed lease")
                time.sleep(0.005)
        return inventory

    monkeypatch.setattr(FilesystemScanner, "scan", slow_scan)
    scan = scan_root(
        catalog, root_id, signing_key=KEY, clock=clock,
        lease_seconds=600, heartbeat_interval_seconds=0.005,
    )
    assert current == TIME + timedelta(seconds=800)
    assert scan["status"] == "published"
    assert datetime.fromisoformat(scan["lease_until"]) > current


@pytest.mark.parametrize("generation_change", ["new_owner", "binding", "sequence"])
def test_lease_renewal_never_revives_or_crosses_a_generation(catalog, tmp_path, generation_change):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    store = CatalogStore(catalog)
    with catalog_transaction(catalog):
        old = store.begin(root_id, now=TIME)
    if generation_change == "new_owner":
        with catalog_transaction(catalog):
            current = store.begin(root_id, now=TIME + timedelta(seconds=601))
            assert not store.renew(old, now=TIME + timedelta(seconds=602))
            assert store.renew(current, now=TIME + timedelta(seconds=602))
        assert store.scan(old)["status"] == "abandoned"
        return
    with catalog_transaction(catalog):
        column = "binding_version" if generation_change == "binding" else "change_seq"
        catalog.execute(f"UPDATE asset_root SET {column} = {column} + 1 WHERE id = ?", (root_id,))
        assert not store.renew(old, now=TIME + timedelta(seconds=1))
    assert store.scan(old)["lease_until"] == (TIME + timedelta(seconds=600)).isoformat()


def test_scan_evidence_pruning_is_bounded_and_preserves_references(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    inventory = FilesystemScanner(root, signing_key=KEY).scan()
    scans = [publish(catalog, root_id, inventory, TIME)]
    scans.append(publish(catalog, root_id, inventory, TIME + timedelta(minutes=1)))
    store = CatalogStore(catalog)
    with catalog_transaction(catalog):
        failed = store.begin(root_id, now=TIME + timedelta(minutes=2))
        store.stage(
            failed,
            replace(inventory, complete=False, issues=[{"path": inventory.assets[0].path,
                                                         "reason": "entry_unavailable"}]),
            now=TIME + timedelta(minutes=2),
        )
    scans.append(failed)
    path = next(root.rglob("*.strm"))
    path.write_text(content("pick2"))
    changed = FilesystemScanner(root, signing_key=KEY).scan()
    for minute in range(3, 13):
        scans.append(publish(catalog, root_id, changed, TIME + timedelta(minutes=minute)))
    adoption_scan = scans[1]
    with catalog_transaction(catalog):
        catalog.execute("""CREATE TABLE local_adoption_receipt (
            scan_id TEXT NOT NULL REFERENCES asset_scan(id), path TEXT NOT NULL
        )""")
        catalog.execute(
            "INSERT INTO local_adoption_receipt VALUES (?, ?)",
            (adoption_scan, inventory.assets[0].path),
        )
        asset_id = catalog.execute("SELECT id FROM media_asset").fetchone()[0]
        media_reference_scan = scans[4]
        catalog.execute(
            "UPDATE media_asset SET first_seen_scan_id = ? WHERE id = ?",
            (media_reference_scan, asset_id),
        )
        active = store.begin(root_id, now=TIME + timedelta(minutes=13))
        observation_json = catalog.execute(
            "SELECT observation_json FROM asset_scan_observation WHERE scan_id = ?",
            (scans[0],),
        ).fetchone()[0]
        catalog.execute(
            "INSERT INTO asset_scan_observation VALUES (?, ?, ?)",
            (active, inventory.assets[0].path, observation_json),
        )
        catalog.execute(
            "UPDATE asset_scan SET started_at = ? WHERE id = ?",
            ((TIME - timedelta(days=1)).isoformat(), active),
        )

    query = CatalogQuery(catalog)
    before = query.assets(root_id)
    first_batch = None
    batches = 0
    while True:
        with catalog_transaction(catalog):
            deleted = store.prune_scan_evidence(limit=2, recent_scans=3)
        if first_batch is None:
            first_batch = deleted
        if not any(deleted.values()):
            break
        batches += 1
    assert first_batch and first_batch["observations"] == 2
    assert batches >= 2
    assert query.assets(root_id) == before
    retained = {
        row[0] for row in catalog.execute("SELECT scan_id FROM asset_scan_observation")
    }
    version_scans = {row[0] for row in catalog.execute("SELECT scan_id FROM asset_version")}
    assert version_scans <= retained
    assert {scans[0], adoption_scan, media_reference_scan, scans[-1], active} <= retained
    assert len(retained) <= 8
    assert failed not in retained
    assert catalog.execute(
        "SELECT status FROM asset_scan WHERE id = ?", (failed,)
    ).fetchone()[0] == "incomplete"
    assert catalog.execute(
        "SELECT COUNT(*) FROM asset_scan_issue WHERE scan_id = ?", (failed,)
    ).fetchone()[0] == 0
    assert catalog.execute("SELECT COUNT(*) FROM asset_scan").fetchone()[0] == len(scans) + 1
    assert not catalog.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("race", ["change_sequence", "binding_version", "lease"])
def test_stale_generation_never_overwrites_newer_local_state(catalog, tmp_path, race):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    inventory = FilesystemScanner(root, signing_key=KEY).scan()
    first = publish(catalog, root_id, inventory)
    store = CatalogStore(catalog)
    with catalog_transaction(catalog):
        stale = store.begin(root_id, now=TIME + timedelta(minutes=1))
        store.stage(stale, replace(inventory, assets=[]), now=TIME + timedelta(minutes=1))
    second = connect(tmp_path / "catalog.sqlite")
    with catalog_transaction(second):
        if race == "change_sequence":
            assert CatalogStore(second).invalidate(root_id) == 1
            assert CatalogStore(second).invalidate(root_id) == 2
        elif race == "binding_version":
            second.execute("UPDATE asset_root SET binding_version = binding_version + 1 WHERE id = ?", (root_id,))
    with catalog_transaction(catalog):
        assert not store.publish(stale, now=TIME + timedelta(minutes=12 if race == "lease" else 2))
    assert CatalogQuery(catalog).root(root_id)["published_scan_id"] == first
    assert CatalogQuery(catalog).root(root_id)["counts"] == {"present": 1}
    second.close()


def test_missing_requires_two_healthy_scans_thirty_minutes_and_reappearance_restores(catalog, tmp_path):
    root = media(tmp_path, count=20)
    root_id = registered(catalog, root)
    inventory = FilesystemScanner(root, signing_key=KEY).scan()
    publish(catalog, root_id, inventory)
    reduced = replace(inventory, assets=inventory.assets[1:])
    query = CatalogQuery(catalog)
    publish(catalog, root_id, reduced, TIME + timedelta(minutes=1))
    assert query.root(root_id)["counts"] == {"present": 19, "missing_candidate": 1}
    publish(catalog, root_id, replace(reduced, complete=False), TIME + timedelta(minutes=20))
    missing = query.assets(root_id)["items"][0]
    assert missing["missing_count"] == 1
    publish(catalog, root_id, reduced, TIME + timedelta(minutes=21))
    assert query.root(root_id)["counts"].get("missing_confirmed", 0) == 0
    publish(catalog, root_id, reduced, TIME + timedelta(minutes=31))
    assert query.root(root_id)["counts"]["missing_confirmed"] == 1
    publish(catalog, root_id, inventory, TIME + timedelta(minutes=32))
    restored = query.assets(root_id)["items"][0]
    assert restored["id"] == missing["id"] and restored["missing_count"] == 0
    assert restored["missing_since"] is None and restored["state"] == "present"
    assert query.root(root_id, now=TIME + timedelta(minutes=63))["inventory_state"] == "stale"


@pytest.mark.parametrize(("total", "disappeared", "review"), [(20, 3, True), (20, 2, False), (2000, 101, True)])
def test_mass_disappearance_holds_entire_generation_for_review(catalog, tmp_path, total, disappeared, review):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    inventory = FilesystemScanner(root, signing_key=KEY).scan()
    assets = [AssetObservation(f"{i:05}.strm", hashlib.sha256(str(i).encode()).hexdigest(), 100, 1,
                              "verified", "managed", MediaIdentity("movie", i + 1), "receipt")
              for i in range(total)]
    inventory = replace(inventory, assets=assets)
    first = publish(catalog, root_id, inventory)
    second = publish(catalog, root_id, replace(inventory, assets=assets[disappeared:]), TIME + timedelta(minutes=1))
    status = CatalogQuery(catalog).root(root_id)
    assert status["health"] == ("needs_review" if review else "healthy")
    assert status["published_scan_id"] == (first if review else second)
    if review:
        assert status["counts"] == {"present": total}
        assert CatalogStore(catalog).scan(second)["reason"] == "mass_disappearance"


def test_store_never_commits_a_callers_transaction(catalog, tmp_path):
    root = media(tmp_path)
    binding = register_binding(root, initialize_marker=True, mount_confirmed=True)
    store = CatalogStore(catalog)
    with pytest.raises(RuntimeError, match="catalog_transaction_required"):
        store.register(binding)
    catalog.execute("BEGIN")
    store.register(binding)
    assert catalog.in_transaction
    with pytest.raises(RuntimeError, match="catalog_requires_dedicated_connection"), catalog_transaction(catalog):
        pass
    catalog.rollback()
    assert CatalogQuery(catalog).roots() == []






def test_asset_api_is_authenticated_read_only_paginated_and_request_scoped(tmp_path, monkeypatch):
    import app.main as main
    from fastapi.testclient import TestClient
    from app.db import Database

    root = media(tmp_path)
    Database.initialize()
    conn = Database.connect()
    root_id = registered(conn, root)
    scan = scan_root(conn, root_id, signing_key=KEY)
    asset_id = CatalogQuery(conn).assets(root_id)["items"][0]["id"]
    conn.close()
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())
    async def no_redirect_server():
        return None
    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    with TestClient(main.app) as client:
        assert client.get("/api/v1/assets/roots").status_code == 401
        assert client.post("/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"}).status_code == 200
        assert client.get(f"/api/v1/assets/roots/{root_id}").json()["automationEnabled"] is False
        response = client.get(f"/api/v1/assets/roots/{root_id}/assets?limit=1&tmdb_id=1")
        assert response.status_code == 200 and response.json()["total"] == 1
        assert response.json()["root"]["canAssertMissing"] is False
        assert client.get(f"/api/v1/assets/roots/{root_id}/assets?limit=201").status_code == 422
        assert client.get(f"/api/v1/assets/roots/{root_id}/assets?offset=-1").status_code == 422
        assert client.get(f"/api/v1/assets/roots/{root_id}/scans").json()[0]["id"] == scan["id"]
        assert client.get(f"/api/v1/assets/scans/{scan['id']}/issues").json()["items"] == []
        assert len(client.get(f"/api/v1/assets/{asset_id}/versions").json()) == 1
        assert client.get("/api/v1/assets/roots/not-found").status_code == 404
        assert "sig=" not in response.text and KEY.decode() not in response.text
        assert client.get("/api/v1/assets/roots").status_code == 200


def test_quarantine_index_tracks_current_versions_and_rolls_back_atomically(catalog, tmp_path):
    root = media(tmp_path)
    root_id = registered(catalog, root)
    publish(catalog, root_id, FilesystemScanner(root, signing_key=KEY).scan())
    asset = catalog.execute('SELECT * FROM media_asset').fetchone()
    version = dict(catalog.execute('SELECT * FROM asset_version WHERE id=?', (asset['current_version_id'],)).fetchone())
    query = CatalogQuery(catalog)
    assert query.root(root_id, now=TIME)['quarantined_count'] == 0
    changed = {**json.loads(version['observation_json']), 'status': 'foreign'}
    with catalog:
        catalog.execute('INSERT INTO asset_version VALUES (?,?,?,?,?,?)', ('foreign-version',asset['id'],'foreign-fingerprint',json.dumps(changed),version['scan_id'],version['created_at']))
    # Historical evidence alone never quarantines the current good version.
    assert query.root(root_id, now=TIME)['quarantined_count'] == 0
    with catalog:
        catalog.execute('UPDATE media_asset SET current_version_id=? WHERE id=?', ('foreign-version',asset['id']))
    assert query.root(root_id, now=TIME)['quarantined_count'] == 1
    catalog.execute('BEGIN')
    catalog.execute('UPDATE asset_version SET observation_json=? WHERE id=?', (version['observation_json'],'foreign-version'))
    assert query.root(root_id, now=TIME)['quarantined_count'] == 0
    catalog.rollback()
    assert query.root(root_id, now=TIME)['quarantined_count'] == 1
    with catalog:
        catalog.execute("UPDATE asset_version SET observation_json='broken-json' WHERE id='foreign-version'")
    result = query.root(root_id, now=TIME)
    assert result['quarantined_count'] == 1 and result['inventory_state'] == 'unknown'


def test_quarantine_index_preserves_valid_json_projection(catalog, tmp_path):
    root = media(tmp_path, count=6)
    root_id = registered(catalog, root)
    publish(catalog, root_id, FilesystemScanner(root, signing_key=KEY).scan())
    observations = [
        {'status':'verified','identity':{'kind':'movie','tmdbId':1}},
        {'status':'foreign','identity':{'kind':'movie','tmdbId':2}},
        {'status':'unknown','identity':None},
        {'identity':{'kind':'movie','tmdbId':4}},
        {'status':'verified'},
        {},
    ]
    with catalog:
        for version, observation in zip(catalog.execute('SELECT id FROM asset_version ORDER BY id').fetchall(), observations, strict=True):
            catalog.execute('UPDATE asset_version SET observation_json=? WHERE id=?', (json.dumps(observation),version['id']))
    expected = catalog.execute("""SELECT COUNT(*) FROM media_asset a JOIN asset_version v ON v.id=a.current_version_id
        WHERE a.root_id=? AND a.state='present' AND (json_extract(v.observation_json,'$.status')!='verified'
        OR json_extract(v.observation_json,'$.identity') IS NULL)""", (root_id,)).fetchone()[0]
    assert CatalogQuery(catalog).root(root_id, now=TIME)['quarantined_count'] == expected
