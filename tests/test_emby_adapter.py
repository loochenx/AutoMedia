import asyncio
import copy
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from app.services.agent_playback import AgentPlaybackConfig, AgentPlaybackService
from app.services.emby_adapter import EmbyAdapter, candidate_pair


LAN = "192.168.0.4:8097"
PUBLIC = "drivemby.fn.250410.xyz"
AGENT = "http://172.17.0.1:18097"
REF = "TV/a.strm"
FILE = "/f/1900000000/agent-token/TV/a.strm"
RAW = b"http://172.17.0.1:11580/redirect?path=a&sig=signed\n"


def sources():
    common = {"Origin": {"Drive": "NAS", "Directory": "/TV", "FileName": "a.strm"},
              "Container": "strm", "Size": 123456, "MediaStreams": [], "Protocol": "Http"}
    return [{**copy.deepcopy(common), "Id": "lan-id", "Name": "局域网 · a.strm"},
            {**copy.deepcopy(common), "Id": "wan-id", "Name": "外网 · a.strm"}]


class Fixture:
    def __init__(self):
        self.calls = []
        self.agent_calls = []
        self.reads = []
        self.raw = RAW
        self.lines = sources()
        self.refusal = None
        self.agent_refusal = None
        self.foreign_wan = False

    async def read(self, ref):
        self.reads.append(ref)
        assert ref == REF
        return self.raw

    def cloud(self, request):
        self.calls.append(request)
        assert request.url.host == "drivemby.com" and request.url.scheme == "https"
        assert "cookie" not in request.headers and "x-forwarded-for" not in request.headers
        if self.refusal:
            return httpx.Response(self.refusal, json={"error": {"code": "refused"}}, headers={"retry-after": "12"})
        path = request.url.path
        if path.endswith("AuthenticateByName"):
            return httpx.Response(200, json={"AccessToken": "cloud-token", "User": {"Id": "u"}},
                                  headers={"set-cookie": "must-not-leak=secret"})
        if path.endswith("ServerDomains"):
            return httpx.Response(200, json={"ok": True, "data": [{"url": "https://drivemby.com"}]})
        if path.endswith("PlaybackInfo"):
            selected = request.url.params.get("MediaSourceId")
            if request.method == "POST" and request.content:
                selected = json.loads(request.content).get("MediaSourceId", selected)
            rows = []
            for src in self.lines:
                if selected and selected != src["Id"]:
                    continue
                origin = "http://" + LAN if src["Id"] == "lan-id" else "https://" + PUBLIC
                file = FILE + ("-foreign" if self.foreign_wan and src["Id"] == "wan-id" else "")
                rows.append({**copy.deepcopy(src), "Path": origin + file, "DirectStreamUrl": origin + file})
            return httpx.Response(200, json={"PlaySessionId": "real-session", "MediaSources": rows})
        if path.endswith("/Items/i"):
            return httpx.Response(200, json={"Id": "i", "MediaSources": copy.deepcopy(self.lines), "MediaSourceCount": len(self.lines)},
                                  headers={"etag": '"cloud-version"'})
        if path.endswith("/Items") or path.endswith("/Episodes"):
            return httpx.Response(200, json={"Items": [{"Id": "i", "MediaSources": copy.deepcopy(self.lines)}], "TotalRecordCount": 1})
        return httpx.Response(204)

    def private_agent(self, request):
        self.agent_calls.append(request)
        assert request.method == "HEAD" and request.url.host == "172.17.0.1"
        assert "authorization" not in request.headers and "x-emby-token" not in request.headers
        return httpx.Response(self.agent_refusal or 302, headers={"location": RAW.decode().strip()})


@asynccontextmanager
async def clients(fixture):
    async def resolver(*args):
        pytest.fail("control-plane proof reached media/115 resolution")

    service = AgentPlaybackService(AgentPlaybackConfig(AGENT, PUBLIC, LAN, ("http://172.17.0.1:11580",)),
                                   resolver=resolver, transport=httpx.MockTransport(fixture.private_agent))
    service.emby = EmbyAdapter(LAN, PUBLIC, AGENT, transport=httpx.MockTransport(fixture.cloud),
                               agent_transport=httpx.MockTransport(fixture.private_agent), read_strm=fixture.read)
    async with service.app.router.lifespan_context(service.app):
        transport = httpx.ASGITransport(app=service.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://" + LAN,
                                    headers={"X-Emby-Token": "owner-one"}) as client:
            yield service, client


