import asyncio
import copy
import hashlib
import json
import os
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from urllib.parse import quote, urlencode, urlsplit

import httpx
import pytest

from app.contracts.strm import redirect_signature
from app.services.drivemby import DrivembyClient, DrivembyError
from app.services.drivemby_observer import (
    DrivembyObserver, FileExpectation, NasBinding, digest, read_strm,
)
from app.services.video_size_publication import SizePublicationStore, digest as publication_digest


def test_rate_limit_accepts_retry_after_as_an_http_date():
    deadline = datetime.now(timezone.utc) + timedelta(hours=2)
    transport = httpx.MockTransport(lambda _: httpx.Response(
        429, headers={"Retry-After": format_datetime(deadline, usegmt=True)},
    ))

    async def query():
        async with DrivembyClient(transport=transport) as client:
            client.token = "fixture-token"
            client.user_id = "fixture-user"
            with pytest.raises(DrivembyError, match="http_429") as error:
                await client.catalog(1, "tv")
            assert error.value.retry_after is not None
            assert 7195 <= error.value.retry_after <= 7200

    asyncio.run(query())


RAW = b"http://172.17.0.1:11580/redirect?path=movie&pickcode=private&sig=secret"
TARGET = RAW.decode().replace("172.17.0.1", "192.168.0.4")


class Harness:
    def __init__(self, tmp_path, *, kind="movie", season=0, episode=0):
        self.binding = NasBinding("test-nas", tmp_path / "media", "http://192.168.0.4:8097",
                                  "http://172.17.0.1:11580", "http://192.168.0.4:11580")
        self.expected = FileExpectation("task", "test-nas", 422803, kind, season, episode,
                                        "电影/某片/某片.strm", digest(RAW), "2026-10-16T01:00:00+08:00")
        path = self.binding.local_root / self.expected.ref
        path.parent.mkdir(parents=True)
        path.write_bytes(RAW)
        self.source = {"Id": "source-new", "Size": len(RAW),
                       "Origin": {"Drive": "NAS", "Directory": "电影/某片", "FileName": "某片.strm"}}
        self.work = {"Id": "work", "Type": "Movie" if kind == "movie" else "Series",
                     "ProviderIds": {"Tmdb": "422803"}}
        self.detail = {**self.work, "MediaSources": [self.source]}
        if kind == "tv":
            self.detail.update({"Id": "episode", "Type": "Episode", "SeriesId": "work",
                                "ParentIndexNumber": season, "IndexNumber": episode})
        self.entry = "http://192.168.0.4:8097/f/9999999999/signature/" + quote(self.expected.ref)
        self.playback = {"MediaSources": [{"Id": "source-new", "Path": self.entry}]}
        self.playback_by_source = None
        self.head_status = 302
        self.location = TARGET
        self.read_status = 200
        self.cloud_calls = []
        self.file_calls = []
        self.page_response = None

    def cloud(self, request):
        self.cloud_calls.append(request)
        path = request.url.path
        if path == "/Users/AuthenticateByName":
            assert request.method == "POST"
            assert json.loads(request.content) == {"Username": "user", "Pw": "password"}
            return httpx.Response(200, json={"AccessToken": "private-cloud-token", "User": {"Id": "user-id"}})
        assert request.method == "GET"
        assert request.headers["X-Emby-Token"] == "private-cloud-token"
        if self.read_status != 200:
            return httpx.Response(self.read_status, headers={"Retry-After": "45"}, json={"secret": self.entry})
        if path == "/Users/user-id/Items":
            assert request.url.params["GroupItemsIntoCollections"] == "false"
            assert int(request.url.params["Limit"]) <= 200
            value = self.page_response(request) if self.page_response else {"Items": [self.work], "TotalRecordCount": 1}
        elif path == "/Shows/work/Episodes":
            value = {"Items": [self.detail], "TotalRecordCount": 1}
        elif path in ("/Users/user-id/Items/work", "/Users/user-id/Items/episode"):
            value = self.detail
        elif path in ("/Items/work/PlaybackInfo", "/Items/episode/PlaybackInfo"):
            source_id = request.url.params["MediaSourceId"]
            if self.playback_by_source is None:
                assert source_id == "source-new"
                value = self.playback
            else:
                assert source_id in self.playback_by_source
                value = {"MediaSources": [self.playback_by_source[source_id]]}
        else:
            raise AssertionError("Undocumented endpoint called")
        return httpx.Response(200, json=value)

    def file(self, request):
        self.file_calls.append(request)
        assert request.method == "HEAD"
        assert str(request.url) == self.entry
        assert "X-Emby-Token" not in request.headers
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers
        return httpx.Response(self.head_status, headers={"Location": self.location})

    def run(self, *, adapter_options=None, **options):
        async def check():
            async with DrivembyClient(transport=httpx.MockTransport(self.cloud)) as client:
                await client.authenticate("user", "password")
                adapter = DrivembyObserver(
                    client,
                    self.binding,
                    file_transport=httpx.MockTransport(self.file),
                    **(adapter_options or {}),
                )
                return await adapter.confirm(self.expected, **options)
        return asyncio.run(check())


