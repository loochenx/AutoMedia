"""Behavior and isolation checks for the non-authoritative shadow scanner."""

import hashlib
import json
import os

import pytest

from app.contracts.assets import ExpectedAsset, MediaIdentity
from app.contracts.strm import redirect_signature
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader, load_signing_key
from app.services.filesystem_catalog.scanner import FilesystemScanner


KEY = b"filesystem-test-key-do-not-use!!!"


def strm(pickcode="pick1"):
    signature = redirect_signature("/Media/video.mkv", pickcode, "drive-1", KEY)
    return (
        "http://172.17.0.1:11580/redirect?path=/Media/video.mkv"
        f"&pickcode={pickcode}&driveId=drive-1&sig={signature}"
    )


def movie(root, *, identifier=100):
    folder = root / "电影" / f"测试电影 {{tmdb-{identifier}}}"
    folder.mkdir(parents=True)
    path = folder / "movie.strm"
    path.write_text(strm())
    (folder / "movie.nfo").write_text(f"<movie><tmdbid>{identifier}</tmdbid></movie>")
    return path


def reasons(result):
    return {issue["reason"] for issue in result.issues}


def test_signed_inventory_is_read_only_and_never_enables_automation(tmp_path):
    path = movie(tmp_path)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = FilesystemScanner(tmp_path, signing_key=KEY).scan()
    assert result.complete and len(result.assets) == 1
    asset = result.assets[0]
    assert asset.identity == MediaIdentity("movie", 100)
    assert asset.status == "verified" and asset.ownership == "managed"
    assert asset.path == str(path.relative_to(tmp_path))
    assert result.summary()["automation_enabled"] is False
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    report = json.dumps(result.to_dict())
    assert "sig=" not in report and KEY.decode() not in report


def test_s00_uses_show_id_not_the_episode_tmdb_id(tmp_path):
    show = tmp_path / "剧集" / "测试剧 {tmdb-200}"
    season = show / "Season 0"
    season.mkdir(parents=True)
    (show / "tvshow.nfo").write_text('<tvshow><uniqueid type="tmdb">200</uniqueid></tvshow>')
    (season / "测试剧.S00E01.strm").write_text(strm())
    (season / "测试剧.S00E01.nfo").write_text(
        "<episodedetails><tmdbid>999999</tmdbid><season>0</season><episode>1</episode></episodedetails>"
    )
    result = FilesystemScanner(tmp_path, signing_key=KEY).scan()
    assert result.complete and not result.issues
    assert result.assets[0].identity == MediaIdentity("tv", 200, 0, 1)


def test_size_and_mtime_do_not_hide_a_new_file_version(tmp_path):
    path = movie(tmp_path)
    first = FilesystemScanner(tmp_path, signing_key=KEY).scan().assets[0]
    original_stat = path.stat()
    path.write_text(strm("pick2"))
    os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    second = FilesystemScanner(tmp_path, signing_key=KEY).scan().assets[0]
    assert (first.size, first.mtime_ns) == (second.size, second.mtime_ns)
    assert first.sha256 != second.sha256
    result = FilesystemScanner(
        tmp_path, signing_key=KEY,
        expected={str(path.relative_to(tmp_path)): ExpectedAsset(MediaIdentity("movie", 100), first.sha256)},
    ).scan()
    assert result.assets[0].identity is None
    assert "task_file_changed" in reasons(result)


def test_known_receipt_does_not_require_a_sidecar_to_have_arrived(tmp_path):
    path = tmp_path / "pending.strm"
    path.write_text(strm())
    expected = ExpectedAsset(MediaIdentity("tv", 300, 1, 2), hashlib.sha256(path.read_bytes()).hexdigest())
    result = FilesystemScanner(tmp_path, signing_key=KEY, expected={path.name: expected}).scan()
    assert result.assets[0].identity == expected.identity
    assert result.assets[0].identity_source == "task_receipt"


