"""One scoped receipt is never interchangeable with one 115 file or one episode."""

import asyncio
from uuid import uuid4

import httpx
import pytest

from app.application import transfer_observations as service
from app.services import bounded_transfer_status as bounded
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115RequestCoordinator,
    Pan115TransientError,
)
from test_pan115_guard import database
from test_pipeline_delivery_transfer import (
    _engine,
    _ready_task,
    _enable_new_policy,
    _client,
    _context,
    _install_provider,
)

T = "2026-12-23T05:00:00+00:00"
S = bounded.Match("share", "r-1", "alpha", "333", T)
O = bounded.Match("magnet", "task-5", "a" * 40, "333", T)


def share(**changes):
    return {
        "id": "r-1",
        "share_code": "alpha",
        "cid": "333",
        "create_time": T,
        "status": "2",
        **changes,
    }


def offline(**changes):
    return {
        "task_id": "task-5",
        "info_hash": "a" * 40,
        "wp_path_id": "333",
        "add_time": T,
        "status": "2",
        **changes,
    }


def pg(*rows):
    return {"state": True, "data": list(rows), "count": len(rows)}


def off(*rows):
    return {"state": True, "tasks": list(rows), "page": 1, "page_count": 1}


@pytest.mark.parametrize(
    "match,data,result",
    [
        (S, pg(share()), "completed"),
        (O, off(offline()), "completed"),
        (S, pg(share(status=1)), "processing"),
        (O, off(offline(status=12)), "processing"),
        (S, pg(share(status=3)), "failed"),
        (O, off(offline(status=9)), "failed"),
        (S, pg(share(status="not completed")), "unconfirmed"),
        (O, off(offline(status=3)), "unconfirmed"),
        (S, pg(share(id="other")), "unconfirmed"),
        (S, pg(share(cid="other")), "unconfirmed"),
        (O, off(offline(wp_path_id="334")), "unconfirmed"),
        (S, pg(), "unconfirmed"),
        (O, off(offline(add_time="2026-10-28T02:05:11Z")), "unconfirmed"),
        (S, pg(share(create_time=None, updated_at=T)), "unconfirmed"),
        (S, pg(share(share_code="wrong")), "unconfirmed"),
        (O, off(offline(info_hash="b" * 40)), "unconfirmed"),
        (S, pg(share(), share()), "unconfirmed"),
        (S, pg(share(data={"receiveId": "another"})), "unconfirmed"),
        (O, off(offline(), offline(task_id="unrelated", id="other", status=9)), "completed"),
        (S, pg(*(share() for _ in range(bounded.LIMIT + 1))), "unconfirmed"),
        (bounded.Match("share", "", "alpha", "333", T), pg(share()), "unconfirmed"),
        (
            bounded.Match("share", "", "alpha", "333", T),
            {**pg(share()), "count": 90},
            "unconfirmed",
        ),
        (
            bounded.Match("magnet", "a" * 40, "a" * 40, "333", T),
            {**off(offline()), "page_count": 20},
            "unconfirmed",
        ),
        (S, pg(share(status=True)), "unconfirmed"),
        (O, off(offline(status=False)), "unconfirmed"),
        (O, {**off(offline()), "page": 2}, "unconfirmed"),
        (S, {**pg(share()), "offset": 1}, "unconfirmed"),
    ],
)
def test_one_page_requires_positive_evidence(match, data, result):
    assert bounded.page_result(data, match) == result


def test_account_identity_is_not_a_drive_label_or_session():
    assert bounded.account_key("UID=1234_A1_x; CID=one") == bounded.account_key(
        "CID=two; UID=1234_B1_y"
    )
    assert bounded.account_key("UID=1234") != bounded.account_key("UID=4567")
    for bad in (None, "CID=a", "UID=a", "UID=12; UID=12", "UID=12; UID=99", "UID=;"):
        assert bounded.account_key(bad) is None