def activate_video_size(h, tmp_path, *, video_size=45_143_006_536):
    key = b"shadow-active-size-signing-key-32-bytes"
    cloud_path, pickcode, drive_id = "/Media/movie.mkv", "private-pc", "drive-a"
    signature = redirect_signature(cloud_path, pickcode, drive_id, key)
    query = urlencode(
        {"path": cloud_path, "pickcode": pickcode, "driveId": drive_id, "sig": signature}
    )
    raw = f"http://172.17.0.1:11580/redirect?{query}".encode()
    target = h.binding.local_root / h.expected.ref
    target.write_bytes(raw)
    stamp = int(datetime(2026, 10, 16, tzinfo=timezone.utc).timestamp()) - 120
    os.utime(target, ns=(stamp * 1_000_000_000, stamp * 1_000_000_000))
    h.expected = replace(h.expected, sha256=digest(raw))
    h.source["Size"] = video_size
    h.location = raw.decode().replace("172.17.0.1", "192.168.0.4")
    key_path = tmp_path / "strm-sign.key"
    key_path.write_bytes(key)
    active = tmp_path / "video-size-evidence" / "active.json"
    active.parent.mkdir()
    now = datetime(2026, 10, 16, tzinfo=timezone.utc)
    value = {
        "schema": 1,
        "complete": True,
        "root": str(h.binding.local_root.absolute()),
        "root_id": "catalog-root",
        "binding_version": 1,
        "job_id": str(uuid.uuid4()),
        "account_context": {"drive-a": hashlib.sha256(b"account").hexdigest()},
        "observed_at": (now - timedelta(hours=1)).isoformat(),
        "expires_at": (now + timedelta(days=1)).isoformat(),
        "entries": [{
            "ref": h.expected.ref,
            "strm_sha256": digest(raw),
            "cloud_identity_digest": hashlib.sha256(
                (drive_id + "\x00" + pickcode).encode()
            ).hexdigest(),
            "strm_size_bytes": len(raw),
            "video_size_bytes": video_size,
            "mtime": stamp,
        }],
        "issues": [],
    }
    from size_publication_fixture import publish
    publish(active, value)
    options = {
        "evidence_path": active,
        "signing_key_path": key_path,
        "evidence_clock": lambda: now.timestamp(),
    }
    return target, active, value, options


def test_confirms_exact_current_file_without_leaking_or_following(tmp_path):
    h = Harness(tmp_path)
    result = h.run().to_dict()
    assert result["status"] == "confirmed"
    assert result["media_source_id"] == "source-new"
    assert result["server_id"] == "drivemby.com"
    assert result["source_id"] == "test-nas"
    assert result["mode"] == "observation" and result["task_state_changed"] is False
    assert result["followed_redirect"] is False and len(h.file_calls) == 1
    published = json.dumps(result)
    assert all(s not in published for s in ("private-cloud-token", "password", "signature", "pickcode", "secret"))
    assert all("Refresh" not in r.url.path and "Sessions" not in r.url.path for r in h.cloud_calls)


def test_active_evidence_accepts_real_video_size_in_catalog(tmp_path):
    h = Harness(tmp_path)
    _target, _active, _value, options = activate_video_size(h, tmp_path)

    result = h.run(adapter_options=options)

    assert (result.status, result.reason) == ("confirmed", "file_evidence_matches")
    assert len(h.file_calls) == 1


