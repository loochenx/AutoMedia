import pytest

from app.application.upgrades import Policy
from app.application.verified_media_specs import parse_tracks, verified_compare


def media(width=1920, height=1080, depth=8, transfer="bt709", primaries="bt709", **kwargs):
    return {
        "streams": [
            dict(
                codec_type="video",
                codec_name="hevc",
                width=width,
                height=height,
                bits_per_raw_sample=str(depth),
                pix_fmt="yuv420p" if depth == 8 else f"yuv420p{depth}le",
                color_transfer=transfer,
                color_primaries=primaries,
                **kwargs,
            ),
            {"codec_type": "audio", "codec_name": "aac"},
            {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
        ]
    }


def hdr(**kwargs):
    return media(3840, 2160, 10, "smpte2084", "bt2020", **kwargs)


def test_parse_verified_formats_cover_art_and_hdr():
    old = parse_tracks(media())
    candidate = parse_tracks(hdr())
    assert old.as_values() == dict(
        resolution=1080, dynamic="SDR", depth=8, codec="H.265", audio="AAC"
    )
    assert candidate.as_values() == dict(
        resolution=2160, dynamic="HDR", depth=10, codec="H.265", audio="AAC"
    )
    assert not old.conflicts and not candidate.conflicts


@pytest.mark.parametrize(
    ("old", "new", "options", "expected"),
    [
        (media(), media(3840, 2160), {}, "upgrade"),
        (media(), hdr(), {"dynamic": ["HDR"]}, "upgrade"),
        (media(), hdr(), {}, "incompatible"),
        (hdr(), media(3840, 2160), {"depth": 12}, "downgrade"),
        (hdr(), media(3840, 2160, 8, "smpte2084", "bt2020"), {"depth": 12}, "downgrade"),
        (media(), media(3840, 2160, transfer=None), {"dynamic": ["HDR"]}, "unknown"),
        (media(), media(), {}, "unchanged"),
        (hdr(), hdr(), {}, "satisfied"),
    ],
)
def test_verified_comparison_never_assumes_compatibility(old, new, options, expected):
    policy = Policy(kind="movie", tmdbId=123, resolution=2160, **options)
    assert verified_compare(policy, parse_tracks(old), parse_tracks(new)) == expected


def test_uncertain_or_multiple_original_tracks_do_not_count_as_evidence():
    damaged = hdr()
    damaged["streams"][0]["bits_per_raw_sample"] = "8"
    assert parse_tracks(damaged).conflicts == ("depth",)
    damaged["streams"][0]["color_transfer"] = ["not", "a", "string"]
    assert parse_tracks(damaged).conflicts == ("dynamic", "depth")
    damaged["streams"][0]["color_transfer"] = "smpte2084"
    damaged["streams"].append(damaged["streams"][0])
    assert parse_tracks(damaged).conflicts == ("video_tracks",)


def test_dolby_vision_requires_explicit_policy_and_track_metadata():
    dv = parse_tracks(hdr(side_data_list=[{"side_data_type": "DOVI configuration record"}]))
    assert dv.dynamic == "DV"
    before = parse_tracks(hdr())
    rule = Policy(kind="movie", tmdbId=123, depth=12, dynamic=["HDR", "DV"])
    assert verified_compare(rule, before, dv) == "incompatible"


def test_audio_requirements_use_exact_codec_not_substring():
    old = media()
    old["streams"][1]["codec_name"] = "eac3"
    new = media()
    new["streams"][1]["codec_name"] = "ac3"
    rule = Policy(kind="movie", tmdbId=123, audio="AC3")
    assert verified_compare(rule, parse_tracks(old), parse_tracks(new)) == "upgrade"
    assert verified_compare(rule, parse_tracks(new), parse_tracks(old)) == "satisfied"


def test_track_evidence_is_idempotent_conflict_preserving_and_expires_on_file_change(tmp_path):
    import sqlite3

    from app.db import Database
    from app.application.verified_media_specs import (
        current_fingerprint,
        existing_inspection,
        record_inspected_tracks,
    )

    conn = sqlite3.connect(tmp_path / "evidence.sqlite")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    conn.execute(
        """INSERT INTO cloud_file VALUES('a','d','fid',NULL,'/a.mkv','/a.mkv',100,
           'pick','system','candidate',NULL,'now')"""
    )
    conn.commit()
    fingerprint = current_fingerprint(conn, "a")
    assert fingerprint is not None
    assert existing_inspection(conn, "a") is None
    actual = record_inspected_tracks(conn, "a", fingerprint, media())
    record_inspected_tracks(conn, "a", fingerprint, media())
    assert existing_inspection(conn, "a") == actual
    assert conn.execute("SELECT count(*) FROM media_specs_evidence WHERE method='inspected_header_v1'").fetchone()[0] == 1
    record_inspected_tracks(conn, "a", fingerprint, hdr())
    assert existing_inspection(conn, "a").conflicts == ("conflicting_inspections",)
    conn.execute("UPDATE cloud_file SET size=101 WHERE id='a'")
    conn.commit()
    assert existing_inspection(conn, "a") is None
    with pytest.raises(ValueError, match="文件已变化"):
        record_inspected_tracks(conn, "a", fingerprint, media())
    assert conn.execute("SELECT count(*) FROM media_specs_evidence WHERE method='inspected_header_v1'").fetchone()[0] == 2
    conn.close()


@pytest.mark.parametrize(
    ("size_factor", "stable", "expected"),
    [
        (1, True, False),
        (2, False, False),
        (2, True, True),
    ],
)
def test_bounded_header_is_not_whole_file_and_rechecks_identity(
    tmp_path, monkeypatch, size_factor, stable, expected
):
    import asyncio
    import sqlite3

    from app.application import media_header_probe as probe
    from app.application.verified_media_specs import existing_inspection
    from app.db import Database

    conn = sqlite3.connect(tmp_path / "probe.sqlite")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    conn.execute(
        """INSERT INTO cloud_file VALUES('a','d','fid',NULL,'/a.mkv','/a.mkv',?,
           'pick','system','candidate',NULL,'now')""",
        (probe.MAX_HEADER_BYTES * size_factor,),
    )
    conn.commit()
    operations = []

    async def verify(fingerprint):
        operations.append("verify")
        return bool(fingerprint) and (stable or operations.count("verify") == 1)

    async def read_prefix(cap):
        operations.append("read_prefix")
        assert cap == probe.MAX_HEADER_BYTES and cap < probe.MAX_HEADER_BYTES * size_factor
        return b"\x1a\x45\xdf\xa3" + bytes(cap - 4)

    def inspect(header):
        assert probe._container(header) == "matroska"
        return media()

    monkeypatch.setattr(probe, "_inspect", inspect)
    result = asyncio.run(probe.inspect_exact_header(conn, "a", read_prefix, verify))
    assert (result is not None) is expected
    assert (existing_inspection(conn, "a") is not None) is expected
    assert operations == (["verify", "read_prefix", "verify"] if size_factor > 1 else [])
    conn.close()


@pytest.mark.parametrize(
    "mode", ["valid", "redirect", "full", "wrong_length", "wrong_total", "encoded", "oversized"]
)
def test_range_reader_refuses_full_response_redirects_and_wrong_proof(mode):
    import asyncio
    import httpx

    from app.application.media_header_probe import strict_range_prefix

    class Stream(httpx.AsyncByteStream):
        closed = False
        read = False

        async def __aiter__(self):
            self.read = True
            yield b"1234" if mode != "oversized" else b"12345678"

        async def aclose(self):
            self.closed = True

    stream = Stream()

    def transport(request):
        assert request.headers["range"] == "bytes=0-3"
        assert "cookie" not in request.headers
        assert "authorization" not in request.headers
        headers = {
            "Content-Range": "bytes 0-3/100" if mode != "wrong_total" else "bytes 0-3/1000",
            "Content-Length": "4" if mode != "wrong_length" else "100",
        }
        if mode == "encoded":
            headers["Content-Encoding"] = "gzip"
        if mode == "redirect":
            headers["Location"] = "https://elsewhere.example/private"
        return httpx.Response(
            {"redirect": 302, "full": 200}.get(mode, 206), stream=stream, headers=headers
        )

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(transport), cookies={"auth": "mock"}
        ) as client:
            return await strict_range_prefix(
                client,
                "https://example.org/share",
                provider_hosts=frozenset({"example.org"}),
                user_agent="test",
                expected_size=100,
                limit=4,
            )

    if mode == "valid":
        assert asyncio.run(check()) == b"1234"
    else:
        with pytest.raises(ValueError):
            asyncio.run(check())
        assert stream.read is (mode == "oversized")
    assert stream.closed


