"""DB-only orchestration tests for delivery-created size intents."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.job_center.delivery_size_intents import DeliverySizeIntentError, DeliverySizeIntents
from app.job_center.store import JobStore


NOW = datetime(2026, 10, 18, tzinfo=timezone.utc)
SHA_A = "a" * 64
SHA_B = "b" * 64
BUNDLE = "c" * 64
POINTER = "d" * 64


class AssetCatalogFake:
    def __init__(self):
        self.calls = []

    def enqueue_scan(self, root_id, source="manual", *, now=None):
        self.calls.append((root_id, source, now))
        return {"jobId": "scan-1", "deduplicated": len(self.calls) > 1}


@pytest.fixture()
def setup():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE asset_root(
            id TEXT PRIMARY KEY,path TEXT,binding_version INTEGER,health TEXT,reason TEXT
        );
        CREATE TABLE asset_version(
            id TEXT PRIMARY KEY,asset_id TEXT,fingerprint TEXT,observation_json TEXT,scan_id TEXT,created_at TEXT
        );
        CREATE TABLE media_asset(
            id TEXT PRIMARY KEY,root_id TEXT,path TEXT,current_version_id TEXT,state TEXT
        );
        CREATE TABLE asset_delivery_receipt(
            id TEXT PRIMARY KEY,asset_version_id TEXT,root_id TEXT,path TEXT,
            expected_sha256 TEXT,binding_version INTEGER,committed_at TEXT
        );
        CREATE TABLE video_size_collection_intent(
            id TEXT PRIMARY KEY,root_id TEXT,asset_version_id TEXT,source_receipt_id TEXT,
            path TEXT,strm_sha256 TEXT,state TEXT,job_id TEXT,created_at TEXT,
            updated_at TEXT,last_error TEXT
        );
        CREATE TABLE video_size_schedule(
            root_id TEXT PRIMARY KEY,enabled INTEGER,auto_publish INTEGER
        );
        CREATE TABLE video_size_publication(
            generation TEXT PRIMARY KEY,root_id TEXT,job_id TEXT UNIQUE,state TEXT,
            bundle_sha256 TEXT,pointer_sha256 TEXT,confirmed_at TEXT
        );
        CREATE TABLE job_run(
            id TEXT PRIMARY KEY,module TEXT NOT NULL,kind TEXT NOT NULL,title TEXT NOT NULL,
            source TEXT NOT NULL,target_type TEXT,target_id TEXT,mode TEXT,dedupe_key TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued',priority INTEGER NOT NULL DEFAULT 50,stage TEXT,
            progress_current INTEGER NOT NULL DEFAULT 0,progress_total INTEGER,progress_unit TEXT,
            progress_indeterminate BOOLEAN NOT NULL DEFAULT 0,failure_code TEXT,failure_detail TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',cancel_requested BOOLEAN NOT NULL DEFAULT 0,
            attempt_count INTEGER NOT NULL DEFAULT 0,next_run_at TEXT,lease_until TEXT,
            created_at TEXT NOT NULL,started_at TEXT,updated_at TEXT NOT NULL,completed_at TEXT
        );
        CREATE UNIQUE INDEX job_active_dedupe ON job_run(dedupe_key)
            WHERE state IN ('queued','running','waiting_user','waiting_retry');
        CREATE TABLE job_event(
            id TEXT PRIMARY KEY,job_id TEXT,stage TEXT,from_state TEXT,to_state TEXT,detail TEXT,
            progress_current INTEGER,progress_total INTEGER,created_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO asset_root VALUES ('root-1','/media',1,'healthy','')"
    )
    asset_catalog = AssetCatalogFake()
    class Center(SimpleNamespace):
        pass
    center = Center(conn=conn, store=JobStore(conn), asset_catalog=asset_catalog)
    from app.job_center.capabilities import JobExecution
    from app.config import AppConfig
    service = DeliverySizeIntents(JobExecution(conn, center.store, lambda _: None, lambda x: x, AppConfig))
    yield SimpleNamespace(conn=conn, center=center, service=service, asset_catalog=asset_catalog)
    conn.close()


def add_intent(h, suffix: str, *, sha: str = SHA_A, path: str | None = None):
    ref = path or f"电影/{suffix}.strm"
    asset_id = f"asset-{suffix}"
    version_id = f"version-{suffix}"
    receipt_id = f"receipt-{suffix}"
    intent_id = f"intent-{suffix}"
    observation = {
        "path": ref,
        "sha256": sha,
        "size": 123,
        "mtime_ns": 456,
        "status": "verified",
        "ownership": "managed",
    }
    h.conn.execute(
        "INSERT INTO asset_version VALUES (?,?,?,?,?,?)",
        (version_id, asset_id, "fingerprint", json.dumps(observation), "delivery:1", NOW.isoformat()),
    )
    h.conn.execute(
        "INSERT INTO media_asset VALUES (?,?,?,?,?)",
        (asset_id, "root-1", ref, version_id, "present"),
    )
    h.conn.execute(
        "INSERT INTO asset_delivery_receipt VALUES (?,?,?,?,?,?,?)",
        (receipt_id, version_id, "root-1", ref, sha, 1, NOW.isoformat()),
    )
    h.conn.execute(
        "INSERT INTO video_size_collection_intent VALUES (?,?,?,?,?,?, 'pending',NULL,?,?,NULL)",
        (intent_id, "root-1", version_id, receipt_id, ref, sha, NOW.isoformat(), NOW.isoformat()),
    )
    h.conn.commit()
    return intent_id, version_id, receipt_id, ref


def enable(h, *, auto_publish=True):
    h.conn.execute(
        "INSERT OR REPLACE INTO video_size_schedule VALUES ('root-1',1,?)",
        (int(auto_publish),),
    )
    h.conn.commit()


def row(h, intent_id):
    return dict(h.conn.execute(
        "SELECT * FROM video_size_collection_intent WHERE id=?", (intent_id,),
    ).fetchone())


def confirmed_report(job_id, refs, *, binding=1):
    return {
        "root_id": "root-1",
        "binding_version": binding,
        "job_id": job_id,
        "entries": [{"ref": ref, "strm_sha256": sha} for ref, sha in refs],
        "entry_times": {
            ref: {"observed_at": NOW.isoformat(), "expires_at": "2026-11-18T00:00:00+00:00"}
            for ref, _sha in refs
        },
    }


def add_confirmed_publication(h, job_id):
    h.conn.execute(
        "INSERT INTO video_size_publication VALUES ('generation-1','root-1',?,'confirmed',?,?,?)",
        (job_id, BUNDLE, POINTER, NOW.isoformat()),
    )


def test_disabled_policy_keeps_pending_visible_and_does_not_enqueue(setup):
    intent_id, *_ = add_intent(setup, "a")
    result = setup.service.enqueue_due(NOW)
    assert result["disabled"] == 1 and result["claimed"] == 0
    assert row(setup, intent_id)["state"] == "pending"
    assert row(setup, intent_id)["last_error"] == "size_maintenance_disabled"
    assert setup.conn.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 0


def test_preview_only_policy_does_not_enqueue_repeated_delivery_jobs(setup):
    intent_id, *_ = add_intent(setup, "a")
    enable(setup, auto_publish=False)
    for _ in range(2):
        assert setup.service.enqueue_due(NOW)["queued"] == 0
    assert row(setup, intent_id)["state"] == "pending"
    assert setup.conn.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 0


def test_delivery_incomplete_root_waits_for_independent_inventory_and_keeps_pending(setup):
    first, *_ = add_intent(setup, "a")
    second, *_ = add_intent(setup, "b")
    enable(setup)
    setup.conn.execute(
        "UPDATE asset_root SET health='incomplete',reason='local_change_pending' WHERE id='root-1'"
    )
    setup.conn.commit()
    result = setup.service.enqueue_due(NOW)
    assert result["scan_requests"] == 0
    assert setup.asset_catalog.calls == []
    assert {row(setup, first)["state"], row(setup, second)["state"]} == {"pending"}
    assert setup.conn.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 0


def test_healthy_root_groups_pending_intents_into_one_existing_worker_job(setup):
    first, _, _, first_ref = add_intent(setup, "a")
    second, _, _, second_ref = add_intent(setup, "b")
    enable(setup)
    result = setup.service.enqueue_due(NOW)
    assert result == {
        "pending": 2, "claimed": 2, "queued": 1, "scan_requests": 0,
        "disabled": 0, "failed": 0, "recovered": 0,
    }
    jobs = setup.conn.execute("SELECT * FROM job_run").fetchall()
    assert len(jobs) == 1 and jobs[0]["source"] == "delivery"
    metadata = json.loads(jobs[0]["metadata_json"])
    assert metadata["deliverySizeIntentIds"] == [first, second]
    assert metadata["selectedRefs"] == [first_ref, second_ref]
    assert {row(setup, first)["job_id"], row(setup, second)["job_id"]} == {jobs[0]["id"]}
    assert setup.service.enqueue_due(NOW)["claimed"] == 0


def test_running_existing_size_job_claims_intent_without_replacing_worker(setup):
    intent_id, *_ = add_intent(setup, "a")
    enable(setup, auto_publish=False)
    result = setup.center.store.enqueue(
        module="system", kind="strm_video_size_maintain", title="维护原视频大小",
        source="manual", target_type="asset_root", target_id="root-1",
        mode="manual_maintain", metadata={"bindingVersion": 1},
    )
    job_id = result["job"]["id"]
    setup.conn.execute("UPDATE job_run SET state='running' WHERE id=?", (job_id,))
    setup.conn.commit()
    assert setup.service.enqueue_due(NOW)["queued"] == 0
    assert row(setup, intent_id)["job_id"] == job_id
    assert setup.conn.execute("SELECT COUNT(*) FROM job_run").fetchone()[0] == 1


def test_queued_manual_job_keeps_its_manual_publish_semantics_when_intent_is_merged(setup):
    intent_id, *_ = add_intent(setup, "a")
    enable(setup, auto_publish=False)
    result = setup.center.store.enqueue(
        module="system", kind="strm_video_size_maintain", title="维护原视频大小",
        source="manual", target_type="asset_root", target_id="root-1",
        mode="manual_maintain",
        metadata={"bindingVersion": 1, "automatic": False, "publish": True},
    )
    job_id = result["job"]["id"]
    setup.service.enqueue_due(NOW)
    metadata = json.loads(setup.center.store.get(job_id)["metadata_json"])
    assert metadata["automatic"] is False and metadata["publish"] is True
    assert metadata["deliverySizeIntentIds"] == [intent_id]


@pytest.mark.parametrize("terminal", ["failed", "cancelled", "succeeded"])
def test_terminal_or_cancelled_job_claim_is_recovered_without_deleting_receipt(setup, terminal):
    intent_id, _, receipt_id, _ = add_intent(setup, "a")
    enable(setup)
    setup.service.enqueue_due(NOW)
    old_job = row(setup, intent_id)["job_id"]
    setup.conn.execute("UPDATE job_run SET state=? WHERE id=?", (terminal, old_job))
    setup.conn.commit()
    result = setup.service.enqueue_due(NOW)
    assert result["recovered"] == 1 and row(setup, intent_id)["state"] == "running"
    assert row(setup, intent_id)["job_id"] != old_job
    assert setup.conn.execute(
        "SELECT COUNT(*) FROM asset_delivery_receipt WHERE id=?", (receipt_id,),
    ).fetchone()[0] == 1


def test_confirmed_ack_transaction_completes_only_exact_version_ref_and_sha(setup):
    intent_id, _, receipt_id, ref = add_intent(setup, "a")
    enable(setup, auto_publish=True)
    setup.service.enqueue_due(NOW)
    job_id = row(setup, intent_id)["job_id"]
    with setup.conn:
        add_confirmed_publication(setup, job_id)
        result = setup.service.reconcile_confirmed(
            job_id, "generation-1", BUNDLE, POINTER,
            confirmed_report(job_id, [(ref, SHA_A)]), now=NOW,
        )
    assert result == {"completed": 1, "failed": 0, "retried": 0}
    assert row(setup, intent_id)["state"] == "completed"
    assert setup.conn.execute(
        "SELECT COUNT(*) FROM asset_delivery_receipt WHERE id=?", (receipt_id,),
    ).fetchone()[0] == 1


def test_unconfirmed_or_different_generation_cannot_complete_intent(setup):
    intent_id, _, _, ref = add_intent(setup, "a")
    enable(setup)
    setup.service.enqueue_due(NOW)
    job_id = row(setup, intent_id)["job_id"]
    with pytest.raises(RuntimeError, match="size_intent_transaction_required"):
        setup.service.reconcile_confirmed(
            job_id, "generation-1", BUNDLE, POINTER,
            confirmed_report(job_id, [(ref, SHA_A)]), now=NOW,
        )
    with pytest.raises(DeliverySizeIntentError, match="size_intent_publication_not_confirmed"):
        with setup.conn:
            add_confirmed_publication(setup, job_id)
            setup.service.reconcile_confirmed(
                job_id, "different-generation", BUNDLE, POINTER,
                confirmed_report(job_id, [(ref, SHA_A)]), now=NOW,
            )
    assert row(setup, intent_id)["state"] == "running"


def test_missing_or_wrong_sha_evidence_returns_intent_to_pending_for_retry(setup):
    intent_id, _, _, ref = add_intent(setup, "a")
    enable(setup)
    setup.service.enqueue_due(NOW)
    job_id = row(setup, intent_id)["job_id"]
    with setup.conn:
        add_confirmed_publication(setup, job_id)
        result = setup.service.reconcile_confirmed(
            job_id, "generation-1", BUNDLE, POINTER,
            confirmed_report(job_id, [(ref, SHA_B)]), now=NOW,
        )
    assert result == {"completed": 0, "failed": 0, "retried": 1}
    assert row(setup, intent_id)["state"] == "pending"
    assert row(setup, intent_id)["job_id"] is None


def test_same_ref_and_sha_from_before_delivery_does_not_fulfil_new_asset_version(setup):
    intent_id, _, _, ref = add_intent(setup, "a")
    enable(setup)
    setup.service.enqueue_due(NOW)
    job_id = row(setup, intent_id)["job_id"]
    report = confirmed_report(job_id, [(ref, SHA_A)])
    report["entry_times"][ref]["observed_at"] = "2026-10-17T23:59:59+00:00"
    with setup.conn:
        add_confirmed_publication(setup, job_id)
        result = setup.service.reconcile_confirmed(
            job_id, "generation-1", BUNDLE, POINTER, report, now=NOW,
        )
    assert result == {"completed": 0, "failed": 0, "retried": 1}
    assert row(setup, intent_id)["state"] == "pending"


@pytest.mark.parametrize("change", ["asset_version", "binding"])
def test_superseded_asset_or_rebound_root_is_never_marked_completed(setup, change):
    intent_id, _, receipt_id, ref = add_intent(setup, "a")
    enable(setup)
    setup.service.enqueue_due(NOW)
    job_id = row(setup, intent_id)["job_id"]
    if change == "asset_version":
        setup.conn.execute(
            "INSERT INTO asset_version VALUES ('new-version','asset-a','new',?,'scan-2',?)",
            (json.dumps({"path": ref, "sha256": SHA_B}), NOW.isoformat()),
        )
        setup.conn.execute("UPDATE media_asset SET current_version_id='new-version' WHERE id='asset-a'")
    else:
        setup.conn.execute("UPDATE asset_root SET binding_version=2 WHERE id='root-1'")
    setup.conn.commit()
    with setup.conn:
        add_confirmed_publication(setup, job_id)
        result = setup.service.reconcile_confirmed(
            job_id, "generation-1", BUNDLE, POINTER,
            confirmed_report(job_id, [(ref, SHA_A)]), now=NOW,
        )
    assert result == {"completed": 0, "failed": 1, "retried": 0}
    assert row(setup, intent_id)["state"] == "failed"
    assert setup.conn.execute(
        "SELECT COUNT(*) FROM asset_delivery_receipt WHERE id=?", (receipt_id,),
    ).fetchone()[0] == 1
