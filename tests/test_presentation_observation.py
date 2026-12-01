"""Independent presentation observation tests; no network or provider client."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.application.presentation_observation import (
    PresentationObservation,
    PresentationObservationError,
    PresentationOutcome,
    classify_result,
    observe_presentation,
    settings_fingerprint,
)
from app.migrations import (
    v75_shadow_asset_catalog,
    v78_asset_delivery,
    v80_pipeline_delivery_context,
)


STAMP = "2026-10-18T00:00:00+00:00"
SHA = "a" * 64
REF = "Shows/Example/Season 1/S01E01.strm"


def make_database(path: Path, root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE schema_migration(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE pipeline_task(
            id TEXT PRIMARY KEY, subscription_id TEXT, tmdb_id INTEGER NOT NULL,
            media_kind TEXT NOT NULL, title TEXT NOT NULL, season INTEGER NOT NULL,
            episode INTEGER NOT NULL, state TEXT NOT NULL, cloud_drive_id TEXT,
            cloud_file_id TEXT, cloud_path TEXT, pickcode TEXT,
            strm_expected_sha256 TEXT, local_strm_path TEXT, updated_at TEXT NOT NULL,
            completed_at TEXT, lease_until TEXT, next_run_at TEXT,
            drivemby_gate_json TEXT, failure_stage TEXT, failure_code TEXT,
            failure_detail TEXT, retryable INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE pipeline_event(
            id TEXT PRIMARY KEY, task_id TEXT, subscription_id TEXT, stage TEXT NOT NULL,
            from_state TEXT, to_state TEXT, level TEXT NOT NULL, detail TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE transfer_job(
            id TEXT PRIMARY KEY, drive_id TEXT NOT NULL, state TEXT NOT NULL,
            receive_phase TEXT NOT NULL, discovered_files_json TEXT
        );
        CREATE TABLE transfer_job_task(
            transfer_job_id TEXT NOT NULL REFERENCES transfer_job(id),
            task_id TEXT NOT NULL UNIQUE REFERENCES pipeline_task(id),
            PRIMARY KEY(transfer_job_id,task_id)
        );
        CREATE TABLE job_run(
            id TEXT PRIMARY KEY, module TEXT NOT NULL, kind TEXT NOT NULL,
            title TEXT NOT NULL, source TEXT NOT NULL, target_type TEXT,
            target_id TEXT, mode TEXT, dedupe_key TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', priority INTEGER NOT NULL DEFAULT 50,
            stage TEXT, progress_current INTEGER NOT NULL DEFAULT 0,
            progress_total INTEGER, progress_unit TEXT,
            progress_indeterminate INTEGER NOT NULL DEFAULT 0, failure_code TEXT,
            failure_detail TEXT, metadata_json TEXT NOT NULL DEFAULT '{}',
            cancel_requested INTEGER NOT NULL DEFAULT 0, attempt_count INTEGER NOT NULL DEFAULT 0,
            next_run_at TEXT, lease_until TEXT, created_at TEXT NOT NULL,
            started_at TEXT, updated_at TEXT NOT NULL, completed_at TEXT
        );
        CREATE UNIQUE INDEX idx_job_run_active_dedupe ON job_run(dedupe_key)
          WHERE state IN ('queued','running','waiting_user','waiting_retry');
        CREATE TABLE job_event(
            id TEXT PRIMARY KEY,job_id TEXT NOT NULL REFERENCES job_run(id),stage TEXT,
            from_state TEXT,to_state TEXT,detail TEXT,progress_current INTEGER,
            progress_total INTEGER,created_at TEXT NOT NULL
        );
        """
    )
    with conn:
        v75_shadow_asset_catalog.apply(conn)
        v78_asset_delivery.apply(conn)
        v80_pipeline_delivery_context.apply(conn)
        conn.execute(
            """INSERT INTO asset_root
               (id,path,marker_sha256,device,inode,binding_version,change_seq,health,
                reason,registered_at,updated_at)
               VALUES ('root',?,'marker',1,2,1,1,'healthy','',?,?)""",
            (str(root), STAMP, STAMP),
        )
        conn.execute(
            """INSERT INTO asset_scan
               (id,root_id,binding_version,base_change_seq,status,started_at,lease_until,
                finished_at,reason,strm_count,nfo_count)
               VALUES ('scan','root',1,0,'published',?,?,?,'',1,0)""",
            (STAMP, STAMP, STAMP),
        )
        conn.execute(
            """INSERT INTO pipeline_task
               (id,tmdb_id,media_kind,title,season,episode,state,updated_at,completed_at,
                completion_policy,business_stage,asset_delivery_status)
               VALUES ('task',1,'tv','Example',1,1,'completed',?,?,'asset_delivery_v1',
                       'asset_delivered','delivered')""",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO transfer_job VALUES ('transfer','drive','completed','completed','[]')"
        )
        conn.execute("INSERT INTO transfer_job_task VALUES ('transfer','task')")
        conn.execute(
            """INSERT INTO artifact_write_intent
               (id,root_id,path,cloud_root,binding_version,prepared_change_seq,
                committed_change_seq,expected_sha256,expected_size,drive_id,cloud_path,
                cloud_file_id,pickcode_sha256,state,created_at,committed_at)
               VALUES ('intent','root',?,'/Media',1,0,1,?,20,'drive','/Media/source.mkv',
                       'cloud','pick','committed',?,?)""",
            (REF, SHA, STAMP, STAMP),
        )
        conn.execute(
            """INSERT INTO media_asset
               (id,root_id,path,state,first_seen_scan_id,last_seen_scan_id)
               VALUES ('asset','root',?,'present','scan','scan')""",
            (REF,),
        )
        conn.execute(
            """INSERT INTO asset_version
               (id,asset_id,fingerprint,observation_json,scan_id,created_at)
               VALUES ('version','asset','fingerprint','{}','scan',?)""",
            (STAMP,),
        )
        conn.execute("UPDATE media_asset SET current_version_id='version' WHERE id='asset'")
        conn.execute(
            """INSERT INTO asset_delivery_receipt
               (id,intent_id,task_id,transfer_job_id,asset_id,asset_version_id,root_id,path,
                expected_sha256,drive_id,cloud_path,cloud_root,cloud_file_id,binding_version,
                change_seq,completion_policy,verified_at,committed_at)
               VALUES ('receipt','intent','task','transfer','asset','version','root',?,?,'drive',
                       '/Media/source.mkv','/Media','cloud',1,1,'asset_delivery_v1',?,?)""",
            (REF, SHA, STAMP, STAMP),
        )
        conn.execute("UPDATE pipeline_task SET delivery_receipt_id='receipt' WHERE id='task'")
        conn.execute(
            """INSERT INTO presentation_observation
               (id,root_id,asset_version_id,source_receipt_id,state,created_at,updated_at)
               VALUES ('observation','root','version','receipt','pending',?,?)""",
            (STAMP, STAMP),
        )
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    return conn


