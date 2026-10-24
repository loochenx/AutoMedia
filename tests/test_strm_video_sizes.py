import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import pytest

from app.contracts.strm import redirect_signature
from app.services.filesystem_catalog.reader import CatalogReadError
from app.services.strm_video_sizes import collect_video_sizes


KEY = b"video-size-evidence-signing-key-32-bytes"


@dataclass
class FakeCloudFile:
    id: str
    path: str
    size: int
    is_directory: bool = False
    pickcode: str | None = None


def strm_bytes(path: str, pickcode: str, drive_id: str = "drive-a") -> bytes:
    signature = redirect_signature(path, pickcode, drive_id, KEY)
    query = urlencode(
        {"path": path, "pickcode": pickcode, "driveId": drive_id, "sig": signature}
    )
    return f"http://127.0.0.1:11580/redirect?{query}".encode()


def write_strm(
    root: Path, ref: str, path: str, pickcode: str, drive_id: str = "drive-a"
) -> bytes:
    raw = strm_bytes(path, pickcode, drive_id)
    target = root / ref
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return raw


def run_collect(root: Path, drives: set[str], callback, **kwargs):
    return asyncio.run(collect_video_sizes(root, KEY, drives, callback, **kwargs))


def test_collects_exact_sources_with_account_isolation_and_directory_dedup(tmp_path):
    raw_a = write_strm(tmp_path, "电影/a.strm", "/Media/电影/a.mkv", "private-pc-a")
    raw_b = write_strm(tmp_path, "电影/b.strm", "/Media/电影/b.mkv", "private-pc-b")
    raw_c = write_strm(
        tmp_path, "其他/c.strm", "/Media/电影/c.mkv", "private-pc-c", "drive-b"
    )
    calls = []
    progress = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        if drive_id == "drive-a":
            return [
                FakeCloudFile("a-id", "/Media/电影/a.mkv", 10_000, pickcode="private-pc-a"),
                FakeCloudFile("b-id", "/Media/电影/b.mkv", 20_000, pickcode="private-pc-b"),
                # Same filename-like identity on the other account cannot match c.
                FakeCloudFile("wrong", "/Media/电影/c.mkv", 99_000, pickcode="private-pc-c"),
            ]
        return [
            FakeCloudFile("c-id", "/Media/电影/c.mkv", 30_000, pickcode="private-pc-c")
        ]

    async def report_progress(visited, total):
        progress.append((visited, total))

    report = run_collect(
        tmp_path, {"drive-a", "drive-b"}, listing, progress=report_progress
    )

    assert report["complete"] is True
    assert report["scope"] == "full"
    assert report["scope_complete"] is True
    assert report["selected_refs"] is None
    assert calls == [("drive-a", "/Media/电影"), ("drive-b", "/Media/电影")]
    assert progress == [(1, 2), (2, 2)]
    assert report["counts"] == {
        "strm_files": 3,
        "selected_strm_files": 3,
        "verified_pointers": 3,
        "cloud_directories": 2,
        "listed_directories": 2,
        "cloud_files_seen": 4,
        "entries": 3,
        "issues": 0,
    }
    by_ref = {item["ref"]: item for item in report["entries"]}
    assert by_ref["电影/a.strm"]["video_size_bytes"] == 10_000
    assert by_ref["电影/b.strm"]["video_size_bytes"] == 20_000
    assert by_ref["其他/c.strm"]["video_size_bytes"] == 30_000
    assert by_ref["电影/a.strm"]["strm_sha256"] == hashlib.sha256(raw_a).hexdigest()
    assert by_ref["电影/a.strm"]["cloud_identity_digest"] == hashlib.sha256(
        b"drive-a\x00private-pc-a"
    ).hexdigest()
    assert by_ref["电影/b.strm"]["strm_size_bytes"] == len(raw_b)
    assert by_ref["其他/c.strm"]["strm_size_bytes"] == len(raw_c)
    assert set(by_ref["电影/a.strm"]) == {
        "ref",
        "strm_sha256",
        "cloud_identity_digest",
        "strm_size_bytes",
        "video_size_bytes",
        "mtime",
    }
    assert set(report["entry_times"]) == set(by_ref)
    assert all(
        set(item) == {"observed_at", "expires_at"}
        for item in report["entry_times"].values()
    )
    observed = datetime.fromisoformat(report["observed_at"])
    expires = datetime.fromisoformat(report["expires_at"])
    assert 0 < (expires - observed).total_seconds() <= 30 * 86_400
    serialized = json.dumps(report, ensure_ascii=False)
    assert "private-pc" not in serialized
    assert "/Media/" not in serialized
    assert "sig=" not in serialized