def test_equal_size_generation_switch_during_head_remains_pending(tmp_path):
    h = Harness(tmp_path)
    _target, active, value, options = activate_video_size(h, tmp_path)
    value['scope'] = 'full'
    value['entry_times'] = {e['ref']: {k: value[k] for k in ('observed_at', 'expires_at')} for e in value['entries']}
    binding = {'agent_id': 'fixture', 'drive_account_id': 'nas', 'agent_token_sha256': 'a' * 64}
    relay = {'schema': 1, 'enabled': True, **binding,
             **{k: value[k] for k in ('observed_at', 'expires_at', 'entries', 'entry_times')}}
    store = SizePublicationStore(active)
    initial = store.prepare(value, relay)
    store.activate(initial, publication_digest(active.read_bytes()), validate=lambda: None)
    revised = {**value, 'job_id': str(uuid.uuid4())}
    candidate = store.prepare(revised, relay)
    original = h.file

    def changed(request):
        response = original(request)
        store.activate(candidate, initial.pointer_sha256, validate=lambda: None)
        return response

    h.file = changed
    result = h.run(adapter_options=options)
    assert (result.status, result.reason) == ('pending', 'active_size_evidence_changed')
    assert result.size_generation is None


def test_active_evidence_is_revalidated_after_head(tmp_path):
    h = Harness(tmp_path)
    target, _active, _value, options = activate_video_size(h, tmp_path)
    original = h.file

    def mutate_after_head(request):
        response = original(request)
        stamp = target.stat().st_mtime_ns + 1_000_000_000
        os.utime(target, ns=(stamp, stamp))
        return response

    h.file = mutate_after_head
    result = h.run(adapter_options=options)

    assert (result.status, result.reason) == ("pending", "active_size_file_changed")
    assert len(h.file_calls) == 1


def test_explicit_evidence_disable_preserves_physical_size_rule(tmp_path):
    h = Harness(tmp_path)
    active = tmp_path / "video-size-evidence" / "active.json"
    active.parent.mkdir()
    active.write_text("broken", encoding="utf-8")

    assert h.run(adapter_options={"evidence_path": None}).status == "confirmed"


def test_multi_version_selects_full_path_not_first_source(tmp_path):
    h = Harness(tmp_path)
    old = copy.deepcopy(h.source)
    old["Id"] = "source-old"
    old["Origin"]["Directory"] = "电影/旧文件夹"
    h.detail["MediaSources"].insert(0, old)
    assert h.run().status == "confirmed"


def test_explicit_internal_probe_preserves_verified_public_identity(tmp_path):
    h = Harness(tmp_path)
    h.binding = replace(h.binding, file_probe_url="http://172.17.0.1:8097")

    def internal(request):
        h.file_calls.append(request)
        assert request.url.host == "172.17.0.1"
        assert request.headers["Host"] == "192.168.0.4:8097"
        assert request.url.path == httpx.URL(h.entry).path
        assert request.method == "HEAD" and "X-Emby-Token" not in request.headers
        return httpx.Response(302, headers={"Location": TARGET})

    h.file = internal
    assert h.run().status == "confirmed" and len(h.file_calls) == 1
    h.file_calls.clear()
    h.playback["MediaSources"][0]["Path"] = h.entry.replace("192.168.0.4", "evil.example")
    assert h.run().reason == "file_entry_identity_mismatch"
    assert not h.file_calls


def test_ambiguous_identical_path_cannot_confirm(tmp_path):
    h = Harness(tmp_path)
    old = copy.deepcopy(h.source)
    old["Id"] = "source-old"
    h.detail["MediaSources"].append(old)
    result = h.run()
    assert (result.status, result.reason) == ("pending", "source_ambiguous")
    assert not h.file_calls


@pytest.mark.parametrize("mutation,reason", [
    (lambda h: h.source["Origin"].pop("Directory"), "file_origin_missing"),
    (lambda h: h.source.pop("Origin"), "file_origin_missing"),
    (lambda h: h.source["Origin"].update(Directory="电影/其他片"), "source_missing"),
    (lambda h: h.source["Origin"].update(Directory="电影/../某片"), "invalid_source_path"),
    (lambda h: h.source["Origin"].update(FileName="../某片.strm"), "invalid_source_path"),
    (lambda h: h.source["Origin"].update(Drive="115"), "source_missing"),
    (lambda h: h.source.update(Size=len(RAW) + 1), "catalog_size_pending"),
    (lambda h: h.source.pop("Size"), "catalog_size_pending"),
    (lambda h: h.detail.update(ProviderIds={"Tmdb": "1"}), "work_identity_mismatch"),
    (lambda h: h.work.update(Type="BoxSet"), "work_identity_mismatch"),
    (lambda h: h.playback.update(MediaSources=[]), "selected_source_ambiguous"),
    (lambda h: h.playback["MediaSources"][0].update(Id="wrong-source"), "selected_source_ambiguous"),
    (lambda h: h.playback["MediaSources"][0].update(RequiredHttpHeaders={"Authorization": "private"}), "unsupported_file_headers"),
])
def test_missing_or_wrong_identity_stays_pending(tmp_path, mutation, reason):
    h = Harness(tmp_path)
    mutation(h)
    result = h.run()
    assert (result.status, result.reason) == ("pending", reason)
    assert not h.file_calls


