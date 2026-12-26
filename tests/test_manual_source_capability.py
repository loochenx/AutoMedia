"""Task Center and the transactional manual command must agree on available sources."""
import pytest

from app.application.subscription_attention import watch_reasons
from app.job_center.decision_inbox import decision_page
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from current_pipeline import engine_for, movie_subscription


def test_blocked_mixed_manual_temporary_and_stale_selection(tmp_path):
    conn, engine = engine_for(tmp_path)
    read = JobReadModel(conn, JobStore(conn), tasks=engine.store)
    # Same timestamp, different order: filtering after pagination would cost a good item or give a false next.
    tasks = {}
    all_bad = []
    for i, case in enumerate(("blocked", "mixed", "manual_only", "busy", "expired")):
        sub = {**movie_subscription(case), "tmdb_id": 9700 + i}
        engine.subscription_repo.add(sub)
        task, _ = engine.store.create_task(sub, 0, 0)
        task_id = task["id"]
        engine.store.set_fields(task_id, state="awaiting_selection")
        rows = []
        for j in range(2 if case == "mixed" else 1):
            url = f"https://115.com/s/example-{case}-{j}"
            rows.append(dict(id=case+str(j), title=case, url=url, auto_excluded=True))
            if case == "blocked" or case == "mixed" and j == 0 or case == "expired":
                all_bad.append(dict(url=url, state="bad", summary="synthetic", expires_at=(
                    "2000-01-01T00:00:00+00:00" if case=="expired" else "2099-01-01T00:00:00+00:00")))
        engine.store.replace_candidates(task_id, rows)
        tasks[case] = task_id
    engine.store.cache_link_health(all_bad)
    with conn:
        conn.execute("UPDATE pipeline_task SET updated_at='2026-12-01T00:00:00Z'")
        conn.execute("UPDATE pipeline_task SET lease_until='2099-01-01T00:00:00Z' WHERE id=?", (tasks["busy"],))
    assert watch_reasons(conn, list(tasks.values())) == {tasks["blocked"]: "no_selectable_source"}
    assert not conn.in_transaction
    assert sum(read.summary()["humanFunctions"].values()) == read.summary()["attentionCount"] == 4
    assert sum(read.summary()["watchFunctions"].values()) == 0
    assert not read.list(disposition="watch", states=["failed", "waiting_user"])["items"]
    assert [i["id"] for i in read.list(states=["waiting_resource"])["items"]] == ["media:"+tasks["blocked"]]
    assert read.summary()["functions"]["search"]["waitingResource"] == 1
    assert not decision_page(conn,"","all",5,None,decision_id="media:"+tasks["blocked"])["items"]
    for scope in ["all","resources"]:
        seen, cursor = [], None
        for _ in range(3):
            page = decision_page(conn, "", scope, 2, cursor)
            assert page["total"] == 4
            seen.extend(i["ownerId"] for i in page["items"])
            cursor = page["nextCursor"]
            if not cursor:
                break
        assert len(seen) == 4 and set(seen) == set(tasks.values()) - {tasks["blocked"]}
    assert [r["id"] for r in engine.store.candidates(tasks["mixed"]) if not r["selection_block_reason"]] == ["mixed1"]
    expired, = engine.store.candidates(tasks["expired"])
    assert expired["selection_block_reason"] is None and expired["link_state"] == "unchecked"
    assert engine.store.candidates(tasks["manual_only"])[0]["auto_excluded"]
    with pytest.raises(ValueError, match="正在处理"):
        engine.store.select_candidate(tasks["busy"], "busy0")
    # State can change without task.updated_at changing. The submit transaction rechecks the very same link.
    current = engine.store.get_task(tasks["manual_only"])["updated_at"]
    engine.store.cache_link_health([dict(url="https://115.com/s/example-manual_only-0", state="bad")])
    with pytest.raises(ValueError, match="已确认失效"):
        engine.store.select_candidate(tasks["manual_only"], "manual_only0", expected_decision_at=current)
    assert engine.store.selected_candidate(tasks["manual_only"]) is None
    assert engine.store.select_candidate(tasks["mixed"], "mixed1")["state"] == "pending_transfer"
    assert conn.execute("SELECT COUNT(*) FROM episode_transfer_submission").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0


