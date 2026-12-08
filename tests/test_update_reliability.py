"""Failure boundaries for the in-container update owner."""
import asyncio
from datetime import datetime, timedelta
import json
import sqlite3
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
    monkeypatch.setattr("code_registry.discover_compatible", lambda *_: None)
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


def test_switching_registry_on_same_release_discards_the_cached_install_plan(supervisor, monkeypatch):
    from release_catalog import DOCKER_HUB_REPOSITORY
    from update_owner import now

    owner = supervisor
    owner.state.update(runtimeBase=owner.code.base["revision"], codeCandidate=["stable", owner.code.base, {}],
                       registryRetryAt=now().isoformat())
    owner.status.checkedAt = now()
    database = owner.work / "automedia.sqlite"
    database.touch()
    monkeypatch.setattr("runtime_supervisor.Path", lambda _: database)
    monkeypatch.setattr(owner.code, "start", Mock())
    monkeypatch.setattr(owner.code, "verify_recovery", Mock())
    migration = Mock()
    monkeypatch.setattr("runtime_supervisor.subprocess.run", migration)
    monkeypatch.setenv("AUTOMEDIA_RELEASE_REPOSITORY", DOCKER_HUB_REPOSITORY)

    owner.boot()

    migration.assert_not_called()
    assert owner.status.checkedAt is None and owner.plan_token is None
    assert not {"codeCandidate", "registryRetryAt"} & owner.state.keys()
    assert owner.status.components[0].source == f"{DOCKER_HUB_REPOSITORY}:release-latest"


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


@pytest.mark.parametrize("changed", ["backend", "revision", "runtime"])
def test_install_rechecks_the_preview_before_switch(supervisor, monkeypatch, changed):
    owner = supervisor
    bridge = SystemUpdates(owner.channel)
    target = dict(owner.code.base, revision="b" * 40, version="v4.0.44")
    monkeypatch.setattr("code_registry.discover", lambda _: (dict(target), {"fixture": True}))
    install = Mock()
    monkeypatch.setattr(owner.code, "install", install)
    owner.execute(request("check"))
    token = bridge.status().planToken
    assert token and bridge.status().components[0].method == "web"
    intent = bridge.submit("update", ["automedia"], plan_token=token, request_id=uuid4())
    # The original receipt is idempotent, including its preview identity.
    assert bridge.submit("update", ["automedia"], plan_token=token, request_id=intent.requestId) == intent
    with pytest.raises(UpdateConflict):
        bridge.submit("update", ["automedia"], plan_token="0" * 64, request_id=intent.requestId)
    owner.status.checkedAt -= timedelta(minutes=16)
    target[changed] = "e" * len(target[changed])
    assert owner._consume()
    assert bridge.status().runDetails.failure.code == "deployment_changed"
    assert bridge.status().run.phase == "failed"
    assert owner.state["transaction"] is None
    install.assert_not_called()
    with pytest.raises(UpdateConflict, match="安装预览"):
        bridge.submit("update", ["automedia"], plan_token=token)
    if changed != "runtime":
        current = bridge.status().planToken
        assert current and current != token
        bridge.submit("update", ["automedia"], plan_token=current)
        owner._consume()
        install.assert_called_once_with()


@pytest.mark.parametrize("candidate", ["current", "compatible", "image"])
def test_one_request_refreshes_and_only_installs_a_compatible_update(supervisor, monkeypatch, candidate):
    owner = supervisor
    bridge = SystemUpdates(owner.channel)
    source = Mock(return_value=(owner.code.base, {"fixture": True}))
    monkeypatch.setattr("code_registry.discover", source)
    owner.execute(request("check"))
    assert bridge.status().planToken is None
    target = dict(owner.code.base)
    if candidate != "current":
        target.update(revision="c" * 40, version="v4.0.44")
    if candidate == "image":
        target["runtime"] = "d" * 64
    source.return_value = target, {"fixture": True}
    install = Mock()
    monkeypatch.setattr(owner.code, "install", install)

    intent = bridge.submit("update", ["automedia"], check_first=True, request_id=uuid4())
    assert bridge.submit("update", ["automedia"], check_first=True, request_id=intent.requestId) == intent
    with pytest.raises(UpdateConflict):
        bridge.submit("update", ["automedia"], request_id=intent.requestId)
    assert owner._consume()
    assert source.call_count == 2
    assert owner.status.run.id == intent.requestId
    if candidate == "compatible":
        install.assert_called_once_with()
    else:
        install.assert_not_called()
        assert owner.status.run.phase == "succeeded" and owner.status.run.services == []
    if candidate == "image":
        assert bridge.status().components[0].method == "nas"