@pytest.mark.parametrize("url", [
    "http://evil.example/f/999999/signature/电影/某片/某片.strm",
    "http://192.168.0.4:11580/f/999999/signature/电影/某片/某片.strm",
    "http://192.168.0.4:8097/anything/电影/某片/某片.strm",
    "http://192.168.0.4:8097/f/999999/signature/电影/其他/某片.strm",
    "http://user:pass@192.168.0.4:8097/f/999999/signature/电影/某片/某片.strm",
    "http://192.168.0.4:8097/f/999999/signature/电影/某片/某片.strm?forward=1",
])
def test_untrusted_playback_entry_never_receives_a_request(tmp_path, url):
    h = Harness(tmp_path)
    h.playback["MediaSources"][0]["Path"] = url
    assert h.run().reason == "file_entry_identity_mismatch"
    assert not h.file_calls


@pytest.mark.parametrize("status", [200, 301, 307, 401, 404, 500])
def test_non_302_entry_is_pending_and_not_followed(tmp_path, status):
    h = Harness(tmp_path)
    h.head_status = status
    assert h.run().reason == "file_entry_not_302"
    assert len(h.file_calls) == 1


def test_same_size_old_content_cannot_confirm(tmp_path):
    h = Harness(tmp_path)
    h.location = TARGET.replace("movie", "older")
    assert len(h.location) == len(TARGET)
    assert h.run().reason == "redirect_content_mismatch"


def test_file_changed_after_head_keeps_pending(tmp_path):
    h = Harness(tmp_path)
    reads = iter([RAW, RAW.replace(b"movie", b"older")])

    async def reader():
        return next(reads)

    assert h.run(reader=reader).reason == "local_content_mismatch"


def test_local_hash_mismatch_never_reads_cloud_catalog(tmp_path):
    h = Harness(tmp_path)
    (h.binding.local_root / h.expected.ref).write_bytes(RAW + b"\n")
    assert h.run().reason == "local_content_mismatch"
    assert len(h.cloud_calls) == 1 and not h.file_calls


@pytest.mark.parametrize("season,episode,end", [(0, 1, 1), (3, 2, 2), (1, 1, 2)])
def test_tv_season_specials_and_multi_episode_range(tmp_path, season, episode, end):
    h = Harness(tmp_path, kind="tv", season=season, episode=episode)
    h.detail["IndexNumberEnd"] = end
    h.expected = replace(h.expected, episode=end)
    assert h.run().status == "confirmed"
    assert not any(r.url.path == "/Users/user-id/Items/episode" for r in h.cloud_calls)


def test_series_number_cannot_substitute_another_season(tmp_path):
    h = Harness(tmp_path, kind="tv", season=2, episode=1)
    h.detail["ParentIndexNumber"] = 1
    assert h.run().reason == "source_missing"


@pytest.mark.parametrize("status", [401, 403, 429, 502])
def test_api_failure_stays_pending_and_exposes_only_safe_code(tmp_path, status):
    h = Harness(tmp_path)
    h.read_status = status
    result = h.run()
    assert (result.status, result.reason) == ("pending", f"http_{status}")
    assert result.retry_after == 45
    assert len(h.cloud_calls) == 2 and not h.file_calls
    assert "secret" not in str(result)


@pytest.mark.parametrize("mode,reason", [
    ("duplicate", "pagination_duplicate"), ("changed", "pagination_changed"),
    ("empty", "pagination_incomplete"), ("missing", "pagination_contract_missing"),
])
def test_partial_pages_never_publish_a_catalog(tmp_path, mode, reason):
    h = Harness(tmp_path)

    async def check():
        def transport(request):
            if request.url.path.endswith("AuthenticateByName"):
                return h.cloud(request)
            start = int(request.url.params["StartIndex"])
            total = 2 if not start or mode != "changed" else 3
            rows = [h.work] if not start or mode == "duplicate" else []
            value = {"Items": rows, "TotalRecordCount": total}
            if mode == "missing":
                value.pop("TotalRecordCount")
            return httpx.Response(200, json=value)

        async with DrivembyClient(transport=httpx.MockTransport(transport), page_size=1) as client:
            await client.authenticate("user", "password")
            with pytest.raises(DrivembyError, match=reason):
                await client.catalog(422803, "movie")

    asyncio.run(check())


