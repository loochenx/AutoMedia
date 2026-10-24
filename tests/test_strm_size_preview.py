"""Account, signature and historical-provenance boundaries of size previews."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from app.contracts.strm import redirect_signature
from tools.strm_size_preview import positive_size, preview


KEY = b"size-preview-test-key-32-bytes!!!"
PC = "privatepickcode1"
SCRIPT = Path(__file__).resolve().parents[1] / "tools/strm_size_preview.py"


@pytest.fixture
def sample(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    folder = root / "Movie {tmdb-1}"
    folder.mkdir()
    sig = redirect_signature("/Media/video.mkv", PC, "drive-a", KEY)
    raw = f"http://nas:11580/redirect?path=/Media/video.mkv&pickcode={PC}&driveId=drive-a&sig={sig}"
    target = folder / "video.strm"
    target.write_text(raw)
    key = tmp_path / "key"
    key.write_bytes(KEY)
    db = tmp_path / "history.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE transfer_job(id,drive_id,discovered_files_json,provider_file_refs_json,last_checked_at)")
    conn.execute("CREATE TABLE temp_import_file(run_id,file_id,status,source_json,result_json)")
    conn.commit()
    yield root, db, conn, target, key
    conn.close()


def transfer(conn, *, drive="drive-a", size=45143006536, fid="file-1", second=None):
    row = {"id": fid, "pickcode": PC, "size": size, "name": "video.mkv", "path": "/Temp/video.mkv"}
    conn.execute("INSERT INTO transfer_job VALUES (?,?,?,?,?)",
                 ("job-" + str(conn.total_changes), drive, json.dumps([row]), json.dumps(second or []), "2026-10-16T00:00:00Z"))
    conn.commit()


def imported(conn, *, pc=PC, path="/Media/video.mkv", status="moved", size=123456):
    source = {"id": "import-1", "pickcode": PC, "size": size}
    result = {"actualPickcode": pc, "actualPath": path}
    conn.execute("INSERT INTO temp_import_file VALUES (?,?,?,?,?)",
                 ("run-1", "import-1", status, json.dumps(source), json.dumps(result)))
    conn.commit()


def test_bound_history_uses_drive_and_pickcode_without_exposing_playback_secrets(sample):
    root, db, conn, target, _ = sample
    transfer(conn)
    before = (target.read_bytes(), db.read_bytes())
    result = preview(root, db, KEY)
    asset = result["assets"][0]
    assert asset["status"] == "bound_cached" and asset["cached_size_bytes"] == 45143006536
    assert asset["strm_sha256"] == hashlib.sha256(before[0]).hexdigest()
    assert asset["live_verification_required"] and not result["summary"]["can_apply"]
    assert result["summary"]["cloud_reads"] == result["summary"]["cloud_writes"] == 0
    assert PC not in json.dumps(result) and "/redirect?" not in json.dumps(result)
    assert (target.read_bytes(), db.read_bytes()) == before


def test_other_account_and_same_filename_cannot_supply_a_size(sample):
    root, db, conn, _, _ = sample
    transfer(conn, drive="another-drive")
    assert preview(root, db, KEY)["assets"][0]["status"] == "no_record"


def test_import_with_no_frozen_account_is_only_an_unbound_hint(sample):
    root, db, conn, _, _ = sample
    imported(conn)
    row = preview(root, db, KEY)["assets"][0]
    assert row["status"] == "unbound_hint" and row["live_verification_required"]
    assert row["provenance"][0]["account_binding"] == "missing"


@pytest.mark.parametrize("kwargs", [{"pc": "differentpickcode"}, {"path": "/Elsewhere/video.mkv"}, {"status": "discovered"}])
def test_import_copy_move_or_unfinished_hint_does_not_match_by_filename(sample, kwargs):
    root, db, conn, _, _ = sample
    imported(conn, **kwargs)
    assert preview(root, db, KEY)["assets"][0]["status"] == "no_record"


@pytest.mark.parametrize("size,fid", [(99, "file-1"), (45143006536, "file-2")])
def test_disagreeing_size_or_file_identity_is_not_silently_selected(sample, size, fid):
    root, db, conn, _, _ = sample
    transfer(conn)
    transfer(conn, size=size, fid=fid)
    assert preview(root, db, KEY)["assets"][0]["status"] == "cached_conflict"


def test_unsigned_foreign_and_symlink_inputs_are_not_size_candidates(sample, tmp_path):
    root, db, _, target, _ = sample
    target.write_text(target.read_text().replace("drive-a", "forged-drive"))
    outside = tmp_path / "private.strm"
    outside.write_text("PRIVATE-OUTSIDE")
    (root / "outside.strm").symlink_to(outside)
    report = preview(root, db, KEY)
    assert report["assets"][0]["status"] == "invalid"
    assert not report["summary"]["complete"]
    assert "PRIVATE-OUTSIDE" not in json.dumps(report)


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "1.5", "1e9", None, 1 << 63, str(1 << 63)])
def test_zero_unknown_or_approximate_values_are_not_real_video_sizes(value):
    assert positive_size(value) is None


def run_cli(root, db, key, *args):
    return subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), "--database", str(db),
                           "--signing-key-file", str(key), *map(str, args)],
                          capture_output=True, text=True, timeout=15)


def test_cli_creates_private_report_and_refuses_overwrite_or_media_output(sample, tmp_path):
    root, db, conn, _, key = sample
    transfer(conn)
    report = tmp_path / "reports" / "size.json"
    result = run_cli(root, db, key, "--output", report)
    assert result.returncode == 0
    assert os.stat(report).st_mode & 0o077 == 0
    assert os.stat(report.parent).st_mode & 0o077 == 0
    before = report.read_bytes()
    assert run_cli(root, db, key, "--output", report).returncode == 2
    assert report.read_bytes() == before
    forbidden = root / "report.json"
    assert run_cli(root, db, key, "--output", forbidden).returncode == 2 and not forbidden.exists()
    assert run_cli(root, db, key, "--output", db).returncode == 2


def test_missing_database_is_not_created_and_runtime_is_not_imported(sample, tmp_path):
    root, _, _, _, key = sample
    missing = tmp_path / "absent.sqlite"
    result = run_cli(root, missing, key)
    assert result.returncode == 2 and not missing.exists()
    code = ("import runpy,sys; runpy.run_path(" + repr(str(SCRIPT)) + "); "
            "assert not any(n in sys.modules for n in ['app.config','app.main','app.runtime','httpx'])")
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, timeout=15)