@pytest.mark.parametrize("case", ["folder_conflict", "nfo_conflict", "entity", "multi_episode"])
def test_ambiguous_metadata_is_quarantined(tmp_path, case):
    path = movie(tmp_path)
    if case == "folder_conflict":
        (path.parent / "movie.nfo").write_text("<movie><tmdbid>101</tmdbid></movie>")
    elif case == "nfo_conflict":
        (path.parent / "movie.nfo").write_text(
            '<movie><tmdbid>100</tmdbid><uniqueid type="tmdb">101</uniqueid></movie>'
        )
    elif case == "entity":
        (path.parent / "movie.nfo").write_text(
            '<!DOCTYPE movie [<!ENTITY x SYSTEM "file:///etc/passwd">]><movie><tmdbid>&x;</tmdbid></movie>'
        )
    else:
        path.rename(path.with_name("test.S01E01E02.strm"))
    result = FilesystemScanner(tmp_path, signing_key=KEY).scan()
    assert result.assets[0].identity is None
    assert result.assets[0].status == "unidentified" and result.issues


def test_a_partial_read_cannot_be_reported_as_a_complete_inventory(tmp_path, monkeypatch):
    path = movie(tmp_path)
    read = RootReader.read

    def fail_selected(self, ref, limit):
        if ref == str(path.relative_to(tmp_path)):
            raise CatalogReadError("file_unavailable")
        return read(self, ref, limit)

    monkeypatch.setattr(RootReader, "read", fail_selected)
    result = FilesystemScanner(tmp_path, signing_key=KEY).scan()
    assert not result.complete and "file_unavailable" in reasons(result)
    assert result.summary()["automation_enabled"] is False


def test_symlinked_directories_are_not_followed_even_by_explicit_reads(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    movie(outside)
    (root / "alias").symlink_to(outside, target_is_directory=True)
    result = FilesystemScanner(root, signing_key=KEY).scan()
    assert not result.complete and not result.assets
    assert "symlink_not_followed" in reasons(result)
    with RootReader(root) as reader, pytest.raises(CatalogReadError):
        reader.read("alias/电影/测试电影 {tmdb-100}/movie.strm", 65536)


def test_missing_key_and_root_are_not_created(tmp_path):
    key = tmp_path / "missing.key"
    with pytest.raises(CatalogReadError):
        load_signing_key(key)
    root = tmp_path / "missing-media"
    result = FilesystemScanner(root).scan()
    assert not result.complete and "root_unavailable" in reasons(result)
    assert not root.exists() and not key.exists()
    movie(tmp_path)
    unchecked = FilesystemScanner(tmp_path).scan()
    assert unchecked.assets[0].status == "signature_unchecked"


@pytest.mark.parametrize("value", ["invalid", "非ASCII", "A" * 43])
def test_invalid_signatures_never_confirm_assets(tmp_path, value):
    path = movie(tmp_path)
    path.write_text(strm().split("&sig=")[0] + "&sig=" + value)
    result = FilesystemScanner(tmp_path, signing_key=KEY).scan()
    assert result.assets[0].status == "invalid" and result.assets[0].identity is None


def test_foreign_assets_remain_external_and_loose_nfos_are_not_inventory(tmp_path):
    path = movie(tmp_path)
    path.write_text("https://external.invalid/movie.mkv")
    (tmp_path / "only.nfo").write_text("<movie><tmdbid>999</tmdbid></movie>")
    result = FilesystemScanner(tmp_path, signing_key=KEY).scan()
    assert len(result.assets) == 1 and result.assets[0].ownership == "external"
    assert result.assets[0].status == "external"


@pytest.mark.parametrize("port", ["invalid", "99999"])
def test_invalid_target_ports_are_not_accepted_as_verified(tmp_path, port):
    path = movie(tmp_path)
    path.write_text(strm().replace(":11580/", f":{port}/"))
    result = FilesystemScanner(tmp_path, signing_key=KEY).scan()
    assert result.assets[0].status == "invalid"


def test_traversal_limits_report_incomplete_work_instead_of_silent_success(tmp_path):
    movie(tmp_path)
    issues = []
    with RootReader(tmp_path, max_entries=1) as reader:
        assert reader.files(issues) == []
    assert any(issue["reason"] == "scan_limit_exceeded" for issue in issues)
