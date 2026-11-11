from pathlib import Path

import pytest

from app.config import AppPaths
from app.services import strm


def test_signature_round_trips_and_pins_every_parameter():
    signature = strm.sign("/电视剧/Show S01E01.mkv", "pick1", "drive-a")
    assert strm.verify_signature("/电视剧/Show S01E01.mkv", "pick1", "drive-a", signature)
    # 换任意一段都必须失效，否则可以拿一个合法链接去点播别的文件或别的云盘。
    assert not strm.verify_signature("/电视剧/Other.mkv", "pick1", "drive-a", signature)
    assert not strm.verify_signature("/电视剧/Show S01E01.mkv", "pick2", "drive-a", signature)
    assert not strm.verify_signature("/电视剧/Show S01E01.mkv", "pick1", "drive-b", signature)
    assert not strm.verify_signature("/电视剧/Show S01E01.mkv", "pick1", "drive-a", "")


def test_signature_is_url_safe_and_unpadded():
    signature = strm.sign("/a.mkv", "pick", "drive")
    assert "=" not in signature and "+" not in signature and "/" not in signature


def test_signing_key_file_is_private_to_the_service():
    strm.signing_key()
    path: Path = AppPaths.STRM_KEY
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(path.read_bytes()) >= 32


def test_build_url_percent_encodes_and_carries_the_signature():
    url = strm.build_strm_url(
        "https://media.example.com/", "/电视剧/Show Name #1.mkv", "a b", "drive-a"
    )
    assert url.startswith("https://media.example.com/redirect?")
    assert "%E7%94%B5%E8%A7%86%E5%89%A7" in url
    assert "Show%20Name%20%231.mkv" in url
    assert "pickcode=a%20b" in url and "driveId=drive-a" in url
    assert f"sig={strm.sign('/电视剧/Show Name #1.mkv', 'a b', 'drive-a')}" in url


@pytest.mark.parametrize(
    "base", ["", "   ", "http://127.0.0.1:11580", "http://localhost:11580", "http://[::1]:11580"]
)
def test_build_url_refuses_addresses_no_player_can_reach(base: str):
    with pytest.raises(ValueError):
        strm.build_strm_url(base, "/a.mkv", "pick", "drive")


def test_loopback_detection_ignores_the_port_and_scheme():
    assert strm.is_loopback_base_url("https://LOCALHOST")
    assert strm.is_loopback_base_url("http://0.0.0.0:11580")
    assert not strm.is_loopback_base_url("http://192.168.0.4:11580")
    assert not strm.is_loopback_base_url("https://media.example.com")


def test_parse_recovers_what_a_rebuild_needs():
    url = strm.build_strm_url("https://media.example.com", "/电视剧/S01E01.mkv", "pick 1", "drive-a")
    assert strm.parse_redirect_url(url) == ("/电视剧/S01E01.mkv", "pick 1", "drive-a")
    # 旧文件没有签名，也没有 driveId，重建同样要能认出来。
    assert strm.parse_redirect_url(
        "http://127.0.0.1:11580/redirect?path=%2Fa.mkv&pickcode=pick"
    ) == ("/a.mkv", "pick", "")


@pytest.mark.parametrize("content", [
    "http://127.0.0.1:1152/play115/pickcode/1/SHA1/9/name.mkv",
    "https://media.example.com/redirect?path=%2Fa.mkv",
    "https://media.example.com/redirect?pickcode=pick",
    "https://media.example.com/stream?path=%2Fa.mkv&pickcode=pick",
    "",
])
def test_parse_leaves_urls_this_service_never_wrote_alone(content: str):
    assert strm.parse_redirect_url(content) is None


def test_signed_parse_accepts_only_urls_this_service_signed():
    url = strm.build_strm_url("https://media.example.com", "/电视剧/S01E01.mkv", "pick1", "drive-a")
    assert strm.parse_signed_redirect_url(url) == ("/电视剧/S01E01.mkv", "pick1", "drive-a")
    # 换掉文件名但留着原签名，是能写入媒体目录的人最容易伪造的一种；
    # 直连换链前必须拦住，否则等于把整个网盘的点播权交出去。
    swapped = url.replace("S01E01.mkv", "Other.mkv")
    assert strm.parse_signed_redirect_url(swapped) is None
    # 旧的无签名链接对重建仍然有效，但不足以换直链。
    assert strm.parse_signed_redirect_url(
        "https://media.example.com/redirect?path=%2Fa.mkv&pickcode=pick"
    ) is None
    assert strm.parse_signed_redirect_url("http://x/play115/pickcode/1/a.mkv") is None


def test_atomic_write_replaces_without_exposing_a_partial_file(tmp_path: Path):
    target = tmp_path / "Show" / "S01E01.strm"
    strm.atomic_write_text(target, "http://example.com/redirect?path=%2Fa.mkv")
    strm.atomic_write_text(target, "http://example.com/redirect?path=%2Fb.mkv")
    assert target.read_text(encoding="utf-8").endswith("%2Fb.mkv")
    assert target.stat().st_mode & 0o777 == 0o644
    # 临时文件必须清理干净，否则媒体库会扫到半截文件。
    assert [item.name for item in target.parent.iterdir()] == ["S01E01.strm"]


def test_missing_key_read_does_not_create_a_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "STRM_KEY", tmp_path / "absent.key")
    strm.reset_signing_key_cache()
    with pytest.raises(RuntimeError, match="恢复原密钥"):
        strm.signing_key()
    assert not AppPaths.STRM_KEY.exists()


def test_bootstrap_never_follows_or_replaces_an_invalid_key(tmp_path, monkeypatch):
    target = tmp_path / "outside"
    target.write_bytes(b"original" * 8)
    path = tmp_path / "key"
    path.symlink_to(target)
    monkeypatch.setattr(AppPaths, "STRM_KEY", path)
    with pytest.raises(RuntimeError):
        strm.initialize_signing_key()
    assert target.read_bytes() == b"original" * 8
    path.unlink()
    path.write_bytes(b"incomplete")
    with pytest.raises(RuntimeError, match="无效"):
        strm.initialize_signing_key()
    assert path.read_bytes() == b"incomplete"


def test_concurrent_bootstrap_publishes_one_complete_key(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(AppPaths, "STRM_KEY", tmp_path / "key")
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(lambda _: strm.initialize_signing_key(), range(8)))
    assert len(set(values)) == 1 and values[0] == AppPaths.STRM_KEY.read_bytes()
    assert len(values[0]) == 32


def test_a_non_ascii_signature_is_refused_rather_than_raising(tmp_path):
    """/redirect 是公开端点：乱写的 sig 该是 403，不是 compare_digest 的 TypeError。"""
    assert not strm.verify_signature("/电视剧/Show S01E01.mkv", "pick1", "drive-a", "签名é")
