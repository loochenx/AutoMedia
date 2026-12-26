"""A restart after a committed migration must still verify the pre-migration data."""
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from tools.runtime_acceptance import recovered_update_ready, wait


def test_acceptance_waits_for_component_refresh_after_recovery(monkeypatch):
    from tools import runtime_acceptance

    monkeypatch.setattr(runtime_acceptance.time, "sleep", lambda _: None)
    run = {"id": "pending-recovery", "phase": "succeeded"}
    states = iter([
        {"run": run, "components": []},
        {"run": run, "components": [{"id": "pansou", "canUpdate": True}]},
        {"run": {"id": "daily-check", "phase": "succeeded"},
         "components": [{"id": "automedia", "canUpdate": True}]},
    ])
    assert wait(lambda: recovered_update_ready(next(states))) is True
    assert next(states, None) is None


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    from app.config import AppPaths

    data = tmp_path / "data"
    data.mkdir()
    for name in ("ROOT", "DB", "LOGS", "CACHE", "STRM", "BACKUP"):
        monkeypatch.setattr(AppPaths, name, data if name == "ROOT" else data / getattr(AppPaths, name).name)
    return data


def initialize_before(monkeypatch, version):
    from app import migrations
    from app.db import Database

    with monkeypatch.context() as initial:
        discovered = [entry for entry in migrations.discover() if entry[0] < version]
        initial.setattr(migrations, "discover", lambda: discovered)
        Database.initialize()


def test_retired_beta_recovery_receipt_remains_readable(data):
    from nas_migration import preflight

    revision = "a" * 40
    report = preflight(data, revision, "v4.0.56")
    legacy = dict(report.model_dump(), targetVersion=f"v4.0.53-beta.{revision[:12]}",
                  holdImage=f"ghcr.io/loochenx/automedia:beta-hold-{revision}")
    assert type(report).model_validate(legacy).holdImage == legacy["holdImage"]


def test_committed_migration_cannot_skip_failed_verification(data, monkeypatch):
    from app.db import Database
    from nas_migration import migrate, preflight, read_receipt

    initialize_before(monkeypatch, 115)
    database = data / "automedia.sqlite"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("CREATE TABLE fixture(id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO fixture VALUES('issued')")
    initialize = Database.initialize
    with monkeypatch.context() as fault:
        def corrupt():
            initialize()
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute("DELETE FROM fixture")
        fault.setattr(Database, "initialize", corrupt)
        failure = migrate(data, "a" * 40, "v4.0.51")
        assert (failure.state, failure.stage, failure.code) == ("failed", "verify", "live_migration_changed_facts")
        assert failure == read_receipt(data)
    wrong_target = preflight(data, "b" * 40, "v4.0.52")
    assert wrong_target.code == "migration_checkpoint_mismatch"
    assert wrong_target.nextStep == "review_required"
    assert migrate(data, "b" * 40, "v4.0.52").code == "migration_checkpoint_mismatch"
    assert migrate(data, "a" * 40, "v4.0.51").code == "live_migration_changed_facts"
    assert (data / ".automedia-migration/before.sqlite").is_file()

def test_target_preflight_reports_inflight_job_without_touching_data(data, monkeypatch):
    from app.job_center.store import JobStore
    from nas_migration import migrate, preflight, read_receipt

    initialize_before(monkeypatch, 118)
    database = data / "automedia.sqlite"
    with closing(sqlite3.connect(database)) as conn:
        conn.row_factory = sqlite3.Row
        job = JobStore(conn).enqueue(module="system", kind="runtime_maintenance", source="test", title="私有作业")["job"]
        backup = tuple(conn.iterdump())
    proof = preflight(data, "a" * 40, "v4.0.51")
    assert (proof.state, proof.stage, proof.code, proof.jobs) == ("blocked", "idle", "busy", 1)
    assert proof.blockers.jobIds == [job["id"]]
    assert proof.pendingMigrations == ["v118_retire_size_relay_jobs", "v119_external_sources", "v120_telegram_history", "v121_episode_gap_search",
        "v122_transfer_file_review_outcome", "v123_subscription_source_preference", "v124_source_numbering_review", "v125_resource_management", "v126_prior_download_reuse", "v127_upgrade_preview_options", "v128_upgrade_acquisition", "v129_media_specs_evidence", "v130_automatic_upgrade_budget", "v131_upgrade_acquisition_members", "v132_cloud_directory_intent", "v133_upgrade_rule_checks", "v134_external_atom_manifest", "v135_external_enclosure_manifest", "v136_inventory_display_evidence", "v137_manual_wash_batches", "v138_manual_wash_execution", "v139_manual_wash_acquisition", "v140_manual_wash_followups", "v141_console_account", "v142_transfer_request_evidence", "v143_transfer_observations"]
    assert "私有作业" not in proof.model_dump_json()
    assert read_receipt(data) is None and not (data / ".automedia-migration").exists()
    assert migrate(data, "a" * 40, "v4.0.51").blockers == proof.blockers
    assert read_receipt(data).nextStep == "retry_target"
    with closing(sqlite3.connect(database)) as conn:
        assert tuple(conn.iterdump()) == backup