def test_multiple_pages_finish_before_details(tmp_path):
    h = Harness(tmp_path)
    first = copy.deepcopy(h.work)
    first["Id"] = "old-work"

    async def check():
        def transport(request):
            if request.url.path == "/Users/user-id/Items":
                start = int(request.url.params["StartIndex"])
                return httpx.Response(200, json={"Items": [first if start == 0 else h.work], "TotalRecordCount": 2})
            if request.url.path.endswith("/Items/old-work"):
                item = copy.deepcopy(h.detail)
                item["Id"] = "old-work"
                item["MediaSources"][0]["Origin"]["Directory"] = "旧片目录"
                return httpx.Response(200, json=item)
            return h.cloud(request)

        async with DrivembyClient(transport=httpx.MockTransport(transport), page_size=1) as client:
            await client.authenticate("user", "password")
            files = await client.catalog(422803, "movie")
            assert len(files) == 2 and files[0].ref != files[1].ref

    asyncio.run(check())


@pytest.mark.parametrize("url", ["http://drivemby.com", "https://example.com", "https://drivemby.com/console",
                                  "https://user:pass@drivemby.com", "https://drivemby.com?token=secret"])
def test_connection_credentials_only_go_to_official_https(url):
    with pytest.raises(DrivembyError):
        DrivembyClient(url)


def test_network_error_does_not_leak_url_or_retry_login():
    calls = []

    def fail(request):
        calls.append(request)
        raise httpx.ConnectError("secret-url", request=request)

    async def check():
        async with DrivembyClient(transport=httpx.MockTransport(fail)) as client:
            with pytest.raises(DrivembyError, match="^network_unavailable$"):
                await client.authenticate("user", "password")
        assert client.token == "" and client.user_id == ""

    asyncio.run(check())
    assert len(calls) == 1


@pytest.mark.parametrize("ref", ["../outside.strm", "/media/file.strm", "电影//file.strm", "电影/./file.strm", "电影/evil\n.strm"])
def test_receipt_path_must_stay_in_binding(tmp_path, ref):
    h = Harness(tmp_path)
    h.expected = replace(h.expected, ref=ref)
    assert h.run().status == "pending"
    assert not h.file_calls


def test_reader_rejects_file_or_parent_symlinks(tmp_path):
    h = Harness(tmp_path)
    target = h.binding.local_root / h.expected.ref
    outside = tmp_path / "outside.strm"
    outside.write_bytes(RAW)
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(DrivembyError, match="file_path_unsafe"):
        read_strm(h.binding, h.expected)


def test_write_receipt_does_not_backfill_legacy_hash(tmp_path):
    h = Harness(tmp_path)
    task = {"id": "task", "tmdb_id": 422803, "media_kind": "movie",
            "local_strm_path": str(h.binding.local_root / h.expected.ref), "strm_written_at": h.expected.written_at}
    with pytest.raises(DrivembyError, match="invalid_expected_file"):
        FileExpectation.from_task(task, h.binding)
    task["strm_expected_sha256"] = digest(RAW)
    assert FileExpectation.from_task(task, h.binding) == h.expected
    other = replace(h.expected, source_id="another-nas")
    assert h.run().status == "confirmed"
    with pytest.raises(DrivembyError, match="invalid_expected_file"):
        other.validate(h.binding)


def agent_direct(h):
    """Keep all outbound requests inside the two explicitly injected transports."""
    h.binding = replace(h.binding, entry_mode="agent-direct",
                        file_probe_url="http://172.17.0.1:18097")
    h.playback_by_source = {"source-new": copy.deepcopy(h.playback["MediaSources"][0])}
    h.location = RAW.decode()

    def private_agent(request):
        h.file_calls.append(request)
        assert request.method == "HEAD"
        assert request.url.host == "172.17.0.1" and request.url.port == 18097
        assert request.url.params == httpx.QueryParams()
        assert any(request.url.path == httpx.URL(source["Path"]).path
                   and request.headers["Host"] == urlsplit(source["Path"]).netloc
                   for source in h.playback_by_source.values())
        assert all(name not in request.headers for name in
                   ("X-Emby-Token", "Authorization", "Cookie"))
        return httpx.Response(h.head_status, headers={"Location": h.location})

    h.file = private_agent
    return h


