"""Plain HTTP requests and existing transaction owners read the same numbering evidence."""
import asyncio
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from app.pipeline_store.resource_waits import actionable_numbering_task_ids
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from app.services.episode_identity.publication import publish_observations
from current_pipeline import engine_for, movie_subscription
from test_episode_provider_publication import observation
from test_source_numbering_review import seed


@pytest.fixture
def waiting(tmp_path):
    conn, engine = engine_for(tmp_path)
    with closing(conn):
        sub = {**movie_subscription("numbering-http"), "kind": "tv", "tmdb_id": 229192,
               "title": "沧元图", "original_title": None, "season": 1}
        engine.subscription_repo.add(sub)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
            publish_observations(conn, 229192)
        series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
        seed((conn, series, None, None))
        ids = {}
        for episode in (31, 7, 5):
            task, _ = engine.store.create_task(sub, 1, episode)
            ids[episode] = task["id"]
            if episode == 5:
                engine.store.set_fields(task["id"], state="transferring", delivery_hold_reason="identity_original_transfer_review")
                continue
            engine.store.set_fields(task["id"], state="waiting_resource")
            with conn:
                engine.store._add_event_locked(task["id"], sub["id"], "resource_numbering", "searching",
                                               "waiting_resource", "需核对编号")
                conn.execute("UPDATE pipeline_event SET created_at='2099-12-31' WHERE stage='resource_numbering'")
        engine.config.save()
        assert not conn.in_transaction
        yield conn, ids


def test_committed_numbering_evidence_on_fresh_http_requests(waiting, monkeypatch):
    import app.main as main
    from app.runtime import AppServices

    conn, ids = waiting
    services = AppServices()
    monkeypatch.setattr(main.services, "_instance", services)
    try:
        # Exercise the registered routes and request-scoped connections without starting workers.
        with closing(TestClient(main.app)) as api:
            assert api.post("/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"}).status_code == 200

            def read(path, **params):
                result = api.get("/api/v1/" + path, params=params)
                assert result.status_code == 200, (path, result.text)
                return result.json()

            for fresh in (True, False):
                if not fresh:
                    with conn:
                        conn.execute("UPDATE episode_provider_snapshot SET fetched_at='2000-01-01T00:00:00+00:00'")
                before = conn.execute("PRAGMA data_version").fetchone()[0]
                expected = "source_numbering" if fresh else "no_verified_resource"
                summary = read("jobs/summary")
                # Only E31 has an actionable numbering choice. E05 stays held;
                # its historical original-request record is not a human decision.
                assert summary["attentionCount"] == (1 if fresh else 0)
                assert sum(summary["watchFunctions"].values()) == summary["watchFunctions"]["transfer"] == 1
                assert sum(summary["humanFunctions"].values()) == (1 if fresh else 0)
                decisions = {row["id"]:row["reason"] for row in read("reviews/inbox")["items"]}
                assert "media:"+ids[5] not in decisions
                assert decisions.get("media:"+ids[31]) == ("episode_mapping" if fresh else None)
                episodes = {row["episode"]: row for row in read("subscriptions/numbering-http")["episodes"]}
                assert episodes[31]["resourceWait"]["reason"] == expected
                assert episodes[7]["resourceWait"]["reason"] == "no_verified_resource"
                assert episodes[5]["deliveryHeld"] and episodes[5]["watchReason"] == "record"
                key = "media:" + ids[31]
                assert read("jobs/" + key)["resourceWait"]["reason"] == expected
                assert read("jobs/track", ids=key)["items"][0]["resourceWait"]["reason"] == expected
                assert conn.execute("PRAGMA data_version").fetchone()[0] == before
    finally:
        asyncio.run(services.close())


def test_numbering_snapshot_does_not_end_its_callers_transaction(waiting, monkeypatch):
    conn, ids = waiting
    assert actionable_numbering_task_ids(conn) == {ids[31]}
    assert not conn.in_transaction
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE episode_provider_snapshot SET fetched_at='2000-01-01T00:00:00+00:00'")
    assert actionable_numbering_task_ids(conn) == set()
    assert conn.in_transaction
    conn.rollback()
    assert actionable_numbering_task_ids(conn) == {ids[31]}

    def fail(*_):
        raise LookupError("preview failed")

    monkeypatch.setattr("app.services.episode_identity.numbering_review.work_preview", fail)
    for existing in (False, True):
        if existing:
            conn.execute("BEGIN")
        with pytest.raises(LookupError, match="preview failed"):
            actionable_numbering_task_ids(conn)
        assert conn.in_transaction is existing
        if existing:
            conn.rollback()