@pytest.fixture
def facts(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    conn = make_database(tmp_path / "presentation.sqlite", root)
    yield conn, root
    conn.close()


def add_job(conn: sqlite3.Connection, job_id: str = "job", state: str = "running") -> None:
    with conn:
        conn.execute(
            """INSERT INTO job_run
               (id,module,kind,title,source,target_type,target_id,mode,dedupe_key,state,
                metadata_json,created_at,updated_at)
               VALUES (?,'sync','presentation_observe','Observe','test',
                       'presentation_observation','observation','version',?,?,?, ?,?)""",
            (job_id, f"dedupe-{job_id}", state, "{}", STAMP, STAMP),
        )


def config(root: Path) -> dict:
    return {
        "drivembyObservation": {
            "enabled": True,
            "kind": "tv",
            "tmdbId": 1,
            "sourceId": "source",
            "localRoot": str(root),
            "fileBaseURL": "http://nas:8097",
            "redirectFrom": "http://old:11580",
            "redirectTo": "http://new:11580",
            "revision": "r1",
        }
    }


def credentials(token: str = "secret") -> dict[str, str]:
    return {
        "drivemby.user_id": "user",
        "drivemby.connection_revision": "c1",
        "drivemby.access_token": token,
    }


class FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


def adapter(result, callback=None):
    class FakeAdapter:
        def __init__(self, _client, _binding):
            pass

        async def confirm(self, _expected):
            if callback:
                callback()
            return result

    return FakeAdapter


def test_only_exact_file_evidence_match_can_be_indexed():
    assert classify_result("confirmed", "file_evidence_matches").state == "indexed"
    assert classify_result("confirmed", "playback_works").state == "manual_review"
    assert classify_result("pending", "file_evidence_matches").state == "manual_review"
    pending = classify_result("pending", "http_429", 99999)
    assert (pending.state, pending.retry_after) == ("pending", 99999)


def test_settings_fingerprint_contains_no_secret_and_detects_rotation(facts):
    _conn, root = facts
    first = settings_fingerprint(config(root), credentials("top-secret"))
    second = settings_fingerprint(config(root), credentials("rotated"))
    assert first != second
    assert "top-secret" not in first and len(first) == 64


def test_observe_rejects_settings_rotation_after_matching_evidence(facts):
    conn, root = facts
    context = PresentationObservation(conn).context("observation")
    current = credentials()

    def rotate():
        current["drivemby.access_token"] = "rotated"

    result = SimpleNamespace(
        status="confirmed", reason="file_evidence_matches", retry_after=None
    )
    outcome = asyncio.run(
        observe_presentation(
            context,
            config(root),
            credentials(),
            current_settings=lambda: (config(root), current),
            adapter_factory=adapter(result, rotate),
            client_factory=FakeClient,
        )
    )
    assert (outcome.state, outcome.reason) == (
        "binding_changed",
        "presentation_settings_changed",
    )


def test_commit_indexes_observation_without_changing_delivery_task(facts):
    conn, _root = facts
    add_job(conn)
    service = PresentationObservation(conn)
    context = service.context("observation")
    service.commit(
        context,
        PresentationOutcome("indexed", "file_evidence_matches", STAMP),
        job_id="job",
    )
    observation = service.state("observation")
    task = conn.execute(
        "SELECT state,asset_delivery_status FROM pipeline_task WHERE id='task'"
    ).fetchone()
    assert (observation["state"], observation["last_error"]) == ("indexed", None)
    assert tuple(task) == ("completed", "delivered")


def test_context_rotation_can_only_be_recorded_as_binding_changed(facts):
    conn, _root = facts
    add_job(conn)
    service = PresentationObservation(conn)
    frozen = service.context("observation")
    with conn:
        conn.execute("UPDATE asset_root SET binding_version=2 WHERE id='root'")
    with pytest.raises(PresentationObservationError, match="presentation_context_changed"):
        service.commit(
            frozen,
            PresentationOutcome("indexed", "file_evidence_matches", STAMP),
            job_id="job",
        )
    outcome = service.commit_invalidated(frozen, job_id="job")
    assert outcome.state == "binding_changed"
    assert service.state("observation")["state"] == "binding_changed"
    assert conn.execute("SELECT state FROM pipeline_task WHERE id='task'").fetchone()[0] == "completed"