def add_agent_line(h, source_id, origin="http://192.168.0.4:8097"):
    source = copy.deepcopy(h.source)
    source["Id"] = source_id
    h.detail["MediaSources"].append(source)
    h.playback_by_source[source_id] = {
        "Id": source_id,
        "Path": origin + "/f/9999999999/signature-" + source_id + "/" + quote(h.expected.ref),
    }
    return source


def test_agent_direct_confirms_private_raw_strm_proof_without_resolving_playback(tmp_path, monkeypatch):
    from app.services.pan115 import Pan115Client

    async def forbid_115(*_args, **_kwargs):
        pytest.fail("observation must never resolve a 115 download")

    monkeypatch.setattr(Pan115Client, "direct_link", forbid_115)
    h = agent_direct(Harness(tmp_path))
    result = h.run().to_dict()
    assert (result["status"], result["reason"]) == ("confirmed", "file_evidence_matches")
    assert result["entry_mode"] == "agent-direct"
    assert result["proof"] == "agent-raw-strm"
    assert result["public_playback_verified"] is False
    assert result["followed_redirect"] is False and result["task_state_changed"] is False
    assert len(h.file_calls) == 1
    assert all(request.url.host == "drivemby.com" for request in h.cloud_calls)
    assert all("/redirect" not in request.url.path for request in h.cloud_calls + h.file_calls)
    assert "private-cloud-token" not in json.dumps(result)
    assert "private" not in json.dumps(result)


def test_agent_direct_lan_wan_lines_only_probe_verified_lan_authority(tmp_path):
    h = agent_direct(Harness(tmp_path))
    add_agent_line(h, "source-a-wan", "https://drivemby.fn.250410.xyz")
    result = h.run()
    assert result.status == "confirmed" and result.media_source_id == "source-new"
    assert len(h.file_calls) == 1
    assert h.file_calls[0].headers["Host"] == "192.168.0.4:8097"
    selected = [request.url.params["MediaSourceId"] for request in h.cloud_calls
                if request.url.path.endswith("PlaybackInfo")]
    assert selected == ["source-a-wan", "source-new"]


def test_agent_direct_same_lan_duplicates_require_every_agent_token_and_choose_stably(tmp_path):
    h = agent_direct(Harness(tmp_path))
    add_agent_line(h, "source-aa")
    result = h.run()
    assert result.status == "confirmed" and result.media_source_id == "source-aa"
    assert len(h.file_calls) == 2
    assert "signature-source-aa" in h.file_calls[0].url.path
    assert "/signature/" in h.file_calls[1].url.path


def test_agent_direct_duplicate_different_raw_contents_cannot_confirm(tmp_path):
    h = agent_direct(Harness(tmp_path))
    add_agent_line(h, "source-aa")
    original = h.file

    def different_content(request):
        response = original(request)
        if "/signature/" in request.url.path:
            response.headers["Location"] = RAW.decode().replace("movie", "older")
        return response

    h.file = different_content
    result = h.run()
    assert (result.status, result.reason) == ("pending", "redirect_content_mismatch")
    assert len(h.file_calls) == 2
    assert not result.media_source_id


@pytest.mark.parametrize("origin", ["http://192.168.0.4:8097", "https://drivemby.fn.250410.xyz"])
def test_agent_direct_duplicate_size_conflict_fails_before_any_probe(tmp_path, origin):
    h = agent_direct(Harness(tmp_path))
    add_agent_line(h, "source-aa", origin)["Size"] += 1
    result = h.run()
    assert (result.status, result.reason) == ("pending", "catalog_size_pending")
    assert not h.file_calls
    assert not any(request.url.path.endswith("PlaybackInfo") for request in h.cloud_calls)


