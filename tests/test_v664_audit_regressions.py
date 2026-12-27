"""Focused regression tests for the v6.6.4 35-defect audit fixes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import ipaddress
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import httpx
import pytest

from app.application import (
    cloud_directory,
    delivery_reservation,
    manual_wash,
    manual_wash_dispatch,
    upgrades,
)
from app.application.delivery_reservation import DeliveryReservationService
from app.config import AppPaths
from app.db import Database
from app.domain import TaskState, resource_url_hash, resource_url_with_access
from app.job_center.constants import LANE_KINDS, _CancelledAtCheckpoint
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from app.job_center.telegram_jobs import TelegramJobs
from app.job_center.temp_import_jobs import TempImportJobs
from app.pipeline_store import PipelineStore, iso, utcnow
from app.retry_after import retry_seconds
from app.security import LoginRateLimiter, SecurityManager
from app.services.external_feed import ExternalSourceTest, FeedClient, _check_feed_ip
from app.services.http_clients import ClientSlot
from app.services.pan115 import Pan115WashParentOverflowError
from app.services.pan115_guard import (
    Pan115GuardRegistry,
    Pan115RequestCoordinator,
    Pan115RiskError,
)
from app.services.pansou import PansouSearchEngine
from app.services.pipeline_transfer import TransferStage
from app.services.system_updates import SystemUpdates
from app.services.telegram_bot import ScanWatch, TelegramBotInbox
from app.services.tmdb import TMDBClient
from app.services.wash_request_fence import (
    WashReadBudgetExceeded,
    capture_read_budget,
    read_budget,
    scope as wash_scope,
)


def _fresh_conn(tmp_path: Path, name: str = "db.sqlite") -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / name)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    Database.run_migrations(conn)
    return conn


def test_job_center_lane_kinds_include_upgrade_jobs():
    assert "upgrade_track_probe" in LANE_KINDS["resources"]
    assert "upgrade_catalog_search" in LANE_KINDS["resources"]


def test_external_feed_allows_ipv6_loopback_like_ipv4():
    _check_feed_ip(ipaddress.ip_address("127.0.0.1"))
    _check_feed_ip(ipaddress.ip_address("::1"))


def test_retry_seconds_parses_naive_http_dates():
    now = datetime(2026, 12, 27, tzinfo=timezone.utc)
    asctime_val = retry_seconds("Sun Nov  6 08:49:37 2099", now)
    minus_zero_val = retry_seconds("Sun, 06 Nov 2099 08:49:37 -0000", now)
    assert asctime_val is not None and asctime_val > 0
    assert minus_zero_val is not None and minus_zero_val > 0


def test_empty_proxy_strings_normalized_to_none():
    pansou = PansouSearchEngine("https://pansou.example.com", proxy="")
    assert pansou.proxy is None
    assert pansou._client() is not None

    tmdb = TMDBClient("key", proxy="   ")
    assert tmdb.proxy is None

    source = ExternalSourceTest(
        kind="rss",
        url="https://feed.example.com/rss",
    )
    feed = FeedClient(source, "  ", None)
    assert feed.proxy is None


def test_client_slot_closes_retired_client_when_cancelled():
    async def run():
        slot = ClientSlot()
        closed = []

        class FakeClient:
            def __init__(self, label):
                self.label = label
                self.cookies = SimpleNamespace(jar=SimpleNamespace(set_policy=lambda _: None))

            async def aclose(self):
                await asyncio.sleep(0)
                closed.append(self.label)

        first = FakeClient("first")
        second = FakeClient("second")
        entered = asyncio.Event()

        async def holder():
            async with slot.borrow("route-a", lambda: first):
                entered.set()
                await asyncio.sleep(10)

        task = asyncio.create_task(holder())
        await entered.wait()
        async with slot.borrow("route-b", lambda: second):
            pass
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "first" in closed

    asyncio.run(run())


def test_pan115_guard_4xx_risk_and_retry_after_classified_as_risk():
    coordinator = Pan115RequestCoordinator("drive-test")
    resp_retry = httpx.Response(
        403,
        headers={"Retry-After": "120"},
        request=httpx.Request("GET", "https://webapi.115.com/files"),
    )
    with pytest.raises(Pan115RiskError) as exc_info:
        coordinator._inspect_response(resp_retry)
    assert exc_info.value.retry_after == 120

    resp_text = httpx.Response(
        400,
        json={"state": False, "error": "操作过于频繁，请稍后重试"},
        request=httpx.Request("GET", "https://webapi.115.com/files"),
    )
    with pytest.raises(Pan115RiskError):
        coordinator._inspect_response(resp_text)


def test_pan115_guard_registry_reset_clears_state_before_and_after_close(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    Database.initialize()
    conn = Database.connect()
    with conn:
        conn.execute(
            """INSERT OR REPLACE INTO pan115_runtime_state
               (drive_id, credential_valid, circuit_state, circuit_until, updated_at)
               VALUES ('d1', 0, 'open', ?, ?)""",
            (iso(utcnow() + timedelta(hours=1)), iso()),
        )
    conn.close()

    observed_during_close = []

    class FakeCoordinator:
        closed = False

        async def close(self):
            c = Database.connect()
            try:
                row = c.execute(
                    "SELECT circuit_state, credential_valid FROM pan115_runtime_state WHERE drive_id='d1'"
                ).fetchone()
                observed_during_close.append((row["circuit_state"], row["credential_valid"]))
            finally:
                c.close()
            self.closed = True

    Pan115GuardRegistry._coordinators["d1"] = FakeCoordinator()  # type: ignore[assignment]
    asyncio.run(Pan115GuardRegistry.reset("d1"))
    assert observed_during_close == [("closed", None)]


def test_login_rate_limiter_sweeps_expired_before_overflow(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("app.security.time.monotonic", lambda: clock[0])
    limiter = LoginRateLimiter(limit=5, window_seconds=10)
    for i in range(4096):
        limiter._attempts[f"ip-{i}"].append(1000.0)
    clock[0] = 1020.0
    limiter.check("fresh-ip")
    assert "fresh-ip" in limiter._attempts
    assert "<overflow>" not in limiter._attempts


def test_ensure_session_key_is_atomic_under_concurrency(tmp_path, monkeypatch):
    key_path = tmp_path / "session.key"
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "SESSION_KEY", key_path)
    monkeypatch.setattr(AppPaths, "ensure", classmethod(lambda cls: tmp_path.mkdir(parents=True, exist_ok=True)))

    results = []
    barrier = threading.Barrier(6)

    def worker():
        auth = object.__new__(SecurityManager)
        auth._session_key = None
        barrier.wait()
        results.append(auth._ensure_session_key())

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(set(results)) == 1
    assert len(results[0]) == 32
    assert list(tmp_path.glob("*.tmp")) == []


def test_manual_wash_declared_handles_h265_and_boundaries():
    current = SimpleNamespace(depth=8)
    assert manual_wash._declared("剧名_1080P_H265_SDR.mkv", "1080p_sdr_hevc", current)
    assert manual_wash._declared("剧名_1080P_H.265_SDR.mkv", "1080p_sdr_hevc", current)
    assert not manual_wash._declared("剧名中字H.264.mkv", "1080p_sdr_hevc", current)
    assert manual_wash._declared("剧名_1080P_H265_SDR.mkv", "1080p_sdr_hevc", current, partial=True)


def test_upgrades_compare_detects_codec_upgrade():
    policy = upgrades.Policy(kind="tv", tmdbId=1, resolution=1080, codec="H.265", dynamic=["SDR"])
    old = {"resolution": 1080, "depth": 8, "dynamic": "SDR", "codec": "H.264"}
    new = {"resolution": 1080, "depth": 8, "dynamic": "SDR", "codec": "H.265"}
    assert upgrades.compare(policy, old, new, "Show.1080p.SDR.H265.mkv", 100) == "upgrade"


def test_wash_read_budget_checks_exhaustion_before_authorize():
    calls = []

    def authorize():
        calls.append("auth")

    with read_budget(0, authorize):
        check = capture_read_budget("GET")
        assert check is not None
        with pytest.raises(WashReadBudgetExceeded):
            check()
    assert calls == []

    def fail_auth():
        calls.append("fail")
        raise RuntimeError("denied")

    with read_budget(1, fail_auth):
        check = capture_read_budget("GET")
        assert check is not None
        with pytest.raises(RuntimeError, match="denied"):
            check()
        # Because authorize failed, remaining budget was not decremented.
        with pytest.raises(RuntimeError, match="denied"):
            check()
    assert calls == ["fail", "fail"]


def test_strict_cloud_directory_handles_root_and_overflow_parent(tmp_path):
    conn = _fresh_conn(tmp_path)
    list_calls = []

    class FakeClient:
        instance_id = "d1"

        async def _get_dir_id(self, path, fresh=False):
            return {
                "/": "0",
                "/Media": "cid-media",
                "/Media/Sub": "cid-sub",
            }[path]

        async def list_bound_directory(self, parent, cid, max_items=2000):
            list_calls.append(cid)
            if cid == "cid-media":
                raise Pan115WashParentOverflowError()
            return []

    def guard(_drive, _method, _path, _kwargs):
        return None

    async def run():
        with wash_scope(guard):
            cid = await cloud_directory.ensure_bound_directory(conn, FakeClient(), "d1", "/Media/Sub")
            assert cid == "cid-sub"
            # Also exercise _child directly for root and overflow parent.
            assert await cloud_directory._child(FakeClient(), "/", "0", "Media") == "cid-media"
            assert await cloud_directory._child(FakeClient(), "/Media", "cid-media", "Sub") == "cid-sub"

    asyncio.run(run())
    assert "0" not in list_calls
    conn.close()


def test_share_health_key_supports_sqlite_row_and_embedded_access_code(tmp_path):
    from app.pipeline_store.selection_capability import _share_health_key

    conn = _fresh_conn(tmp_path)
    conn.execute(
        "CREATE TEMP TABLE cand (transfer_type TEXT, url TEXT, _access_code TEXT)"
    )
    conn.execute(
        "INSERT INTO cand VALUES ('share', 'https://115.com/s/abc?password=wxyz', NULL)"
    )
    row = conn.execute("SELECT transfer_type, url FROM cand").fetchone()
    expected = resource_url_hash(
        resource_url_with_access("https://115.com/s/abc?password=wxyz", "wxyz")
    )
    assert _share_health_key(row) == expected
    assert _share_health_key({"transfer_type": "share", "url": "https://115.com/s/abc?password=wxyz", "_access_code": ""}) == expected
    conn.close()


def test_telegram_bot_wires_manual_pack_gaps_and_guards_group_errors_and_watches(tmp_path):
    conn = _fresh_conn(tmp_path)
    calls = []
    pipeline = SimpleNamespace(manual_pack_gaps=lambda sub_id: calls.append(sub_id) or [])
    bot = TelegramBotInbox(SimpleNamespace(config=SimpleNamespace(enableTgIntake=False)), conn, pipeline=pipeline)
    assert bot.jobs.manual_pack_gaps is not None
    bot.jobs.manual_pack_gaps("sub-1")
    assert calls == ["sub-1"]

    seen = []

    async def fake_on_text(chat_id, text):
        seen.append(text)
        if text == "boom":
            raise RuntimeError("bad group")

    bot._on_text = fake_on_text  # type: ignore[method-assign]
    bot._groups = {
        "g1": {"chat_id": "1", "parts": ["boom"], "due": 0.0},
        "g2": {"chat_id": "1", "parts": ["ok"], "due": 0.0},
    }
    asyncio.run(bot._flush_groups())
    assert seen == ["boom", "ok"]

    watch = ScanWatch(token="t", job_id="j", subscription_id="s", title="T", chat_id="1")
    bot.jobs.pack_scan = lambda _j, _s: {"state": "failed"}  # type: ignore[method-assign]
    bot._send = AsyncMock(return_value=1)  # type: ignore[method-assign]
    # Watch already removed concurrently must not raise ValueError.
    asyncio.run(bot._poll_scan(watch))
    conn.close()


def test_telegram_jobs_accumulate_stats_across_resumes(tmp_path):
    conn = _fresh_conn(tmp_path)
    store = JobStore(conn)
    job = store.enqueue(
        module="sync",
        kind="telegram_access_code_backfill",
        title="回补",
        source="manual",
        target_id="t1",
        metadata={
            "items": [{"telegramId": "1", "messageId": 1, "shareHash": "h1", "originId": "o1"}],
            "cursor": 0,
            "processed": 2,
            "recovered": 1,
            "noCode": 1,
            "unavailable": 0,
            "failed": 0,
        },
    )["job"]

    class FakeTelegram:
        async def process_access_code_backfill(self, items, cursor, checkpoint, cancel_check=None):
            stats = {"processed": 1, "recovered": 1, "noCode": 0, "unavailable": 0, "failed": 0}
            checkpoint(1, stats)
            return {"state": "completed", "cursor": 1, **stats}

    deps = SimpleNamespace(jobs=store, telegram=FakeTelegram())
    asyncio.run(TelegramJobs(deps).telegram_access_code_backfill(job))
    saved = json.loads(store.get(job["id"])["metadata_json"])
    assert saved["processed"] == 3
    assert saved["recovered"] == 2
    assert saved["noCode"] == 1
    conn.close()


def test_temp_import_apply_propagates_cancellation_in_strm_and_metadata_loops(tmp_path):
    conn = _fresh_conn(tmp_path)
    with conn:
        conn.execute(
            "INSERT INTO cloud_drive_instance (id, name, kind, is_default, created_at) VALUES ('d1','115','pan115',1,?)",
            (iso(),),
        )
    store = JobStore(conn)
    job = store.enqueue(
        module="system",
        kind="temp_import_apply",
        title="导入",
        source="manual",
        target_id="t1",
        metadata={
            "groups": [{"groupId": "g1", "title": "电影", "tmdbId": 1, "kind": "movie", "category": "电影"}],
            "files": [
                {
                    "groupId": "g1",
                    "status": "moved",
                    "actualPath": "/Media/电影/电影 (2026) {tmdb-1}/电影.mkv",
                    "actualPickcode": "pc",
                    "source": {"id": "f1", "name": "电影.mkv", "path": "/Temp/电影.mkv", "size": 100, "is_directory": False, "pickcode": "pc"},
                    "strmDone": False,
                }
            ],
            "postprocess": {},
        },
    )["job"]

    def cancel_checkpoint(_job_id):
        raise _CancelledAtCheckpoint()

    deps = SimpleNamespace(
        config=SimpleNamespace(localMediaRoot=str(tmp_path), targetDir="/Media", redirectBaseURL="http://localhost"),
        conn=conn,
        jobs=store,
        local_writes=SimpleNamespace(root=None),
        checkpoint=cancel_checkpoint,
        default_drive=lambda: ({"id": "d1"}, SimpleNamespace()),
        temp_import_run=None,
        organizer=None,
        scrape_metadata=AsyncMock(),
        enqueue_scan=lambda *_a: {"jobId": "scan-1"},
    )
    with pytest.raises(_CancelledAtCheckpoint):
        asyncio.run(TempImportJobs(deps).temp_import_apply(job))
    conn.close()


def test_system_updates_multi_service_ignores_plan_token_and_marks_value_error_not_received(tmp_path):
    svc = SystemUpdates(tmp_path)
    for sub in ("requests", "status", "runs"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    status_payload = {
        "available": True,
        "checkedAt": iso(),
        "planToken": None,
        "components": [
            {"id": "pansou", "name": "PanSou", "source": "registry", "currentVersion": "1.0.0", "latestVersion": "1.0.1", "updateAvailable": True, "canUpdate": True},
            {"id": "automedia", "name": "AutoMedia", "source": "registry", "currentVersion": "6.6.3", "latestVersion": "6.6.4", "updateAvailable": True, "canUpdate": True},
        ],
    }
    from app.contracts.system_updates import SystemUpdateView
    svc.status = lambda: SystemUpdateView.model_validate(status_payload)  # type: ignore[method-assign]

    req_id = uuid.uuid4()
    accepted = svc.submit("update", ["pansou", "automedia"], request_id=req_id)
    assert accepted.requestId == req_id
    # Clear queued request.json and verify ValueError marks not_received instead of prepared.
    (tmp_path / "requests" / "request.json").unlink()
    bad_req = uuid.uuid4()
    with pytest.raises(ValueError):
        svc.submit("update", ["pansou"], request_id=bad_req, plan_token="wrong-token")
    from app.services.update_receipts import ReceiptStore
    receipt = ReceiptStore(tmp_path / "requests").read(bad_req)
    assert receipt is not None and receipt["state"] == "not_received"


def test_delivery_reservation_preflight_failure_and_post_submit_codes():
    assert "share_preflight_failed" in delivery_reservation._CONFIRMED_NO_EFFECT_FAILURES
    assert "provider_rejected" in delivery_reservation.TRANSFER_RECONCILIATION_CODES
    assert "offline_provider_failed" in delivery_reservation.TRANSFER_RECONCILIATION_CODES
    assert DeliveryReservationService.can_rotate_failure_code("share_preflight_failed")
    assert DeliveryReservationService.requires_manual_reconciliation(
        {"delivery_reservation_id": "r1", "failure_stage": "transfer", "failure_code": "provider_rejected"}
    )


def test_job_read_model_history_matches_summary_and_excludes_episode_hold(tmp_path):
    conn = _fresh_conn(tmp_path)
    store = JobStore(conn)
    tasks = PipelineStore(conn)
    read = JobReadModel(conn, store, tasks=tasks)

    # Create active job, failed system job (history), and cancelled job (history).
    q_id = store.enqueue(module="system", kind="runtime_maintenance", title="q", source="auto", target_id="q1")["job"]["id"]
    f_id = store.enqueue(module="system", kind="runtime_maintenance", title="f", source="auto", target_id="f1")["job"]["id"]
    with conn:
        conn.execute("UPDATE job_run SET state='failed' WHERE id=?", (f_id,))
        conn.execute("UPDATE job_run SET state='queued' WHERE id=?", (q_id,))

    summary = read.summary()
    history_items = read.list(disposition="history")["items"]
    assert summary["historyFunctions"]["system"] == 1
    assert [item["id"] for item in history_items] == [f"job:{f_id}"]

    # Episode-held task projects as waiting_resource, not waiting_user / human.
    sub = {"id": "s1", "title": "剧", "kind": "tv", "tmdb_id": 10, "enabled": True, "start_episode": 1, "category": "剧集"}
    conn.execute(
        "INSERT INTO subscription (id, title, kind, tmdb_id, enabled, start_episode, category, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (sub["id"], sub["title"], sub["kind"], sub["tmdb_id"], 1, 1, sub["category"], iso()),
    )
    conn.commit()
    task, _ = tasks.create_task(sub, 1, 1)
    tasks.set_fields(task["id"], state=TaskState.AWAITING_SELECTION.value, episode_hold_reason="unaired", delivery_hold_reason=None)
    projected = read.media.item(tasks.get_task(task["id"]))
    assert projected["state"] == "waiting_resource"
    assert read.summary()["humanFunctions"]["search"] == 0
    conn.close()


def test_manual_wash_defer_handles_expired_staged_member_without_loop(tmp_path):
    conn = _fresh_conn(tmp_path)
    past = (utcnow() - timedelta(hours=1)).isoformat()
    conn.execute(
        """INSERT INTO wash_batch (id, root_id, binding_version, kind, tmdb_id, scope, season, goal, mode, nonce, intent_hash, frozen_json, max_additional_bytes, additional_bytes, consent_at, deadline_at)
           VALUES ('b1', 'r1', 1, 'tv', 1, 'season', 1, '4k_hdr10_hevc', 'recommended', 'n1', 'h1', '{}', 0, 0, ?, ?)""",
        (past, past),
    )
    conn.execute(
        """INSERT INTO wash_group (id, batch_id, source_id, drive_id, share_hash, action, frozen_json, active)
           VALUES ('g1', 'b1', 'src1', 'd1', 'sh1', 'reuse', '{}', 1)"""
    )
    conn.execute(
        """INSERT INTO wash_member (id, batch_id, group_id, episode_key, asset_id, version_id, state, reason, lease_token, lease_until, legacy_item_id, frozen_json, execution_json, updated_at)
           VALUES ('m1', 'b1', 'g1', 'S01E01', 'a1', 'v1', 'queued', NULL, NULL, NULL, NULL, '{}', '{}', ?)""",
        (past,),
    )
    conn.execute(
        "UPDATE wash_member SET state='running', lease_token='tok1', lease_until=? WHERE id='m1'",
        ((utcnow() + timedelta(minutes=5)).isoformat(),),
    )
    conn.commit()
    manual_wash_dispatch._defer(conn, {"id": "m1", "token": "tok1"}, "provider_wait", 60)
    row = conn.execute("SELECT state, reason, lease_token FROM wash_member WHERE id='m1'").fetchone()
    assert row["state"] == "failed"
    assert row["reason"] == "authorization_expired"
    assert row["lease_token"] is None
    conn.close()


def test_confirm_batch_handles_submitting_state_without_claiming_acceptance(tmp_path):
    conn = _fresh_conn(tmp_path)
    store = PipelineStore(conn)
    now_iso = iso()
    conn.execute(
        "INSERT INTO subscription (id, title, kind, tmdb_id, enabled, start_episode, category, created_at) VALUES ('s1','电影','movie',1,1,1,'电影',?)",
        (now_iso,),
    )
    conn.execute(
        "INSERT INTO cloud_drive_instance (id, name, kind, is_default, created_at) VALUES ('d1','115','pan115',1,?)",
        (now_iso,),
    )
    conn.commit()
    sub = dict(conn.execute("SELECT * FROM subscription WHERE id='s1'").fetchone())
    task, _ = store.create_task(sub, 0, 0)
    conn.execute(
        """INSERT INTO transfer_job (id, url, url_hash, drive_id, target_dir, transfer_type, state, receive_phase, provider_receive_state, deadline_at, submit_result_json, created_at, updated_at)
           VALUES ('tr1','https://115.com/s/x','hx','d1','/Temp','share','submitting','submitting',NULL,?,'{}',?,?)""",
        ((utcnow() + timedelta(hours=1)).isoformat(), now_iso, now_iso),
    )
    conn.execute("INSERT INTO transfer_job_task VALUES ('tr1', ?)", (task["id"],))
    store.set_fields(task["id"], state=TaskState.TRANSFERRING.value, transfer_job_id="tr1")
    conn.commit()

    tp = TransferStage.__new__(TransferStage)
    tp.conn = conn
    tp.dependencies = SimpleNamespace(conn=conn, store=store)  # type: ignore[assignment]
    tp._delivery_context = lambda _t: None  # type: ignore[method-assign]
    tp._defer_provider_poll = lambda _t, _tr: False  # type: ignore[method-assign]

    from app.application import acquisition as acq_mod
    orig_observe = acq_mod.observe
    acq_mod.observe = AsyncMock(return_value=("incomplete", [], None))
    try:
        done = asyncio.run(tp._confirm_batch(store.get_task(task["id"]), store.get_transfer("tr1"), SimpleNamespace(), {}))
    finally:
        acq_mod.observe = orig_observe

    assert done is False
    tr = store.get_transfer("tr1")
    assert tr["state"] == "submitting"
    assert tr["provider_receive_state"] is None
    conn.close()