def test_rejects_bad_signature_and_drive_outside_frozen_set(tmp_path):
    invalid = strm_bytes("/Media/a.mkv", "private-a")
    invalid = invalid.replace(b"sig=", b"sig=x")
    (tmp_path / "invalid.strm").write_bytes(invalid)
    write_strm(tmp_path, "other.strm", "/Media/b.mkv", "private-b", "drive-b")
    calls = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        return []

    report = run_collect(tmp_path, {"drive-a"}, listing)

    assert report["complete"] is False
    assert report["entries"] == []
    assert calls == []
    assert {issue["reason"] for issue in report["issues"]} == {
        "invalid_strm_signature",
        "unverified_strm_target",
    }
    assert "private-a" not in json.dumps(report)
    assert "private-b" not in json.dumps(report)


def test_missing_conflicting_and_zero_size_sources_are_incomplete(tmp_path):
    write_strm(tmp_path, "missing.strm", "/Media/missing.mkv", "pc-missing")
    write_strm(tmp_path, "conflict.strm", "/Media/conflict.mkv", "pc-conflict")
    write_strm(tmp_path, "zero.strm", "/Media/zero.mkv", "pc-zero")

    async def listing(_drive_id, _parent):
        return [
            FakeCloudFile("c1", "/Media/conflict.mkv", 10, pickcode="pc-conflict"),
            FakeCloudFile("c2", "/Media/conflict.mkv", 10, pickcode="pc-conflict"),
            FakeCloudFile("z", "/Media/zero.mkv", 0, pickcode="pc-zero"),
            # A directory and an empty id are not source-file evidence.
            FakeCloudFile("dir", "/Media/missing.mkv", 10, True, "pc-missing"),
            FakeCloudFile("", "/Media/missing.mkv", 10, False, "pc-missing"),
        ]

    report = run_collect(tmp_path, {"drive-a"}, listing)

    assert report["complete"] is False
    assert report["entries"] == []
    assert {item["ref"]: item["reason"] for item in report["issues"]} == {
        "missing.strm": "source_file_missing",
        "conflict.strm": "source_file_conflict",
        "zero.strm": "source_size_invalid",
    }


def test_exact_match_diagnostics_distinguish_path_and_identity_changes(tmp_path):
    write_strm(tmp_path, "path.strm", "/Media/path.mkv", "pc-path")
    write_strm(tmp_path, "identity.strm", "/Media/identity.mkv", "pc-identity")

    async def listing(_drive_id, _parent):
        return [
            FakeCloudFile("path", "/Media/renamed.mkv", 10, pickcode="pc-path"),
            FakeCloudFile(
                "identity", "/Media/identity.mkv", 20, pickcode="pc-replaced"
            ),
        ]

    report = run_collect(tmp_path, {"drive-a"}, listing)

    assert report["entries"] == []
    assert {item["ref"]: item["reason"] for item in report["issues"]} == {
        "path.strm": "source_path_mismatch",
        "identity.strm": "source_identity_changed",
    }


@pytest.mark.parametrize("bad_size", [-1, 1 << 63, True, "123"])
def test_rejects_non_positive_int64_size(tmp_path, bad_size):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")

    async def listing(_drive_id, _parent):
        return [FakeCloudFile("a", "/Media/a.mkv", bad_size, pickcode="pc-a")]

    report = run_collect(tmp_path, {"drive-a"}, listing)
    assert report["complete"] is False
    assert report["issues"] == [{"ref": "a.strm", "reason": "source_size_invalid"}]


def test_network_failure_propagates_instead_of_becoming_empty_listing(tmp_path):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")

    async def listing(_drive_id, _parent):
        raise ConnectionError("provider unavailable")

    with pytest.raises(ConnectionError, match="provider unavailable"):
        run_collect(tmp_path, {"drive-a"}, listing)


def test_async_cancellation_propagates(tmp_path):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")

    async def listing(_drive_id, _parent):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        run_collect(tmp_path, {"drive-a"}, listing)


def test_sync_checkpoint_failure_propagates_before_provider_access(tmp_path):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    calls = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        return []

    def checkpoint():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        run_collect(tmp_path, {"drive-a"}, listing, checkpoint=checkpoint)
    assert calls == []


