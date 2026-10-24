import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.application.asset_inventory import register_root, scan_root
from app.application.video_size_maintenance_view import video_size_maintenance_summary
from app.config import AppPaths
from app.contracts.strm import redirect_signature
from app.db import CloudDriveRepo, Database
from app.job_center.video_size_jobs import credential_digest


KEY = b"video-size-view-test-key-32-bytes"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "view.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    Database.run_migrations(conn)
    root = tmp_path / "media"
    folder = root / "Movie {tmdb-1}"
    folder.mkdir(parents=True)
    signature = redirect_signature("/Media/a.mkv", "pick1", "drive1", KEY)
    raw = f"http://nas/redirect?path=/Media/a.mkv&pickcode=pick1&driveId=drive1&sig={signature}".encode()
    (folder / "a.strm").write_bytes(raw)
    CloudDriveRepo(conn).add({"id": "drive1", "name": "fixture", "kind": "pan115", "configs": {"cookie": "secret"}})
    root_id = register_root(conn, root, initialize_marker=True, mount_confirmed=True)["id"]
    scan_root(conn, root_id, signing_key=KEY)
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path / "data")
    yield conn, root, root_id
    conn.close()


def write_active(conn, root, root_id, *, observed, expires, account_context=None):
    row = conn.execute(
        """SELECT COALESCE(o.observation_json, v.observation_json) AS observation_json
           FROM media_asset a JOIN asset_version v ON v.id=a.current_version_id
           LEFT JOIN asset_scan_observation o ON o.scan_id=a.last_seen_scan_id AND o.path=a.path
           WHERE a.root_id=? AND a.state='present'""",
        (root_id,),
    ).fetchone()
    observation = json.loads(row["observation_json"])
    drive = CloudDriveRepo(conn).fetch_all()[0]
    report = {
        "schema": 1,
        "root": str(root.absolute()),
        "root_id": root_id,
        "binding_version": conn.execute("SELECT binding_version FROM asset_root WHERE id=?", (root_id,)).fetchone()[0],
        "job_id": str(uuid.uuid4()),
        "account_context": account_context if account_context is not None else {"drive1": credential_digest(drive)},
        "observed_at": observed.isoformat(),
        "expires_at": expires.isoformat(),
        "scope": "full",
        "complete": True,
        "entries": [{
            "ref": observation["path"], "strm_sha256": observation["sha256"],
            "cloud_identity_digest": hashlib.sha256(b"drive1\x00pick1").hexdigest(),
            "strm_size_bytes": observation["size"], "video_size_bytes": 123_456_789,
            "mtime": observation["mtime_ns"] // 1_000_000_000,
        }],
        "issues": [],
    }
    target = AppPaths.ROOT / "video-size-evidence" / "active.json"
    target.parent.mkdir(parents=True)
    from size_publication_fixture import publish
    publish(target, report)
    return target


def test_published_evidence_keeps_its_own_expiry_and_identity_conflicts_do_not_block_coverage(setup):
    conn, root, root_id = setup
    now = datetime.now(timezone.utc)
    write_active(conn, root, root_id, observed=now - timedelta(hours=1), expires=now + timedelta(days=1))
    # Size coverage is a file-version fact; an identity review must not hide it.
    conn.execute("UPDATE asset_version SET observation_json=json_set(observation_json, '$.identity', NULL, '$.status', 'unidentified')")
    conn.execute("UPDATE asset_scan_observation SET observation_json=json_set(observation_json, '$.identity', NULL, '$.status', 'unidentified')")
    conn.commit()

    summary = video_size_maintenance_summary(conn, root_id, now=now)

    assert summary["state"] == "expiring"
    assert summary["coverage_count"] == summary["strm_count"] == 1
    assert summary["pending_count"] == 0
    assert datetime.fromisoformat(summary["earliest_expires_at"]) < now + timedelta(days=2)


def test_missing_and_dangling_active_evidence_are_distinct(setup):
    conn, root, root_id = setup
    now = datetime.now(timezone.utc)
    assert video_size_maintenance_summary(conn, root_id, now=now)["state"] == "not_configured"

    target = AppPaths.ROOT / "video-size-evidence" / "active.json"
    target.parent.mkdir(parents=True)
    target.symlink_to(target.parent / "missing.json")
    summary = video_size_maintenance_summary(conn, root_id, now=now)
    assert summary["state"] == "failed"
    assert summary["last_error"] == "大小证据不可用，请重新核验"


def test_verified_draft_without_an_active_pointer_is_pending_publication(setup):
    conn, _root, root_id = setup
    now = datetime.now(timezone.utc)
    generation = str(uuid.uuid4())
    conn.execute(
        """INSERT INTO video_size_publication
           (generation, root_id, job_id, state, bundle_sha256, pointer_sha256,
            observed_at, expires_at, scope_count, created_at)
           VALUES (?, ?, ?, 'verified', ?, ?, ?, ?, 1, ?)""",
        (generation, root_id, str(uuid.uuid4()), "a" * 64, "b" * 64,
         (now - timedelta(hours=1)).isoformat(), (now + timedelta(days=20)).isoformat(), now.isoformat()),
    )
    conn.commit()
    summary = video_size_maintenance_summary(conn, root_id, now=now)
    assert summary["state"] == "pending"
    assert summary["publication"] == {"generation": generation, "state": "verified", "relay_confirmed_at": None}


def test_expired_evidence_wins_over_pending_coverage(setup):
    conn, root, root_id = setup
    now = datetime.now(timezone.utc)
    write_active(conn, root, root_id, observed=now - timedelta(days=8), expires=now - timedelta(seconds=1))
    summary = video_size_maintenance_summary(conn, root_id, now=now)
    assert summary["state"] == "expired"
    assert summary["coverage_count"] == 0
    assert summary["pending_count"] == 1


def test_stale_or_unhealthy_catalog_cannot_report_valid(setup):
    conn, root, root_id = setup
    now = datetime.now(timezone.utc)
    write_active(conn, root, root_id, observed=now - timedelta(hours=1), expires=now + timedelta(days=20))
    conn.execute("UPDATE asset_root SET health='needs_review' WHERE id=?", (root_id,))
    conn.commit()
    assert video_size_maintenance_summary(conn, root_id, now=now)["state"] == "pending"


def test_unrelated_source_account_context_fails_closed(setup):
    conn, root, root_id = setup
    now = datetime.now(timezone.utc)
    write_active(conn, root, root_id, observed=now - timedelta(hours=1), expires=now + timedelta(days=20), account_context={"other": "a" * 64})
    summary = video_size_maintenance_summary(conn, root_id, now=now)
    assert summary["state"] == "failed"
    assert summary["last_error"] == "账号或目录已变化，请核对后恢复"