@pytest.mark.parametrize(("first_pending", "lease_until", "failure_code", "blocked"), [
    (118, None, "file_not_matched", False),
    (118, "2099-01-01T00:00:00Z", "file_not_matched", True),
    (118, None, None, True),
    (117, None, "file_not_matched", True),
])
def test_relay_retirement_preserves_unleased_file_mismatch(data, monkeypatch, first_pending, lease_until,
                                                        failure_code, blocked):
    from nas_migration import migrate, preflight

    initialize_before(monkeypatch, first_pending)
    database = data / "automedia.sqlite"
    stamp = "2026-12-03T16:13:08Z"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("INSERT INTO subscription(id,tmdb_id,kind,title,created_at) VALUES('sub',901,'movie','Film',?)",
                     (stamp,))
        conn.execute(
            """INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,state,
                   failure_code,lease_until,next_run_at,created_at,updated_at)
               VALUES('transfer','sub',901,'movie','Film','transferring',?,?,?,?,?)""",
            (failure_code, lease_until, stamp, stamp, stamp),
        )
        conn.execute(
            "INSERT INTO pipeline_event(id,task_id,subscription_id,stage,created_at) VALUES('event','transfer','sub','transfer',?)",
            (stamp,),
        )
        task = conn.execute("SELECT * FROM pipeline_task").fetchone()
        event = conn.execute("SELECT * FROM pipeline_event").fetchone()
    proof = preflight(data, "a" * 40, "v4.0.53")
    receipt = migrate(data, "a" * 40, "v4.0.53")
    assert proof.state == ("blocked" if blocked else "ready")
    assert receipt.state == ("blocked" if blocked else "succeeded")
    assert proof.blockers.taskIds == receipt.blockers.taskIds == (["transfer"] if blocked else [])
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT * FROM pipeline_task").fetchone() == task
        assert conn.execute("SELECT * FROM pipeline_event").fetchone() == event
        assert bool(conn.execute("SELECT 1 FROM schema_migration WHERE version='v118_retire_size_relay_jobs'")
                    .fetchone()) is (not blocked)


def test_restart_resumes_original_checkpoint_and_exposes_latest_receipt(data, monkeypatch):
    from app.db import Database
    from app.services.system_updates import SystemUpdates
    from nas_migration import migrate, preflight, read_receipt

    initialize_before(monkeypatch, 118)
    database = data / "automedia.sqlite"
    original = database.read_bytes()
    proof = preflight(data, "a" * 40, "v4.0.51")
    assert proof.state == "ready" and proof.pendingMigrations == ["v118_retire_size_relay_jobs", "v119_external_sources", "v120_telegram_history", "v121_episode_gap_search",
        "v122_transfer_file_review_outcome", "v123_subscription_source_preference", "v124_source_numbering_review", "v125_resource_management", "v126_prior_download_reuse", "v127_upgrade_preview_options", "v128_upgrade_acquisition", "v129_media_specs_evidence", "v130_automatic_upgrade_budget", "v131_upgrade_acquisition_members", "v132_cloud_directory_intent", "v133_upgrade_rule_checks", "v134_external_atom_manifest", "v135_external_enclosure_manifest", "v136_inventory_display_evidence", "v137_manual_wash_batches", "v138_manual_wash_execution", "v139_manual_wash_acquisition", "v140_manual_wash_followups", "v141_console_account", "v142_transfer_request_evidence", "v143_transfer_observations"]
    assert database.read_bytes() == original
    assert read_receipt(data) is None

    initialize = Database.initialize
    with monkeypatch.context() as fault:
        def interrupt():
            initialize()
            raise KeyboardInterrupt
        fault.setattr(Database, "initialize", interrupt)
        with pytest.raises(KeyboardInterrupt):
            migrate(data, "a" * 40, "v4.0.51")
    interrupted = read_receipt(data)
    assert (interrupted.state, interrupted.stage, interrupted.nextStep) == ("running", "apply", "resume_target")
    resume = preflight(data, "a" * 40, "v4.0.51")
    assert (resume.state, resume.code, resume.nextStep) == ("blocked", "migration_pending", "resume_target")

    finished = migrate(data, "a" * 40, "v4.0.51")
    assert finished.state == "succeeded" and finished.resumed
    assert finished.holdImage == f"docker.io/loochenx/automedia:hold-{'a' * 40}"
    assert finished.pendingMigrations == proof.pendingMigrations
    assert not (data / ".automedia-migration").exists()
    assert SystemUpdates(data / "offline-channel").status().nasMigration == finished
    assert migrate(data, "a" * 40, "v4.0.51").pendingMigrations == proof.pendingMigrations