def test_agent_direct_same_file_from_different_media_identity_cannot_merge(tmp_path):
    h = agent_direct(Harness(tmp_path))
    second_work = {**h.work, "Id": "second-work"}
    second_detail = copy.deepcopy(h.detail)
    second_detail["Id"] = "second-work"
    second_detail["MediaSources"][0]["Id"] = "second-source"
    original = h.cloud

    def two_media(request):
        if request.url.path == "/Users/user-id/Items":
            h.cloud_calls.append(request)
            return httpx.Response(200, json={"Items": [h.work, second_work], "TotalRecordCount": 2})
        if request.url.path == "/Users/user-id/Items/second-work":
            h.cloud_calls.append(request)
            return httpx.Response(200, json=second_detail)
        return original(request)

    h.cloud = two_media
    result = h.run()
    assert (result.status, result.reason) == ("pending", "source_ambiguous")
    assert not h.file_calls


@pytest.mark.parametrize("explicit_entry_port", [False, True])
def test_agent_direct_https_default_443_public_entry_identity_is_equivalent(tmp_path, explicit_entry_port):
    h = agent_direct(Harness(tmp_path))
    h.binding = replace(h.binding, file_base_url="https://drivemby.fn.250410.xyz")
    origin = "https://drivemby.fn.250410.xyz" + (":443" if explicit_entry_port else "")
    h.playback_by_source["source-new"]["Path"] = origin + httpx.URL(h.entry).raw_path.decode()
    assert h.run().status == "confirmed"
    assert len(h.file_calls) == 1


def test_agent_direct_default_port_redirect_origin_does_not_rewrite_raw_content(tmp_path):
    h = agent_direct(Harness(tmp_path))
    h.binding = replace(h.binding, redirect_from="https://media.fn.250410.xyz",
                        redirect_to="https://media.fn.250410.xyz:443")
    raw = RAW.replace(b"http://172.17.0.1:11580", b"https://media.fn.250410.xyz:443")
    (h.binding.local_root / h.expected.ref).write_bytes(raw)
    h.expected = replace(h.expected, sha256=digest(raw))
    h.source["Size"] = len(raw)
    h.location = raw.decode()
    assert h.run().status == "confirmed"


def test_gateway_https_default_port_preserves_literal_rewritten_location(tmp_path):
    h = Harness(tmp_path)
    h.binding = replace(h.binding, redirect_to="https://media.fn.250410.xyz")
    h.location = RAW.decode().replace("http://172.17.0.1:11580", "https://media.fn.250410.xyz")
    assert h.run().status == "confirmed"
    assert h.binding.redirect_target(RAW) == h.location


def test_agent_direct_does_not_mistake_final_cdn_redirect_for_raw_file_evidence(tmp_path):
    h = agent_direct(Harness(tmp_path))
    h.location = "https://cdn.invalid/video"
    assert h.run().reason == "redirect_content_mismatch"
    assert len(h.file_calls) == 1


def test_agent_direct_no_matching_lan_authority_cannot_confirm(tmp_path):
    h = agent_direct(Harness(tmp_path))
    h.playback_by_source["source-new"]["Path"] = h.entry.replace("http://192.168.0.4:8097",
                                                                               "https://drivemby.fn.250410.xyz")
    add_agent_line(h, "source-wan", "https://drivemby.fn.250410.xyz:443")
    assert h.run().reason == "file_entry_identity_mismatch"
    assert not h.file_calls


def test_agent_direct_real_size_evidence_is_unchanged_and_revalidated(tmp_path):
    h = agent_direct(Harness(tmp_path))
    target, active, _value, options = activate_video_size(h, tmp_path)
    h.location = target.read_text()
    before_pointer = active.read_bytes()
    before_strm = target.read_bytes()
    before_mtime = target.stat().st_mtime_ns
    result = h.run(adapter_options=options)
    assert result.status == "confirmed"
    assert active.read_bytes() == before_pointer
    assert target.read_bytes() == before_strm
    assert target.stat().st_mtime_ns == before_mtime


def test_gateway_observation_output_does_not_claim_public_playback_verification(tmp_path):
    result = Harness(tmp_path).run().to_dict()
    assert result["entry_mode"] == "gateway"
    assert result["proof"] == "gateway-redirect"
    assert result["public_playback_verified"] is False


def test_agent_direct_explicit_zero_port_does_not_match_https_default(tmp_path):
    h = agent_direct(Harness(tmp_path))
    h.binding = replace(h.binding, file_base_url="https://drivemby.fn.250410.xyz")
    h.playback_by_source["source-new"]["Path"] = (
        "https://drivemby.fn.250410.xyz:0" + httpx.URL(h.entry).raw_path.decode()
    )
    result = h.run()
    assert result.status == "pending"
    assert not h.file_calls
