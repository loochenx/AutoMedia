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
    assert sum(read.summary()["watchFunctions"].values()) == 1
    assert [i["id"] for i in read.list(disposition="watch", states=["failed", "waiting_user"])["items"]] == ["media:"+tasks["blocked"]]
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
