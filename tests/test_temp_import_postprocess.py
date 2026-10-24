import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

# Load the package re-exports before this leaf module; JobCenter imports the
# same service while constructing its handler registry.
import app.job_center  # noqa: F401
from app.services.temp_import_run import TempImportRun
from app.services.tmdb import TMDBCandidate
from test_job_center import _TempDrive, _cleanup_center, _cloud, _complete_import_scan, database


def _service(conn):
    service = object.__new__(TempImportRun)
    service.conn = conn
    service.dependencies = SimpleNamespace(execution=SimpleNamespace(conn=conn))
    return service


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE temp_import_group (
            run_id TEXT, group_id TEXT, status TEXT, reason TEXT, metadata_json TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE temp_import_file (
            run_id TEXT, file_id TEXT, status TEXT, error TEXT, result_json TEXT
        )"""
    )
    conn.execute("CREATE TABLE job_run (id TEXT, state TEXT, metadata_json TEXT)")
    return conn


def test_postprocess_failure_marks_completed_group_failed_with_reason():
    conn = _conn()
    conn.execute("INSERT INTO temp_import_group VALUES ('run', 'group', 'queued', NULL, '{}')")
    conn.execute("INSERT INTO temp_import_file VALUES ('run', 'file', 'ready', NULL, '{}')")

    _service(conn).mirror_apply(
        {
            "runId": "run",
            "groups": [{"groupId": "group"}],
            "files": [{"groupId": "group", "fileId": "file", "status": "moved", "strmDone": True}],
            "postprocess": {"group": "failed"},
            "postprocessErrors": {"group": "抓取 NFO 失败"},
        },
        "apply",
    )

    result = conn.execute("SELECT status, reason FROM temp_import_group").fetchone()
    assert dict(result) == {"status": "failed", "reason": "元数据整理失败：抓取 NFO 失败"}


def test_read_repair_exposes_historical_postprocess_failure():
    conn = _conn()
    conn.execute(
        "INSERT INTO temp_import_group VALUES (?, ?, ?, ?, ?)",
        ("run", "group", "imported", None, json.dumps({"jobId": "apply"})),
    )
    conn.execute(
        "INSERT INTO job_run VALUES (?, ?, ?)",
        ("apply", "failed", json.dumps({
            "postprocess": {"group": "failed"},
            "postprocessErrors": {"group": "历史 NFO 抓取失败"},
        })),
    )

    _service(conn)._repair_postprocess_failures("run")

    result = conn.execute("SELECT status, reason FROM temp_import_group").fetchone()
    assert dict(result) == {"status": "failed", "reason": "元数据整理失败：历史 NFO 抓取失败"}


def test_read_repair_joins_outer_transaction_without_committing_it():
    conn = _conn()
    conn.execute(
        "INSERT INTO temp_import_group VALUES (?, ?, ?, ?, ?)",
        ("run", "group", "imported", None, json.dumps({"jobId": "apply"})),
    )
    conn.execute(
        "INSERT INTO job_run VALUES (?, ?, ?)",
        ("apply", "failed", json.dumps({"postprocess": {"group": "failed"}})),
    )
    conn.commit()

    conn.execute("BEGIN")
    _service(conn)._repair_postprocess_failures("run")
    assert conn.execute("SELECT status FROM temp_import_group").fetchone()[0] == "failed"
    conn.rollback()

    assert conn.execute("SELECT status FROM temp_import_group").fetchone()[0] == "imported"


def test_read_repair_failure_rolls_back_all_groups():
    conn = _conn()
    for group_id in ("first", "second"):
        conn.execute(
            "INSERT INTO temp_import_group VALUES (?, ?, ?, ?, ?)",
            ("run", group_id, "imported", None, json.dumps({"jobId": "apply"})),
        )
    conn.execute(
        "INSERT INTO job_run VALUES (?, ?, ?)",
        ("apply", "failed", json.dumps({"postprocess": {"first": "failed", "second": "failed"}})),
    )
    conn.execute("""CREATE TRIGGER fail_second BEFORE UPDATE ON temp_import_group
        WHEN OLD.group_id='second' BEGIN SELECT RAISE(ABORT, 'repair failed'); END""")
    conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="repair failed"):
        _service(conn)._repair_postprocess_failures("run")

    assert not conn.in_transaction
    assert [row[0] for row in conn.execute("SELECT status FROM temp_import_group")] == [
        "imported", "imported",
    ]


@pytest.mark.parametrize("file_status", ["deduped", "skipped"])
def test_no_postprocess_is_not_left_queued_for_deduped_or_skipped_file(file_status):
    conn = _conn()
    conn.execute("INSERT INTO temp_import_group VALUES ('run', 'group', 'queued', NULL, '{}')")
    conn.execute("INSERT INTO temp_import_file VALUES ('run', 'file', 'ready', NULL, '{}')")

    _service(conn).mirror_apply(
        {
            "runId": "run",
            "groups": [{"groupId": "group"}],
            "files": [{"groupId": "group", "fileId": "file", "status": file_status}],
            "postprocess": {},
        },
        "apply",
    )

    assert conn.execute("SELECT status FROM temp_import_group").fetchone()[0] == "imported"


def test_retry_after_metadata_failure_does_not_repeat_move_or_strm(tmp_path):
    conn = database(tmp_path)
    root = "/MediaTemp/人工入库"
    folder = root + "/电影/流浪地球 (2019)"
    video = folder + "/流浪地球.2019.2160p.mkv"
    drive = _TempDrive({
        root: [_cloud(root + "/电影", directory=True)],
        root + "/电影": [_cloud(folder, directory=True)],
        folder: [_cloud(video, size=1000)],
    })
    local_root = tmp_path / "media"
    local_root.mkdir()
    center = _cleanup_center(conn, drive, media_root=local_root)
    center.pipeline.config.redirectBaseURL = "http://192.168.0.4:11580"
    center.pipeline.tmdb = SimpleNamespace(
        search_movie=AsyncMock(return_value=[TMDBCandidate(
            535167, "流浪地球", None, 2019, None, [], "zh", release_date="2019-02-05",
        )]),
        media_details=AsyncMock(return_value={
            "id": 535167, "title": "流浪地球", "releaseDate": "2019-02-05",
        }),
    )
    center._metadata_scrape = AsyncMock(side_effect=[RuntimeError("NFO 写入失败"), None])
    run_id = center.temp_import_run.start()["jobId"]
    _complete_import_scan(center, run_id)
    group = center.temp_import_run.groups(run_id, "queued", 0, 30)["items"][0]
    apply = {"jobId": group["jobId"]}
    assert apply["jobId"]
    with pytest.raises(RuntimeError, match="未完成"):
        asyncio.run(center._temp_import_apply(center.store.get(apply["jobId"])))
    conn.execute("UPDATE job_run SET state='failed' WHERE id=?", (apply["jobId"],))
    conn.commit()

    failed = center.temp_import_run.group(run_id, group["groupId"])
    assert failed["status"] == "failed"
    assert failed["files"][0]["result"]["strmDone"] is True
    assert len(drive.moved) == 1
    strm_path = (local_root / failed["files"][0]["result"]["actualPath"].removeprefix("/Media/")).with_suffix(".strm")
    strm_mtime = strm_path.stat().st_mtime_ns

    retried = asyncio.run(center.temp_import_run.retry(run_id, group["groupId"]))
    asyncio.run(center._temp_import_apply(center.store.get(retried["jobId"])))
    assert len(drive.moved) == 1
    assert strm_path.stat().st_mtime_ns == strm_mtime
    assert center._metadata_scrape.await_count == 2
    assert center.temp_import_run.group(run_id, group["groupId"])["status"] == "imported"