def test_wait_exposes_only_jobs_that_block_cutover(supervisor, monkeypatch, tmp_path):
    from nas_release import Release
    from update_feedback import UpdateCancelled

    (tmp_path / "data").mkdir()
    with sqlite3.connect(tmp_path / "data/automedia.sqlite") as db:
        db.execute("CREATE TABLE pipeline_task(id TEXT, state TEXT)")
        db.executemany("INSERT INTO pipeline_task VALUES (?, ?)", [(f"t{i}", "running") for i in range(7)]
                       + [("ignore", "waiting_resource"), ("private/path", "running")])
        db.execute("CREATE TABLE job_run(id TEXT, state TEXT, started_at TEXT, lease_until TEXT, next_run_at TEXT)")
        db.executemany("INSERT INTO job_run VALUES (?, ?, NULL, NULL, ?)", [
            ("j1", "waiting_retry", None), ("future", "queued", "2999-01-01T00:00:00+00:00")])
    release = object.__new__(Release)
    release.root = tmp_path
    owner = supervisor
    bridge = SystemUpdates(owner.channel)
    owner.begin_request(request("update"))
    monkeypatch.setattr(owner.code, "require_idle", release.require_idle)
    def inspect_wait(_):
        view = bridge.status()
        assert view.canCancel and (view.drain.tasks, view.drain.jobs) == (8, 1)
        assert view.blockers.jobIds == ["j1"]
        assert len(view.blockers.taskIds) == 5 and all(key.startswith("t") for key in view.blockers.taskIds)
        bridge.cancel(view.run.id)

    monkeypatch.setattr("runtime_supervisor.time.sleep", inspect_wait)
    with pytest.raises(UpdateCancelled):
        owner.wait_idle()
    owner.finish(False, "更新已取消")
    assert bridge.status().blockers is None


@pytest.mark.parametrize("interrupted_at", ["private", "history", "heartbeat"])
def test_restart_republishes_only_committed_terminal_receipts(supervisor, monkeypatch, interrupted_at):
    from runtime_supervisor import Supervisor
    import update_owner

    owner = supervisor
    previous, current = request("check"), request("update")
    owner.begin_request(previous)
    owner.finish(True, "旧检查已完成")
    owner.begin_request(current)
    owner.phase("validating", "验证中")
    bridge = SystemUpdates(owner.channel)
    real_write = update_owner.atomic_json
    interrupted_path = {"private": owner.state_path, "history": owner.channel / "status/request-history.json",
                        "heartbeat": owner.channel / "status/current.json"}[interrupted_at]

    def crash(path, *args, **kwargs):
        if path == interrupted_path:
            raise SystemExit
        return real_write(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(update_owner, "atomic_json", crash)
        with pytest.raises(SystemExit):
            owner.finish(True, "已验收")
    if interrupted_at == "private":
        history = json.loads((owner.channel / "status/request-history.json").read_bytes())
        assert all(entry["run"]["id"] != str(current.id) for entry in history)
        assert bridge.request_status(current.id).state == "accepted"
        return
    if interrupted_at == "heartbeat":
        assert bridge.status().run.phase == "validating"
        assert bridge.request_status(current.id).state == "finished"
    # Rebuild public history from the durable state even if an older history file exists.
    restarted = Supervisor(owner.work)
    assert restarted.status.run.phase == "succeeded"
    restarted.begin_request(request("check"))
    restarted.persist()
    receipt = bridge.request_status(current.id)
    assert receipt.state == "finished" and receipt.run.message == "已验收"
    assert bridge.request_status(previous.id).state == "finished"