@pytest.mark.parametrize("extra,remove,rejected", [
    ("v12_telegram_source", None, False),
    ("v13_telegram_resource", None, False),
    ("v12_telegram_source", "v13_telegram_sources", True),
    ("v999_future_release", None, True),
])
def test_legacy_telegram_records_require_both_current_migrations(data, extra, remove, rejected):
    from app.db import Database
    from nas_migration import migrate

    database = data / "automedia.sqlite"
    Database.initialize()
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("INSERT INTO schema_migration VALUES (?, '2025-01-01')", (extra,))
        if remove:
            conn.execute("DELETE FROM schema_migration WHERE version = ?", (remove,))
        before = set(conn.execute("SELECT * FROM schema_migration"))
    receipt = migrate(data, "a" * 40, "v4.0.51")
    assert receipt.code == ("database_requires_newer_image" if rejected else None)
    assert receipt.state == ("failed" if rejected else "succeeded")
    with closing(sqlite3.connect(database)) as conn:
        assert set(conn.execute("SELECT * FROM schema_migration")) == before


def test_v6312_to_display_and_wash_evidence_primes_only_finished_matching_generation(data, monkeypatch):
    """Upgrade from the exact schema shipped in v6.3.12; activity and receipts stay intact."""
    from datetime import datetime, timezone
    from nas_migration import migrate, preflight
    initialize_before(monkeypatch, 136)
    stamp = datetime.now(timezone.utc).isoformat()
    database = data/"automedia.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        for root in ("ready", "partial"):
            db.execute("""INSERT INTO asset_root(id,path,marker_sha256,device,inode,health,registered_at,updated_at)
                VALUES(?,?,?,1,1,'healthy',?,?)""", (root, f"/offline/{root}", "a"*64, stamp, stamp))
            db.execute("""INSERT INTO asset_scan(id,root_id,binding_version,base_change_seq,status,started_at,lease_until,finished_at)
                VALUES(?,?,1,0,'published',?,?,?)""", (root, root, stamp, stamp, stamp))
            db.execute("UPDATE asset_root SET published_scan_id=id WHERE id=?", (root,))
            db.execute("INSERT INTO episode_inventory_backfill VALUES(?,?,NULL,?)",
                       (root, root, stamp if root=="ready" else None))
        heads = db.execute("SELECT * FROM episode_inventory_backfill ORDER BY root_id").fetchall()
        tables = ["subscription","pipeline_task","transfer_job","asset_delivery_receipt","episode_inventory_asset"]
        before = {t:db.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
    proof = preflight(data, "a"*40, "v6.4.0")
    assert proof.state == "ready" and proof.pendingMigrations == ["v136_inventory_display_evidence", "v137_manual_wash_batches", "v138_manual_wash_execution", "v139_manual_wash_acquisition", "v140_manual_wash_followups", "v141_console_account", "v142_transfer_request_evidence", "v143_transfer_observations"]
    assert migrate(data, "a"*40, "v6.4.0").state == "succeeded"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT root_id,verified_at FROM inventory_display_evidence").fetchall()==[("ready", stamp)]
        assert db.execute("SELECT * FROM episode_inventory_backfill ORDER BY root_id").fetchall()==heads
        assert {t:db.execute(f"SELECT * FROM {t}").fetchall() for t in tables}==before
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",) and not db.execute("PRAGMA foreign_key_check").fetchall()


def test_prefeature_image_rejects_managed_console_database_on_downgrade(data, monkeypatch):
    from app import migrations
    from app.db import Database
    from nas_migration import preflight
    Database.initialize()
    with closing(sqlite3.connect(data / "automedia.sqlite")) as db, db:
        db.execute("UPDATE console_account SET username='fixture',password_verifier='synthetic-verifier',revision='synthetic-revision'")
        original = db.execute("SELECT * FROM console_account").fetchall()
    # Simulate exactly the migrations the preceding official image understands.
    previous = [entry for entry in migrations.discover() if entry[0] < 141]
    monkeypatch.setattr(migrations, "discover", lambda: previous)
    receipt = preflight(data, "a" * 40, "v6.4.4")
    assert receipt.code == "database_requires_newer_image" and receipt.state == "failed"
    with closing(sqlite3.connect(data / "automedia.sqlite")) as db:
        assert db.execute("SELECT * FROM console_account").fetchall() == original