def test_local_file_change_removes_stale_entry_and_marks_incomplete(tmp_path):
    target = tmp_path / "a.strm"
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")

    async def listing(_drive_id, _parent):
        target.write_bytes(strm_bytes("/Media/replaced.mkv", "pc-new"))
        return [FakeCloudFile("a", "/Media/a.mkv", 1000, pickcode="pc-a")]

    report = run_collect(tmp_path, {"drive-a"}, listing)

    assert report["complete"] is False
    assert report["entries"] == []
    assert {issue["reason"] for issue in report["issues"]} == {
        "strm_changed_during_collection"
    }


def test_root_namespace_change_marks_manifest_incomplete(tmp_path):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")

    async def listing(_drive_id, _parent):
        write_strm(tmp_path, "new.strm", "/Media/new.mkv", "pc-new")
        return [FakeCloudFile("a", "/Media/a.mkv", 1000, pickcode="pc-a")]

    report = run_collect(tmp_path, {"drive-a"}, listing)

    assert report["complete"] is False
    assert report["issues"] == [
        {"ref": ".", "reason": "media_root_changed_during_collection"}
    ]
    assert len(report["entries"]) == 1


def test_cloud_directory_limit_fails_before_provider_calls(tmp_path, monkeypatch):
    write_strm(tmp_path, "a.strm", "/One/a.mkv", "pc-a")
    write_strm(tmp_path, "b.strm", "/Two/b.mkv", "pc-b")
    monkeypatch.setattr("app.services.strm_video_sizes.MAX_CLOUD_DIRECTORIES", 1)
    calls = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        return []

    with pytest.raises(CatalogReadError, match="cloud_directory_limit_exceeded"):
        run_collect(tmp_path, {"drive-a"}, listing)
    assert calls == []


def test_cloud_file_limit_rejects_oversized_provider_result(tmp_path, monkeypatch):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    monkeypatch.setattr("app.services.strm_video_sizes.MAX_CLOUD_FILES_PER_DIRECTORY", 1)

    async def listing(_drive_id, _parent):
        return [
            FakeCloudFile("a", "/Media/a.mkv", 1000, pickcode="pc-a"),
            FakeCloudFile("b", "/Media/b.mkv", 1000, pickcode="pc-b"),
        ]

    with pytest.raises(CatalogReadError, match="cloud_directory_file_limit_exceeded"):
        run_collect(tmp_path, {"drive-a"}, listing)


def test_empty_root_reports_completed_progress(tmp_path):
    progress = []

    async def listing(_drive_id, _parent):  # pragma: no cover - must not be called
        raise AssertionError("unexpected provider call")

    async def report_progress(visited, total):
        progress.append((visited, total))

    report = run_collect(tmp_path, set(), listing, progress=report_progress)
    assert report["complete"] is True
    assert report["entries"] == []
    assert progress == [(0, 0)]


def test_selected_scope_queries_only_target_directory_and_is_not_full_complete(tmp_path):
    write_strm(tmp_path, "a.strm", "/One/a.mkv", "pc-a")
    write_strm(tmp_path, "b.strm", "/Two/b.mkv", "pc-b")
    calls = []
    callback_started = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        callback_started.append(datetime.now(timezone.utc))
        return [FakeCloudFile("a", "/One/a.mkv", 1234, pickcode="pc-a")]

    report = run_collect(tmp_path, {"drive-a"}, listing, selected_refs={"a.strm"})

    assert calls == [("drive-a", "/One")]
    assert report["scope"] == "selected"
    assert report["scope_complete"] is True
    assert report["complete"] is False
    assert report["selected_refs"] == ["a.strm"]
    assert [entry["ref"] for entry in report["entries"]] == ["a.strm"]
    assert report["counts"] == {
        "strm_files": 2,
        "selected_strm_files": 1,
        "verified_pointers": 1,
        "cloud_directories": 1,
        "listed_directories": 1,
        "cloud_files_seen": 1,
        "entries": 1,
        "issues": 0,
    }
    observed = datetime.fromisoformat(report["observed_at"])
    expires = datetime.fromisoformat(report["expires_at"])
    entry_observed = datetime.fromisoformat(report["entry_times"]["a.strm"]["observed_at"])
    entry_expires = datetime.fromisoformat(report["entry_times"]["a.strm"]["expires_at"])
    assert observed <= entry_observed <= callback_started[0]
    assert expires - observed == timedelta(days=30)
    assert entry_expires - entry_observed == timedelta(days=30)
    assert expires <= entry_expires


