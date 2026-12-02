"""Failure boundaries for the in-container update owner."""
import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from app.contracts.system_updates import UpdateRequest
from app.services.system_updates import SystemUpdates, UpdateConflict


@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    from runtime_supervisor import Supervisor

    for directory in ("channel/requests", "channel/status", "private"):
        (tmp_path / directory).mkdir(parents=True)
    owner = Supervisor(tmp_path)
    owner.code.base = dict(schema=1, revision="a" * 40, version="v4.0.43",
                           index="2" * 64, package="3" * 64, runtime="4" * 64, backend="5" * 64)
    return owner


def request(operation):
    from update_owner import now
    return UpdateRequest(id=uuid4(), operation=operation, services=["automedia"] if operation == "update" else [],
                         createdAt=now())


@pytest.mark.parametrize("verified", [True, False])
def test_new_image_reconciles_previous_image_without_starting_its_overlay(supervisor, monkeypatch, verified):
    from code_update import point, read_pointer

    owner = supervisor
    old_base, old_target, old_active, old_assets = (char * 40 for char in "bcde")
    old_folder = owner.code.folder.parent / old_base
    old_folder.mkdir(parents=True)
    point(old_folder, "current", old_target)
    point(old_folder, "previous", old_active)
    accepted = request("update")
    owner.begin_request(accepted)
    owner.save_transaction(dict(kind="code", base=old_base, target=old_target, previous=old_active,
                                previousAssets=old_assets, restart=True, official={}, verified=verified))
    migration = Mock()
    monkeypatch.setattr("runtime_supervisor.subprocess.run", migration)
    monkeypatch.setattr(owner.code, "start", Mock())
    verification = Mock(return_value=owner.code.base["revision"])
    monkeypatch.setattr(owner.code, "verify_recovery", verification)

    owner.boot()

    assert migration.call_count == owner.code.start.call_count == 1
    verification.assert_called_once_with(owner.code.base, restarted=True)
    assert read_pointer(owner.code.folder, "current") is None
    assert read_pointer(old_folder, "current") == (old_target if verified else old_active)
    assert read_pointer(old_folder, "previous") == (old_active if verified else old_assets)
    assert owner.state["transaction"] is None
    receipt = SystemUpdates(owner.channel).request_status(accepted.id)
    assert receipt.state == "finished"
    assert receipt.run.phase == ("succeeded" if verified else "failed")


def test_local_readiness_keeps_running_without_remote_agent(monkeypatch):
    from app import main

    def components():
        return {
            "database": {"ready": True},
            "agentPlayback": {"ready": False, "enabled": True, "listenerReady": True, "monitorReady": True, "agentReady": False},
        }
    monkeypatch.setattr(main, "_component_status", components)
    assert asyncio.run(main.readiness()).status_code == 503
    local = asyncio.run(main.readiness(local=True))
    assert local.status_code == 200 and not json.loads(local.body)["components"]["agentPlayback"]["agentReady"]

    monkeypatch.setattr(main, "_component_status", lambda: {
        "agentPlayback": {"ready": False, "enabled": True, "listenerReady": False, "monitorReady": True, "agentReady": False}})
    assert asyncio.run(main.readiness(local=True)).status_code == 503


def test_registry_failure_keeps_successful_metadata_and_retries_same_day(supervisor, monkeypatch):
    owner = supervisor
    source = Mock(return_value=(owner.code.base, {"fixture": True}))
    monkeypatch.setattr("code_registry.discover", source)
    owner.execute(request("check"))
    checked, saved = owner.status.checkedAt, owner.state["codeCandidate"]
    source.side_effect = httpx.ConnectTimeout("fixture")
    owner.execute(request("check"))

    assert owner.status.run.phase == "failed"
    assert owner.run_details().failure.code == "source_unavailable"
    assert owner.status.checkedAt == checked
    assert owner.state["codeCandidate"] == saved
    retry = datetime.fromisoformat(owner.state["registryRetryAt"])
    assert not owner.should_check(retry - timedelta(seconds=1))
    assert owner.should_check(retry)
    source.side_effect = None
    owner.daily_check()
    assert owner.status.run.phase == "succeeded"
    assert "registryRetryAt" not in owner.state


def test_cancel_idle_wait_is_fenced_from_cutover(supervisor, monkeypatch):
    from app.update_channel import cancel_path

    owner = supervisor
    bridge = SystemUpdates(owner.channel)
    update = request("update")
    candidate = dict(owner.code.base, revision="f" * 40, backend="f" * 64)
    monkeypatch.setattr("code_registry.discover", lambda _: (candidate, {"fixture": True}))
    monkeypatch.setattr(owner.code, "stage", Mock())
    monkeypatch.setattr(owner.code, "stop", Mock())

    def accept_cancellation():
        assert owner.drain.is_file() and bridge.status().canCancel
        with pytest.raises(UpdateConflict):
            bridge.cancel(uuid4())
        assert bridge.cancel(update.id).requestId == update.id
        assert bridge.cancel(update.id).requestId == update.id

    monkeypatch.setattr(owner.code, "require_idle", accept_cancellation)
    owner.execute(update)
    assert owner.status.run.message == "更新已取消"
    assert owner.state["transaction"] is None
    assert not cancel_path(owner.channel / "requests", update.id).exists()
    assert not owner.drain.exists()
    owner.code.stop.assert_not_called()

    owner.begin_request(request("update"))
    monkeypatch.setattr(owner.code, "require_idle", lambda: None)
    owner.wait_idle()
    assert owner.status.run.phase == "updating"
    with pytest.raises(UpdateConflict):
        bridge.cancel(owner.status.run.id)