@pytest.mark.parametrize("envelope", ["[]", "null", '"text"', "not-json", '{"schema":2}'])
def test_corrupt_legacy_envelope_cannot_take_down_healthy_choices(tmp_path, envelope):
    conn, engine = engine_for(tmp_path)
    read = JobReadModel(conn, JobStore(conn), tasks=engine.store)
    ids = {}
    for i, case in enumerate(("broken", "healthy")):
        sub = {**movie_subscription(case), "tmdb_id": 9800+i}
        engine.subscription_repo.add(sub)
        task, _ = engine.store.create_task(sub, 0, 0)
        ids[case] = key = task["id"]
        engine.store.replace_candidates(key, [dict(id=case, title=case, url="https://115.com/s/example-"+case)])
        engine.store.set_fields(key, state="awaiting_selection")
    # Simulate a persisted pre-validation TV task, without executing a real provider command.
    with conn:
        conn.execute("UPDATE subscription SET kind='tv',season=1 WHERE id='broken'")
        conn.execute("""UPDATE pipeline_task SET media_kind='tv',season=1,episode=1,
                        delivery_context_json=? WHERE id=?""", (envelope, ids["broken"]))
    assert read.summary()["attentionCount"] == 1
    assert sum(read.summary()["watchFunctions"].values()) == 0
    page = decision_page(conn, "", "all", 1, None)
    assert page["total"] == 1 and page["items"][0]["ownerId"] == ids["healthy"]
    assert read.detail("media:"+ids["broken"])["watchReason"] == "no_selectable_source"
    assert not read.list(disposition="watch")["items"]
    assert [i["id"] for i in read.list(states=["waiting_resource"])["items"]] == ["media:"+ids["broken"]]
    assert not decision_page(conn, "", "all", 1, None, decision_id="media:"+ids["broken"])["items"]
    block = engine.store.candidates(ids["broken"])[0]["selection_block_reason"]
    assert engine.store.candidates(ids["broken"])[0]["selection_block_code"] == "invalid_context"
    with pytest.raises(ValueError, match="任务记录不完整"):
        engine.refresh_task_candidates(ids["broken"])
    with pytest.raises(ValueError) as error:
        engine.store.select_candidate(ids["broken"], "broken", confirm_reviewed_numbering=True)
    assert str(error.value) == block
    if envelope == "[]":
        from types import SimpleNamespace
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.routes.tasks import create_router
        api = FastAPI()
        api.include_router(create_router(SimpleNamespace(api_pipeline=engine)))
        with TestClient(api) as client:
            response = client.post(f"/tasks/{ids['broken']}/candidates/refresh")
            assert response.status_code == 409 and "任务记录不完整" in response.text
    assert engine.store.selected_candidate(ids["broken"]) is None
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_known_bad_shares_before_proofs_are_bounded_and_expiry_reenables_evaluation(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from app.services.episode_identity import candidates as identity
    conn, engine = engine_for(tmp_path)
    sub = movie_subscription("lots")
    engine.subscription_repo.add(sub)
    task, _ = engine.store.create_task(sub, 0, 0)
    key = task["id"]
    rows = [dict(id=f"source-{n}", title="候选来源", url=f"https://115.com/s/fixture-{n}") for n in range(100)]
    engine.store.replace_candidates(key, rows)
    engine.store.cache_link_health([dict(url=r["url"], state="bad") for r in rows])
    with conn:
        conn.execute("UPDATE subscription SET kind='tv',season=1 WHERE id='lots'")
        conn.execute("UPDATE pipeline_task SET media_kind='tv',season=1,episode=1,state='awaiting_selection' WHERE id=?", (key,))
    spy = Mock(wraps=identity.candidate_proof)
    monkeypatch.setattr(identity, "candidate_proof", spy)
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert decision_page(conn, "", "all", 1, None)["total"] == 0
    finally:
        conn.set_trace_callback(None)
    assert spy.call_count == 0
    assert len(statements) <= 20
    # A stale negative cannot short-circuit numbering validation of this source.
    engine.store.cache_link_health([dict(url=rows[0]["url"], state="bad", expires_at="2000-01-01")])
    assert not decision_page(conn,"","all",1,None)["items"]
    assert spy.call_count == 1