def test_ffprobe_reads_a_locally_generated_header_without_playing_it(tmp_path):
    import shutil
    import subprocess

    from app.application.media_header_probe import _inspect, MAX_HEADER_BYTES

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("需要可选的本地 ffmpeg 和 ffprobe")
    fixture = tmp_path / "test-tone.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:size=1280x720:rate=1",
            "-frames:v",
            "2",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-movflags",
            "+faststart",
            str(fixture),
        ],
        check=True,
        timeout=15,
    )
    rotated = tmp_path / "rotated.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(fixture), "-c", "copy",
         "-metadata:s:v:0", "rotate=90", "-movflags", "+faststart", str(rotated)],
        check=True, timeout=15,
    )
    with rotated.open("rb") as stream:
        payload = _inspect(stream.read(MAX_HEADER_BYTES))
    assert "packets_and_frames" not in payload
    assert any(row["side_data_type"] == "Display Matrix"
               for row in payload["streams"][0]["side_data_list"])
    spec = parse_tracks(payload)
    assert (spec.resolution, spec.dynamic, spec.depth, spec.codec) == (720, "SDR", 8, "H.264")


def test_account_probe_pins_drive_uses_shared_guard_and_never_sends_cookies(tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    from types import SimpleNamespace

    import httpx

    from app.application import (
        account_media_probe as account_probe,
        media_header_probe as header_probe,
    )
    from app.db import Database
    from app.services.pan115 import CloudFile

    conn = sqlite3.connect(tmp_path / "account-probe.sqlite")
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    count = header_probe.MAX_HEADER_BYTES
    total = 3 * count
    conn.execute(
        """INSERT INTO cloud_file VALUES('a','owned-drive','owned-fid',NULL,'/a.mkv','/a.mkv',?,
           'pick','system','candidate',NULL,'now')""",
        (total,),
    )
    conn.commit()
    calls = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"\x1a\x45\xdf\xa3" + bytes(count - 4)

    def deliver(request):
        calls.append("http")
        assert (
            request.url.host == "pinned.example"
            and request.headers["range"] == f"bytes=0-{count - 1}"
        )
        assert not any(header in request.headers for header in ("cookie", "authorization"))
        assert request.headers["user-agent"] == "same-agent"
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes 0-{count - 1}/{total}",
                "Content-Length": str(count),
            },
            stream=Body(),
        )

    class Account:
        instance_id = "owned-drive"
        user_agent = "same-agent"
        guard = None

        async def list(self, path, **kwargs):
            calls.append("verify")
            assert path == "/" and kwargs["fresh"]
            return [CloudFile("owned-fid", "a.mkv", "/a.mkv", total, False, pickcode="pick")]

        async def direct_link(self, pickcode, path, user_agent):
            calls.append("sign")
            assert (pickcode, path, user_agent) == ("pick", "/a.mkv", "same-agent")
            return "https://pinned.example/file?credential=mock"

    async def guarded(operation, **kwargs):
        calls.append("guard")
        assert kwargs == {
            "kind": "read",
            "priority": 40,
            "bypass_cache": True,
            "authenticated": False,
        }
        return await operation()

    def client_factory(proxy, *, direct):
        assert proxy is None and direct
        return httpx.AsyncClient(transport=httpx.MockTransport(deliver), cookies={"cookie": "mock"})

    account = Account()
    account.guard = SimpleNamespace(execute=guarded)
    engine = SimpleNamespace(conn=conn, drive=lambda key: ({}, account))
    monkeypatch.setattr(account_probe, "get_httpx_client", client_factory)
    monkeypatch.setattr(header_probe, "_inspect", lambda header: media())
    monkeypatch.delenv("AUTOMEDIA_ENABLE_MEDIA_HEADER_PROBES", raising=False)
    assert asyncio.run(account_probe.inspect_cloud_file(engine, "a")) is None
    assert not calls
    monkeypatch.setenv("AUTOMEDIA_ENABLE_MEDIA_HEADER_PROBES", "1")
    monkeypatch.setenv("AUTOMEDIA_MEDIA_HEADER_HOSTS", "pinned.example")
    account.instance_id = "different-drive"
    with pytest.raises(ValueError, match="账号"):
        asyncio.run(account_probe.inspect_cloud_file(engine, "a"))
    assert not calls
    account.instance_id = "owned-drive"
    actual = asyncio.run(account_probe.inspect_cloud_file(engine, "a"))
    assert actual and actual.resolution == 1080
    assert calls == ["verify", "sign", "guard", "http", "verify"]
    assert asyncio.run(account_probe.inspect_cloud_file(engine, "a")) == actual
    assert calls.count("http") == 1
    conn.close()