def run(coro):
    return asyncio.run(coro)


def test_verified_detail_collapses_only_access_lines_and_keeps_real_source_id():
    f = Fixture()

    async def exercise():
        async with clients(f) as (service, client):
            data = (await client.get("/emby/Users/u/Items/i")).json()
            assert data["MediaSourceCount"] == 1
            assert [(s["Id"], s["Name"]) for s in data["MediaSources"]] == [("lan-id", "a.strm")]
            assert len(f.calls) == 3 and len(f.agent_calls) == 2 and f.reads == [REF, REF]
            assert {r.headers["host"] for r in f.agent_calls} == {LAN, PUBLIC}
            assert service.emby.proofs
            await client.get("/emby/Users/u/Items/i")
            assert len(f.calls) == 4 and len(f.agent_calls) == 2
        assert not service.emby.proofs and service.emby.client is None

    run(exercise())


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("selected", ["lan-id", "wan-id"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_fresh_playback_keeps_session_selected_id_ua_and_uses_ingress_origin(public, selected, method):
    f = Fixture()

    async def exercise():
        async with clients(f) as (_, client):
            params = {"UserId": "u", "MediaSourceId": selected, "PlaybackUserAgent": "Rex/actual"}
            origin = "https://" + PUBLIC if public else "http://" + LAN
            response = await client.request(method, origin + "/emby/Items/i/PlaybackInfo",
                                            params=params if method == "GET" else None,
                                            json=params if method == "POST" else None)
            assert response.status_code == 200
            data = response.json()
            assert data["PlaySessionId"] == "real-session"
            assert len(data["MediaSources"]) == 1
            source = data["MediaSources"][0]
            assert source["Id"] == selected
            assert source["Path"] == source["DirectStreamUrl"] == origin + FILE
            assert f.calls[0].url.params.get("PlaybackUserAgent") == ("Rex/actual" if method == "GET" else None)
            if method == "POST":
                assert json.loads(f.calls[0].content) == params
            assert len(f.agent_calls) == 2

    run(exercise())


@pytest.mark.parametrize("mutation", ["agent_refused", "changed_file", "different_token", "different_size", "extra_nas", "different_metadata"])
def test_uncertain_or_distinct_sources_never_get_hidden(mutation):
    f = Fixture()
    if mutation == "agent_refused":
        f.agent_refusal = 403
    elif mutation == "changed_file":
        async def changed(ref):
            f.reads.append(ref)
            return RAW if len(f.reads) == 1 else b"changed"
        f.read = changed
    elif mutation == "different_token":
        f.foreign_wan = True
    elif mutation == "different_size":
        f.lines[1]["Size"] += 1
    elif mutation == "extra_nas":
        f.lines.append({**copy.deepcopy(f.lines[0]), "Id": "second-nas"})
    elif mutation == "different_metadata":
        f.lines[1]["Origin"]["DeviceId"] = "different-nas"

    async def exercise():
        async with clients(f) as (service, client):
            response = await client.get("/emby/Users/u/Items/i")
            assert response.status_code == 200
            assert len(response.json()["MediaSources"]) == len(f.lines)
            assert not service.emby.proofs

    run(exercise())


def test_lists_never_trigger_per_item_network_work_and_positive_proofs_are_owner_scoped():
    f = Fixture()

    async def exercise():
        async with clients(f) as (_, client):
            data = (await client.get("/emby/Users/u/Items")).json()
            assert len(data["Items"][0]["MediaSources"]) == 2 and len(f.calls) == 1 and not f.reads
            await client.get("/emby/Users/u/Items/i")
            calls = len(f.calls)
            data = (await client.get("/emby/Users/u/Items")).json()
            assert len(data["Items"][0]["MediaSources"]) == 1 and len(f.calls) == calls + 1
            data = (await client.get("/emby/Users/u/Items", headers={"X-Emby-Token": "different-owner"})).json()
            assert len(data["Items"][0]["MediaSources"]) == 2

    run(exercise())


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_cloud_auth_errors_pass_through_without_local_probes(status):
    f = Fixture()
    f.refusal = status

    async def exercise():
        async with clients(f) as (_, client):
            r = await client.get("/emby/Users/u/Items/i")
            assert r.status_code == status and r.json() == {"error": {"code": "refused"}}
            assert r.headers["retry-after"] == "12"
            assert not f.agent_calls and not f.reads

    run(exercise())


def test_login_progress_body_and_tokens_are_transparent_but_cookies_and_proxy_headers_are_not():
    f = Fixture()

    async def exercise():
        async with clients(f) as (_, client):
            body = {"Username": "owner@example.test", "Pw": "existing-password"}
            r = await client.post("/emby/Users/AuthenticateByName", json=body,
                                  headers={"Cookie": "admin=must-not-forward", "X-Forwarded-For": "spoof"})
            assert r.json()["AccessToken"] == "cloud-token" and "set-cookie" not in r.headers
            assert json.loads(f.calls[-1].content) == body
            progress = {"ItemId": "i", "MediaSourceId": "wan-id", "PlaySessionId": "real-session", "PositionTicks": 1234}
            r = await client.post("/emby/Sessions/Playing/Progress", json=progress)
            assert r.status_code == 204 and json.loads(f.calls[-1].content) == progress
            assert f.calls[-1].headers["x-emby-token"] == "owner-one"

    run(exercise())


@pytest.mark.parametrize("path", ["/emby/agent/v1/heartbeat", "/emby/partner/v1/accounts", "/emby/ui/api/config",
                                  "/emby/api/v1/settings", "/emby/https://evil.test", "/emby//evil.test/Items"])
def test_non_library_and_arbitrary_targets_are_never_forwarded(path):
    f = Fixture()

    async def exercise():
        async with clients(f) as (_, client):
            r = await client.post(path, json={})
            assert r.status_code == 404 and not f.calls

    run(exercise())


def test_invalid_host_wrong_method_encoded_path_and_large_body_do_not_reach_cloud():
    f = Fixture()

    async def exercise():
        async with clients(f) as (_, client):
            assert (await client.get("/emby/Users/u/Items", headers={"host": "evil.test"})).status_code == 421
            assert (await client.delete("/emby/Users/u/Items")).status_code == 405
            assert (await client.get("/emby/Users/u/Items/%69")).status_code == 400
            assert (await client.post("/emby/Users/AuthenticateByName", content=b"x" * (1024 * 1024 + 1))).status_code == 413
            assert not f.calls

    run(exercise())


def test_server_domains_keeps_clients_on_adapter_instead_of_silently_bypassing_it():
    f = Fixture()

    async def exercise():
        async with clients(f) as (_, client):
            data = (await client.get("/emby/System/Ext/ServerDomains")).json()
            assert data == {"ok": True, "data": [{"name": "局域网", "url": "http://" + LAN + "/emby"},
                                                    {"name": "外网", "url": "https://" + PUBLIC + "/emby"}]}

    run(exercise())


@pytest.mark.parametrize("field,value", [("Directory", "../outside"), ("FileName", "../a.strm"), ("Drive", "115")])
def test_source_identity_rejects_traversal_and_non_nas(field, value):
    rows = sources()
    for row in rows:
        row["Origin"][field] = value
    assert candidate_pair(rows) is None


def test_different_physical_files_are_preserved_even_with_equal_size_and_quality():
    f = Fixture()
    f.lines[1]["Origin"]["FileName"] = "other.strm"
    f.lines[1]["Name"] = "外网 · other.strm"

    async def exercise():
        async with clients(f) as (_, client):
            data = (await client.get("/emby/Users/u/Items/i")).json()
            assert len(data["MediaSources"]) == 2 and not f.reads and not f.agent_calls

    run(exercise())


def test_rate_budget_is_bounded_and_rejects_before_forwarding_login():
    f = Fixture()

    async def exercise():
        async with clients(f) as (service, client):
            for _ in range(12):
                assert (await client.post("/emby/Users/AuthenticateByName", json={})).status_code == 200
            assert (await client.post("/emby/Users/AuthenticateByName", json={})).status_code == 429
            assert len(f.calls) == 12
            for i in range(5000):
                service.emby.admit(str(i), False)
            assert len(service.emby.budgets) == 4096

    run(exercise())


@pytest.mark.parametrize("kind", ["timeout", "bad_json", "large_json"])
def test_cloud_failures_are_safe_and_original_responses_are_closed(kind):
    from app.services import emby_adapter

    f = Fixture()
    seen = []

    def cloud(request):
        if kind == "timeout":
            raise httpx.ReadTimeout("credential-bearing-url-must-not-escape")
        response = httpx.Response(200, content=b"invalid" if kind == "bad_json" else b"x" * (emby_adapter.MAX_JSON + 1),
                                  headers={"content-type": "application/json"})
        seen.append(response)
        return response

    f.cloud = cloud

    async def exercise():
        async with clients(f) as (_, client):
            r = await client.get("/emby/Users/u/Items/i")
            assert r.status_code == (504 if kind == "timeout" else 502)
            assert "credential" not in r.text and "invalid" not in r.text
        assert all(r.is_closed for r in seen)

    run(exercise())


def test_external_subtitle_and_artwork_use_selected_ingress_but_foreign_hosts_are_not_rewritten():
    adapter = EmbyAdapter(LAN, PUBLIC, AGENT)
    subtitle = "http://" + LAN + "/f/1900000000/subtitle-token/TV/a.ass"
    assert adapter.agent_location(subtitle, "https://" + PUBLIC) == "https://" + PUBLIC + "/f/1900000000/subtitle-token/TV/a.ass"
    for url in ("https://foreign.test" + FILE, "http://" + LAN + "/ui/api/config", "http://" + LAN + FILE + "?token=other"):
        assert adapter.agent_location(url, "https://" + PUBLIC) == url


def test_route_specific_subtitle_urls_do_not_create_a_fake_second_file_version():
    rows = sources()
    for index, row in enumerate(rows):
        row["MediaStreams"] = [{"Index": 1, "Codec": "ass", "Language": "chi", "IsExternal": True,
                                "Path": ("http://" + LAN if index == 0 else "https://" + PUBLIC) + FILE + ".ass"}]
    assert candidate_pair(rows) is not None
    rows[1]["MediaStreams"][0]["Language"] = "eng"
    assert candidate_pair(rows) is None


def test_missing_or_null_stream_metadata_keeps_valid_sources_usable():
    f = Fixture()
    for row in f.lines:
        row["MediaStreams"] = None

    async def exercise():
        async with clients(f) as (_, client):
            assert len((await client.get("/emby/Users/u/Items/i")).json()["MediaSources"]) == 1

    run(exercise())


def test_cancelled_json_read_closes_the_upstream_response():
    f = Fixture()
    entered = asyncio.Event()

    class Blocking(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b"{}"

        async def aclose(self):
            self.closed = True

    stream = Blocking()
    f.cloud = lambda _: httpx.Response(200, stream=stream, headers={"content-type": "application/json"})

    async def exercise():
        async with clients(f) as (_, client):
            task = asyncio.create_task(client.get("/emby/Users/u/Items/i"))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert stream.closed

    run(exercise())


def test_unstarted_stream_closes_on_immediate_disconnect():
    from app.services.emby_adapter import _UpstreamStream

    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            await asyncio.Event().wait()
            yield b"unreachable"

        async def aclose(self):
            self.closed = True

    async def exercise():
        stream = Stream()
        response = _UpstreamStream(httpx.Response(200, stream=stream), {})

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        await response({"type": "http", "asgi": {"spec_version": "2.0"}}, receive, send)
        assert stream.closed

    run(exercise())


def test_old_positive_proof_cannot_hide_or_rename_a_moved_source_in_lists():
    f = Fixture()

    async def exercise():
        async with clients(f) as (_, client):
            await client.get("/emby/Users/u/Items/i")
            for row in f.lines:
                row["Origin"]["Directory"] = "/other-folder"
            data = (await client.get("/emby/Users/u/Items")).json()
            rows = data["Items"][0]["MediaSources"]
            assert len(rows) == 2
            assert [r["Name"] for r in rows] == ["局域网 · a.strm", "外网 · a.strm"]

    run(exercise())