def test_selected_targets_share_one_directory_listing(tmp_path):
    write_strm(tmp_path, "a.strm", "/Media/a.mkv", "pc-a")
    write_strm(tmp_path, "b.strm", "/Media/b.mkv", "pc-b")
    write_strm(tmp_path, "unselected.strm", "/Elsewhere/c.mkv", "pc-c")
    calls = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        return [
            FakeCloudFile("a", "/Media/a.mkv", 100, pickcode="pc-a"),
            FakeCloudFile("b", "/Media/b.mkv", 200, pickcode="pc-b"),
        ]

    report = run_collect(
        tmp_path,
        {"drive-a"},
        listing,
        selected_refs={"b.strm", "a.strm"},
    )

    assert calls == [("drive-a", "/Media")]
    assert [entry["ref"] for entry in report["entries"]] == ["a.strm", "b.strm"]
    assert report["entry_times"]["a.strm"] == report["entry_times"]["b.strm"]
    assert report["scope_complete"] is True
    assert report["complete"] is False


def test_selected_missing_ref_is_reported_without_provider_access(tmp_path):
    write_strm(tmp_path, "other.strm", "/Media/other.mkv", "pc-other")
    calls = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        return []

    report = run_collect(
        tmp_path,
        {"drive-a"},
        listing,
        selected_refs={"missing.strm"},
    )

    assert calls == []
    assert report["scope_complete"] is False
    assert report["complete"] is False
    assert report["entries"] == []
    assert report["entry_times"] == {}
    assert report["issues"] == [
        {"ref": "missing.strm", "reason": "selected_ref_missing"}
    ]
    assert report["counts"]["strm_files"] == 1
    assert report["counts"]["selected_strm_files"] == 0


@pytest.mark.parametrize(
    "selected_refs",
    [
        {""},
        {"../escape.strm"},
        {"/absolute.strm"},
        {"a/../b.strm"},
        {"./a.strm"},
        {"folder\\a.strm"},
        {"control\nname.strm"},
        {"not-video.nfo"},
    ],
)
def test_rejects_invalid_selected_refs_before_provider_access(tmp_path, selected_refs):
    calls = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        return []

    with pytest.raises(ValueError, match="invalid_selected_refs"):
        run_collect(tmp_path, {"drive-a"}, listing, selected_refs=selected_refs)
    assert calls == []


def test_selected_ref_limit_fails_before_provider_access(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.strm_video_sizes.MAX_STRM_FILES", 1)
    calls = []

    async def listing(drive_id, parent):
        calls.append((drive_id, parent))
        return []

    with pytest.raises(CatalogReadError, match="selected_ref_limit_exceeded"):
        run_collect(
            tmp_path,
            {"drive-a"},
            listing,
            selected_refs={"a.strm", "b.strm"},
        )
    assert calls == []


def test_unselected_file_change_invalidates_selected_scope(tmp_path):
    write_strm(tmp_path, "selected.strm", "/One/selected.mkv", "pc-selected")
    unselected = tmp_path / "unselected.strm"
    write_strm(tmp_path, "unselected.strm", "/Two/unselected.mkv", "pc-unselected")

    async def listing(_drive_id, _parent):
        unselected.write_bytes(strm_bytes("/Two/replaced.mkv", "pc-replaced"))
        return [
            FakeCloudFile(
                "selected",
                "/One/selected.mkv",
                777,
                pickcode="pc-selected",
            )
        ]

    report = run_collect(
        tmp_path,
        {"drive-a"},
        listing,
        selected_refs={"selected.strm"},
    )

    assert [entry["ref"] for entry in report["entries"]] == ["selected.strm"]
    assert report["scope_complete"] is False
    assert report["complete"] is False
    assert report["issues"] == [
        {"ref": "unselected.strm", "reason": "strm_changed_during_collection"}
    ]


def test_selected_scope_cancellation_propagates(tmp_path):
    write_strm(tmp_path, "selected.strm", "/Media/selected.mkv", "pc-selected")
    write_strm(tmp_path, "other.strm", "/Other/other.mkv", "pc-other")

    async def listing(_drive_id, _parent):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        run_collect(
            tmp_path,
            {"drive-a"},
            listing,
            selected_refs={"selected.strm"},
        )