def setup_case(monkeypatch, tmp_path):
    conn, engine = _engine(tmp_path)
    client = _client()
    cookie = "UID=4512_A1_test"
    client._browser_headers = lambda: {}
    client.cookie = cookie
    client.instance_id = "drive-a"
    engine.drive_repo.add(
        {"id": "drive-a", "name": "test", "kind": "pan115", "configs": {"cookie": cookie}}
    )
    task = _ready_task(engine, "shorts", "https://115cdn.com/s/testsource")
    _enable_new_policy(engine, task["id"])
    _install_provider(monkeypatch, engine, client, _context())
    client.offload.return_value = {
        "type": "share",
        "accepted": True,
        "provider_state": "pending",
        "target_cid": "incoming",
        "provider_receive_id": "receipt",
    }
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    assert client.offload.await_count == 1
    return conn, task["id"], client


def test_real_sql_one_intent_double_click_reload_and_evidence(monkeypatch, tmp_path):
    conn, tid, client = setup_case(monkeypatch, tmp_path)
    calls = []

    async def fake(method, url, **kwargs):
        assert (
            method == "GET"
            and url.endswith("/history/receive_list")
            and kwargs["follow_redirects"] is False
        )
        assert (
            kwargs["params"] == {"offset": "0", "limit": "20"} and kwargs["kind"] == "observation"
        )
        kwargs["authorize_send"]()
        calls.append(1)
        at = conn.execute("select attempt_at from transfer_request_evidence").fetchone()[0]
        return httpx.Response(
            200,
            json=pg(share(id="receipt", share_code="testsource", cid="incoming", create_time=at)),
        )

    client._request = fake
    key = service.view(conn, tid)["scopeKey"]
    assert key
    before = tuple(conn.execute("SELECT * FROM transfer_request_evidence").fetchone())
    op = str(uuid4())

    async def run():
        async def call():
            return await service.check(conn, tid, key, op, lambda _: (None, client))

        a, b = await asyncio.gather(call(), call())
        assert (a["confirmed"], b["confirmed"]) == ("completed", "completed")
        assert (await service.check(conn, tid, key, str(uuid4()), lambda _: (None, client)))[
            "availability"
        ] == "resolved"

    asyncio.run(run())
    assert calls == [1] and service.view(conn, tid)["confirmed"] == "completed"
    assert tuple(conn.execute("SELECT * FROM transfer_request_evidence").fetchone()) == before
    assert conn.execute("SELECT COUNT(*) FROM transfer_observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    "change",
    [
        "legacy",
        "account",
        "ref",
        "source",
        "selection",
        "time",
        "target",
        "kind",
        "membership",
        "task_drive",
    ],
)
def test_stale_click_cannot_query_original(monkeypatch, tmp_path, change):
    conn, task, client = setup_case(monkeypatch, tmp_path)
    key = service.view(conn, task)["scopeKey"]
    assert key
    updates = {
        "legacy": "UPDATE transfer_request_evidence SET account_key=NULL",
        "account": """UPDATE cloud_drive_config SET value='UID=9931_A_test' WHERE key='cookie'""",
        "ref": "UPDATE transfer_request_evidence SET provider_ref='other'",
        "source": "UPDATE transfer_job SET url='https://115cdn.com/s/other'",
        "selection": "UPDATE transfer_job SET selected_file_ids_json='[123]'",
        "time": "UPDATE transfer_job SET submitted_at='2026-01-01'",
        "target": "UPDATE transfer_job SET provider_target_cid='other'",
        "kind": "UPDATE transfer_job SET transfer_type='ed2k'",
        "membership": "DELETE FROM transfer_job_task",
        "task_drive": "UPDATE pipeline_task SET cloud_drive_id='other'",
    }
    with conn:
        conn.execute(updates[change])
    with pytest.raises(service.ScopeChanged):
        asyncio.run(
            service.check(
                conn,
                task,
                key,
                str(uuid4()),
                lambda _: pytest.fail("shouldn't resolve credentials"),
            )
        )
    assert not conn.execute("SELECT 1 FROM transfer_observation").fetchone()
    conn.close()


def test_account_budget_survives_crash_and_later_unknown_preserves_proof(monkeypatch, tmp_path):
    conn, task, _ = setup_case(monkeypatch, tmp_path)
    s = service._scope(conn, task)
    now = service.time.time()
    assert s
    with conn:
        conn.execute(
            "INSERT INTO transfer_observation VALUES(?,?,?,?,?,'processing',?)",
            ("first", s.key, task, s.account, now - 24000, now - 23999),
        )
        conn.execute(
            "INSERT INTO transfer_observation VALUES(?,?,?,?,?,'checking',NULL)",
            ("second", s.key, task, s.account, now - 300),
        )
    v = service.view(conn, task)
    assert (v["latest"], v["confirmed"], v["availability"]) == (
        "unconfirmed",
        "processing",
        "cooldown",
    )
    assert v["confirmedAt"] and v["confirmedAt"] < v["checkedAt"]


@pytest.mark.parametrize("status", [405, 429, 503])
def test_transport_consumes_one_guarded_call_with_no_retry(monkeypatch, tmp_path, status):
    conn = database(tmp_path)
    calls = []

    async def run():
        guard = Pan115RequestCoordinator("account-a", conn)

        async def op():
            calls.append(1)
            return httpx.Response(
                status, request=httpx.Request("GET", "https://webapi.115.com/history/receive_list")
            )

        with pytest.raises(Pan115CircuitOpenError if status != 503 else Pan115TransientError):
            await guard.execute(op, kind="observation", authenticated=True, bypass_cache=True)
        if status != 503:
            with pytest.raises(Pan115CircuitOpenError):
                await guard.execute(op, kind="observation")
        await guard.close()

    asyncio.run(run())
    assert calls == [1]
    conn.close()


def test_waiting_for_transport_coalesces_operations_and_rechecks_binding(monkeypatch, tmp_path):
    conn, tid, client = setup_case(monkeypatch, tmp_path)
    key = service.view(conn, tid)["scopeKey"]
    calls = []

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def queued(_client, _match, authorize):
            entered.set()
            await release.wait()
            authorize()
            calls.append(1)
            return "completed"

        monkeypatch.setattr(bounded, "observe", queued)
        first = asyncio.create_task(
            service.check(conn, tid, key, str(uuid4()), lambda _: (None, client))
        )
        await entered.wait()
        second = await service.check(
            conn, tid, key, str(uuid4()), lambda _: pytest.fail("overlapping query")
        )
        assert second["availability"] == "checking"
        with conn:
            conn.execute("UPDATE cloud_drive_config SET value='UID=852_A_new' WHERE key='cookie'")
        release.set()
        v = await first
        assert v["availability"] == "unbound" and not v["confirmed"]

    asyncio.run(run())
    assert not calls
    assert conn.execute("SELECT outcome FROM transfer_observation").fetchone()[0] == "changed"
    conn.close()


def test_risk_and_credential_rotation_persist_without_replay(monkeypatch, tmp_path):
    conn, tid, client = setup_case(monkeypatch, tmp_path)

    async def block(_client, _match, authorize):
        authorize()
        raise Pan115CircuitOpenError(100000)

    monkeypatch.setattr(bounded, "observe", block)
    v = service.view(conn, tid)
    op = str(uuid4())

    def check():
        return service.check(conn, tid, v["scopeKey"], op, lambda _: (None, client))

    actual = asyncio.run(check())
    assert (
        actual["availability"] == "protected"
        and actual["latest"] == "protected"
        and actual["confirmed"] is None
    )
    assert (
        asyncio.run(check())["latest"] == "protected"
        and conn.execute("SELECT COUNT(*) FROM transfer_observation").fetchone()[0] == 1
    )
    assert (
        conn.execute("SELECT until_time FROM transfer_observation_hold").fetchone()[0]
        > service.time.time() + 99990
    )
    conn.close()


def test_api_to_sqlite_uses_one_original_request_across_browser_intents(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from app.routes.jobs import create_router

    conn, task, pan = setup_case(monkeypatch, tmp_path)
    sends = []

    async def observed(method, url, **opts):
        assert method == "GET" and opts["params"]["limit"] == "20"
        opts["authorize_send"]()
        sends.append(method)
        at = conn.execute("SELECT attempt_at FROM transfer_request_evidence").fetchone()[0]
        return httpx.Response(
            200,
            json=pg(share(id="receipt", share_code="testsource", cid="incoming", create_time=at)),
        )

    pan._request = observed
    app = FastAPI()
    app.include_router(
        create_router(
            SimpleNamespace(
                db_conn=SimpleNamespace(connection=lambda: conn),
                api_pipeline=SimpleNamespace(observation_drive=lambda _: (None, pan)),
            )
        )
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as c:
            url = f"/api/v1/jobs/media:{task}/transfer-observations"
            local = await c.get(url)
            assert (
                local.status_code == 200
                and local.headers["cache-control"] == "no-store"
                and not sends
            )
            payload = {"scopeKey": local.json()["scopeKey"], "operationId": str(uuid4())}
            assert (await c.post(url, json=payload)).json()["confirmed"] == "completed"
            assert (await c.post(url, json=payload)).json()["availability"] == "resolved"
            assert (await c.get(url)).json()["latest"] == "completed"

    asyncio.run(run())
    assert sends == ["GET"]
    conn.close()


@pytest.mark.parametrize(
    "status,expected,n_reads",
    [(429, "risk", 0), (405, "risk", 0), (302, "unconfirmed", 0), (200, "unconfirmed", 17)],
)
def test_concrete_streaming_transport_has_one_attempt_and_bounded_body(
    monkeypatch, tmp_path, status, expected, n_reads
):
    from app.services import pan115

    calls, reads = [], []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if status == 302:
                return
            for i in range(50):
                reads.append(i)
                yield b"x" * 16384

    async def scenario():
        conn = database(tmp_path)
        guard = Pan115RequestCoordinator("synthetic", conn)
        monkeypatch.setattr(pan115.Pan115GuardRegistry, "get", lambda *a, **kw: guard)

        def respond(request):
            calls.append((request.method, request.url.path))
            return httpx.Response(
                status, headers={"Location": "https://invalid.test/never-follow"}, stream=Body()
            )

        monkeypatch.setattr(
            pan115,
            "get_httpx_client",
            lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )
        p = pan115.Pan115Client("synthetic", "demo", {"cookie": "UID=45_A"})
        try:
            if expected == "risk":
                with pytest.raises(Pan115CircuitOpenError):
                    await bounded.observe(p, S, lambda: None)
            else:
                assert await bounded.observe(p, S, lambda: None) == expected
            assert calls == [("GET", "/history/receive_list")] and len(reads) == n_reads
        finally:
            await guard.close()
            conn.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "data",
    [
        {**pg(share()), "error_code": 911},
        {**pg(share()), "errCode": 405},
        {"state": True, "data": {"state": False, "list": [share()]}},
        {"state": True, "data": {"success": False, "list": [share()]}},
        {**pg(share()), "status": "error"},
        {**pg(share()), "message": "permission denied"},
        pg(share(data={"success": False})),
        pg(share(state=False)),
    ],
)
def test_failed_or_contradictory_envelope_never_confirms_stale_row(data):
    assert bounded.page_result(data, S) == "unconfirmed"


@pytest.mark.parametrize("ref", ["", "testsource", "collided"])
def test_two_originals_cannot_claim_one_remote_result(monkeypatch, tmp_path, ref):
    conn, tid, _ = setup_case(monkeypatch, tmp_path)
    stored = service.view(conn, tid)
    assert stored["availability"] == "available"
    with conn:
        if ref != "collided":
            conn.execute("UPDATE transfer_request_evidence SET provider_ref=?", (ref,))
        else:
            # Second durable original, also returned the same provider id (even if it belongs to the same transfer_job).
            cols = [r[1] for r in conn.execute("PRAGMA table_info(transfer_request_evidence)")]
            values = dict(conn.execute("SELECT * FROM transfer_request_evidence").fetchone())
            values["attempt_at"] = "2026-12-26T00:00:00+00:00"
            conn.execute(
                "INSERT INTO transfer_request_evidence("
                + ",".join(cols)
                + ") VALUES("
                + ",".join("?" for _ in cols)
                + ")",
                [values[k] for k in cols],
            )
    assert service.view(conn, tid)["availability"] == "unbound"
    with pytest.raises(service.ScopeChanged):
        asyncio.run(
            service.check(
                conn, tid, stored["scopeKey"], str(uuid4()), lambda _: pytest.fail("no remote read")
            )
        )
    assert not conn.execute("SELECT 1 FROM transfer_observation").fetchone()
    conn.close()
