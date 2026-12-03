"""B1 delivery transaction tests; no provider, runtime or pipeline execution."""

import hashlib
import json
import os
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.application.asset_delivery import AssetDelivery, AssetDeliveryError
from app.application.asset_inventory import catalog_transaction, register_root
from app.contracts.asset_delivery import DeliveryRequest
from app.contracts.assets import FilesystemInventory
from app.contracts.strm import redirect_signature
from app.migrations import (
    v75_shadow_asset_catalog,
    v78_asset_delivery,
    v80_pipeline_delivery_context,
)
from app.services.filesystem_catalog.store import CatalogStore


KEY = b"asset-delivery-test-key-32-bytes"
NOW = datetime(2026, 10, 17, 0, 0, tzinfo=timezone.utc)
REF = "Shows/Example/Season 1/S01E01.strm"


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def base_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE schema_migration(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE pipeline_task(
            id TEXT PRIMARY KEY, subscription_id TEXT, tmdb_id INTEGER NOT NULL, media_kind TEXT NOT NULL,
            title TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL,
            state TEXT NOT NULL, cloud_drive_id TEXT, cloud_file_id TEXT,
            cloud_path TEXT, pickcode TEXT, strm_expected_sha256 TEXT,
            local_strm_path TEXT, updated_at TEXT NOT NULL, completed_at TEXT,
            lease_until TEXT, next_run_at TEXT, drivemby_gate_json TEXT,
            failure_stage TEXT, failure_code TEXT, failure_detail TEXT,
            retryable INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE pipeline_event(
            id TEXT PRIMARY KEY, task_id TEXT, subscription_id TEXT, stage TEXT NOT NULL,
            from_state TEXT, to_state TEXT, level TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE transfer_job(
            id TEXT PRIMARY KEY, drive_id TEXT NOT NULL, state TEXT NOT NULL,
            receive_phase TEXT NOT NULL, discovered_files_json TEXT
        );
        CREATE TABLE transfer_job_task(
            transfer_job_id TEXT NOT NULL REFERENCES transfer_job(id),
            task_id TEXT NOT NULL UNIQUE REFERENCES pipeline_task(id),
            PRIMARY KEY(transfer_job_id, task_id)
        );
        CREATE TABLE legacy_business(value TEXT NOT NULL);
        INSERT INTO legacy_business VALUES ('preserved');
    """)
    v75_shadow_asset_catalog.apply(conn)


@pytest.fixture
def setup(tmp_path):
    db_path = tmp_path / "delivery.sqlite"
    conn = connect(db_path)
    with conn:
        base_schema(conn)
        v78_asset_delivery.apply(conn)
        v80_pipeline_delivery_context.apply(conn)
    root = tmp_path / "media"
    root.mkdir()
    (root / Path(REF).parent).mkdir(parents=True)
    root_id = register_root(conn, root, initialize_marker=True, mount_confirmed=True)["id"]
    yield conn, db_path, root, root_id
    conn.close()


def content(
    pickcode: str,
    cloud_path: str = "/Media/Shows/Example/Season 1/S01E01.mkv",
) -> str:
    signature = redirect_signature(cloud_path, pickcode, "drive-a", KEY)
    return (
        "https://media.example/redirect?"
        f"path={cloud_path}&pickcode={pickcode}&driveId=drive-a&sig={signature}"
    )


def add_task(
    conn,
    task_id: str,
    *,
    pickcode: str = "pc1",
    policy: str = "asset_delivery_v1",
    transfer_state: str = "completed",
    cloud_path: str = "/Media/Shows/Example/Season 1/S01E01.mkv",
    frozen_cloud_root: str | None = "/Media",
    expected_relative_path: str | None = REF,
) -> str:
    transfer_id = "transfer-" + task_id
    stamp = NOW.isoformat()
    with conn:
        conn.execute(
            """INSERT INTO pipeline_task
               (id,subscription_id,tmdb_id,media_kind,title,season,episode,state,cloud_drive_id,
                cloud_file_id,transferred_cloud_file_id,cloud_path,pickcode,updated_at,completion_policy,
                asset_delivery_status,frozen_cloud_root,expected_relative_path)
               VALUES (?, 'sub-1',1,'movie','Example',0,0,'generating_strm','drive-a',?,?,
                       ?,?,?,?,'not_started',?,?)""",
            (
                task_id, "file-" + pickcode, "file-" + pickcode,
                cloud_path, pickcode, stamp, policy,
                frozen_cloud_root, expected_relative_path,
            ),
        )
        conn.execute(
            "INSERT INTO transfer_job VALUES (?, 'drive-a', ?, ?, ?)",
            (transfer_id, transfer_state, transfer_state,
             '[{"id":"file-' + pickcode + '"}]'),
        )
        conn.execute(
            "INSERT INTO transfer_job_task VALUES (?, ?)", (transfer_id, task_id),
        )
    return transfer_id


def request(task_id: str, root_id: str, transfer_id: str, payload: str) -> DeliveryRequest:
    raw = payload.encode()
    return DeliveryRequest(
        task_id=task_id, root_id=root_id, relative_path=REF, frozen_cloud_root="/Media",
        binding_version=1,
        transfer_job_id=transfer_id, expected_sha256=hashlib.sha256(raw).hexdigest(),
        expected_size=len(raw),
    )


def prepare(setup, task_id="task-1", payload=None):
    conn, _db_path, _root, root_id = setup
    payload = payload or content("pc1")
    transfer = add_task(conn, task_id, pickcode="pc1")
    service = AssetDelivery(conn)
    intent = service.prepare(request(task_id, root_id, transfer, payload), now=NOW)
    return service, intent, payload


def test_v78_is_additive_disabled_by_default_and_atomic(tmp_path):
    success = connect(tmp_path / "success.sqlite")
    with success:
        base_schema(success)
        success.execute(
            """INSERT INTO pipeline_task
               (id,tmdb_id,media_kind,title,season,episode,state,updated_at)
               VALUES ('legacy',1,'tv','Old',1,1,'pending_delivery',?)""", (NOW.isoformat(),),
        )
        success.execute(
            """INSERT INTO pipeline_task
               (id,tmdb_id,media_kind,title,season,episode,state,updated_at,drivemby_gate_json)
               VALUES ('dual',1,'tv','Pilot',1,2,'awaiting_delivery',?,'{"schema":1}')""",
            (NOW.isoformat(),),
        )
        v78_asset_delivery.apply(success)
    legacy = success.execute(
        "SELECT completion_policy,asset_delivery_status,state FROM pipeline_task WHERE id='legacy'",
    ).fetchone()
    assert tuple(legacy) == ("legacy_emby", "not_applicable", "pending_delivery")
    assert tuple(success.execute(
        "SELECT completion_policy,state FROM pipeline_task WHERE id='dual'",
    ).fetchone()) == ("legacy_dual", "awaiting_delivery")
    assert success.execute("SELECT value FROM legacy_business").fetchone()[0] == "preserved"
    assert success.execute(
        "SELECT version FROM schema_migration WHERE version=?", (v78_asset_delivery.VERSION,),
    ).fetchone()
    success.close()

    failed = connect(tmp_path / "failed.sqlite")
    with failed:
        base_schema(failed)
        failed.execute("CREATE TABLE artifact_write_claim(sentinel TEXT)")
    before = failed.execute("SELECT sql FROM sqlite_master WHERE name='pipeline_task'").fetchone()[0]
    failed.execute("BEGIN")
    with pytest.raises(sqlite3.OperationalError):
        v78_asset_delivery.apply(failed)
    failed.rollback()
    assert failed.execute("SELECT sql FROM sqlite_master WHERE name='pipeline_task'").fetchone()[0] == before
    assert failed.execute("SELECT value FROM legacy_business").fetchone()[0] == "preserved"
    assert not failed.execute(
        "SELECT 1 FROM schema_migration WHERE version=?", (v78_asset_delivery.VERSION,),
    ).fetchone()
    assert not failed.execute(
        "SELECT 1 FROM sqlite_master WHERE name='artifact_write_intent'",
    ).fetchone()
    failed.close()


def test_prepare_requires_frozen_new_policy_and_confirmed_existing_transfer(setup):
    conn, _db, _root, root_id = setup
    payload = content("pc1")
    legacy_transfer = add_task(conn, "legacy", policy="legacy_emby")
    with pytest.raises(AssetDeliveryError, match="delivery_policy_not_enabled"):
        AssetDelivery(conn).prepare(request("legacy", root_id, legacy_transfer, payload))
    assert tuple(conn.execute(
        "SELECT completion_policy,delivery_intent_id FROM pipeline_task WHERE id='legacy'",
    ).fetchone()) == ("legacy_emby", None)
    uncertain_transfer = add_task(conn, "uncertain", transfer_state="pending")
    with pytest.raises(AssetDeliveryError, match="delivery_transfer_not_confirmed"):
        AssetDelivery(conn).prepare(request("uncertain", root_id, uncertain_transfer, payload))
    assert conn.execute("SELECT state FROM transfer_job WHERE id=?", (uncertain_transfer,)).fetchone()[0] == "pending"


def organizer_proof(transfer_id: str, *, source_id: str = "file-source") -> str:
    source_path = "/incoming/raw.S01E01.mkv"
    target_path = "/Media/Shows/Example/Season 1/S01E01.mkv"
    return json.dumps({
        "schema": 1,
        "transferJobId": transfer_id,
        "source": {"id": source_id, "path": source_path, "pickcode": "pc-source"},
        "target": {"id": "file-library", "path": target_path, "pickcode": "pc-library"},
        "targetFolder": "/Media/Shows/Example/Season 1",
        "rule": "size",
        "decision": {
            "rule": "size", "axis": "体积",
            "kept": {"name": "S01E01.mkv", "size": 200, "origin": "library"},
            "removed": [{"name": "raw.S01E01.mkv", "size": 100, "origin": "incoming"}],
        },
    })


def test_kept_existing_proves_original_transfer_and_final_library_file(setup):
    conn, _db, _root, root_id = setup
    transfer = add_task(conn, "kept", pickcode="source")
    with conn:
        conn.execute(
            """UPDATE pipeline_task
                  SET transferred_cloud_file_id='file-source', cloud_file_id='file-library',
                      pickcode='pc-library', organizer_proof_json=?
                WHERE id='kept'""",
            (organizer_proof(transfer),),
        )
    payload = content("pc-library")
    intent = AssetDelivery(conn).prepare(
        request("kept", root_id, transfer, payload), now=NOW,
    )
    assert intent.cloud_file_id == "file-library"


@pytest.mark.parametrize("mutation", ["missing", "source", "target", "transfer", "stale"])
def test_kept_existing_rejects_missing_forged_or_stale_organizer_proof(setup, mutation):
    conn, _db, _root, root_id = setup
    transfer = add_task(conn, f"bad-{mutation}", pickcode="source")
    proof = json.loads(organizer_proof(transfer))
    if mutation == "source":
        proof["source"]["id"] = "forged"
    elif mutation == "target":
        proof["target"]["path"] = "/Media/Other.mkv"
    elif mutation == "transfer":
        proof["transferJobId"] = "old-transfer"
    with conn:
        conn.execute(
            """UPDATE pipeline_task
                  SET transferred_cloud_file_id='file-source', cloud_file_id=?, pickcode=?,
                      organizer_proof_json=? WHERE id=?""",
            (
                "file-source" if mutation == "stale" else "file-library",
                "pc-source" if mutation == "stale" else "pc-library",
                None if mutation == "missing" else json.dumps(proof),
                f"bad-{mutation}",
            ),
        )
    with pytest.raises(AssetDeliveryError, match="delivery_organizer_proof"):
        AssetDelivery(conn).prepare(
            request(f"bad-{mutation}", root_id, transfer, content(
                "pc-source" if mutation == "stale" else "pc-library",
            )),
            now=NOW,
        )


def test_delivery_hold_blocks_prepare_and_commit(setup):
    conn, _db, _root, root_id = setup
    transfer = add_task(conn, "held-before")
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET delivery_hold_reason='config changed' WHERE id='held-before'",
        )
    with pytest.raises(AssetDeliveryError, match="delivery_task_held"):
        AssetDelivery(conn).prepare(
            request("held-before", root_id, transfer, content("pc1")), now=NOW,
        )

    service, intent, payload = prepare(setup, task_id="held-after")
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET delivery_hold_reason='maintenance' WHERE id='held-after'",
        )
    with pytest.raises(AssetDeliveryError, match="delivery_task_held"):
        service.commit(verification, now=NOW)
    assert service.get_intent(intent.id).state == "prepared"


def test_prepared_organizer_journal_is_never_accepted_as_final_proof(setup):
    conn, _db, _root, root_id = setup
    transfer = add_task(conn, "organizing")
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET organizer_intent_json='{}' WHERE id='organizing'",
        )
    with pytest.raises(AssetDeliveryError, match="delivery_organizer_incomplete"):
        AssetDelivery(conn).prepare(
            request("organizing", root_id, transfer, content("pc1")), now=NOW,
        )


@pytest.mark.parametrize(
    ("frozen_root", "cloud_path", "expected_path", "error"),
    [
        (None, "/Media/Shows/Example/Season 1/S01E01.mkv", REF,
         "delivery_mapping_not_frozen"),
        ("/Media", "/MediaX/Shows/S01E01.mkv", REF, "delivery_cloud_path_unsafe"),
        ("/Media", "/Media/Shows/../Secret.mkv", REF, "delivery_cloud_path_unsafe"),
        ("/Media/Shows", "/Media/Shows", REF, "delivery_cloud_path_unsafe"),
        ("/Media", "/Media/Shows/Example/Season 1/S01E01.mkv", "Other.strm",
         "delivery_cloud_mapping_conflict"),
    ],
)
def test_prepare_requires_canonical_frozen_cloud_mapping(
    setup, frozen_root, cloud_path, expected_path, error,
):
    conn, _db, _root, root_id = setup
    payload = content("pc1", cloud_path)
    transfer = add_task(
        conn, "mapping", cloud_path=cloud_path, frozen_cloud_root=frozen_root,
        expected_relative_path=expected_path,
    )
    candidate = request("mapping", root_id, transfer, payload)
    if frozen_root is not None:
        candidate = replace(candidate, frozen_cloud_root=frozen_root)
    with pytest.raises(AssetDeliveryError, match=error):
        AssetDelivery(conn).prepare(candidate, now=NOW)
    assert conn.execute(
        "SELECT delivery_intent_id FROM pipeline_task WHERE id='mapping'",
    ).fetchone()[0] is None


def test_task_claim_freezes_ref_hash_transfer_and_cloud_root(setup):
    conn, _db, _root, root_id = setup
    payload = content("pc1")
    transfer = add_task(conn, "frozen")
    service = AssetDelivery(conn)
    original = request("frozen", root_id, transfer, payload)
    intent = service.prepare(original, now=NOW)
    variants = [
        replace(original, relative_path="Shows/Example/Season 1/S01E02.strm"),
        replace(original, expected_sha256="0" * 64),
        replace(original, transfer_job_id="another-transfer"),
        replace(original, frozen_cloud_root="/Other"),
    ]
    for variant in variants:
        with pytest.raises(AssetDeliveryError, match="delivery_task_intent_conflict"):
            service.prepare(variant, now=NOW + timedelta(seconds=1))
    task = conn.execute(
        "SELECT completion_policy,delivery_intent_id FROM pipeline_task WHERE id='frozen'",
    ).fetchone()
    assert tuple(task) == ("asset_delivery_v1", intent.id)
    assert conn.execute("SELECT COUNT(*) FROM artifact_write_claim").fetchone()[0] == 1


def test_policy_rotation_after_prepare_blocks_commit_without_rewriting_frozen_intent(setup):
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    with service.conn:
        service.conn.execute(
            "UPDATE pipeline_task SET completion_policy='legacy_dual' WHERE id='task-1'",
        )
    retry = service.prepare(
        request("task-1", setup[3], "transfer-task-1", payload),
        now=NOW + timedelta(seconds=1),
    )
    assert retry.id == intent.id
    with pytest.raises(AssetDeliveryError, match="delivery_task_state_conflict"):
        service.commit(verification, now=NOW + timedelta(seconds=2))
    assert service.get_intent(intent.id).state == "prepared"
    assert service.conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0
    assert tuple(service.conn.execute(
        "SELECT completion_policy,state FROM pipeline_task WHERE id='task-1'",
    ).fetchone()) == ("legacy_dual", "generating_strm")


def test_frozen_cloud_mapping_rotation_after_prepare_blocks_commit(setup):
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    with service.conn:
        service.conn.execute(
            "UPDATE pipeline_task SET expected_relative_path='Other.strm' WHERE id='task-1'",
        )
    with pytest.raises(AssetDeliveryError, match="delivery_task_state_conflict"):
        service.commit(verification, now=NOW + timedelta(seconds=1))
    assert service.get_intent(intent.id).state == "prepared"
    assert service.conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0


def test_crash_before_file_write_keeps_recoverable_intent_and_no_delivery_fact(setup):
    service, intent, _payload = prepare(setup)
    with pytest.raises(ValueError, match="file_unavailable"):
        service.recover_file(intent.id, signing_key=KEY, drive_ids=frozenset({"drive-a"}))
    assert service.get_intent(intent.id).state == "prepared"
    assert [row["id"] for row in service.recoverable_intents(root_id=setup[3])] == [intent.id]
    assert service.conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0
    assert service.conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "completed"


def test_crash_after_file_write_recovers_without_provider_or_second_write(setup):
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    path = setup[2] / REF
    first_stat = path.stat()
    assert service.get_intent(intent.id).state == "prepared"
    assert service.conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0

    restarted = AssetDelivery(service.conn)
    recovered = restarted.recover_file(
        intent.id, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    assert recovered.sha256 == verification.sha256
    assert path.stat().st_ino == first_stat.st_ino
    result = restarted.commit(recovered, now=NOW)
    assert result["idempotent"] is False and len(result["receipts"]) == 1
    assert service.conn.execute("SELECT state FROM transfer_job").fetchone()[0] == "completed"


def test_commit_failure_rolls_back_every_business_fact_then_retry_is_atomic(setup):
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    prepared_seq = service.conn.execute("SELECT change_seq FROM asset_root").fetchone()[0]
    with service.conn:
        service.conn.execute("""CREATE TRIGGER fail_delivery_receipt BEFORE INSERT ON asset_delivery_receipt
            BEGIN SELECT RAISE(ABORT, 'injected commit failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected commit failure"):
        service.commit(verification, now=NOW + timedelta(seconds=1))
    assert service.get_intent(intent.id).state == "prepared"
    assert service.conn.execute("SELECT change_seq FROM asset_root").fetchone()[0] == prepared_seq
    assert service.conn.execute("SELECT COUNT(*) FROM media_asset").fetchone()[0] == 0
    assert service.conn.execute("SELECT state FROM pipeline_task").fetchone()[0] == "generating_strm"
    assert service.conn.execute("SELECT COUNT(*) FROM video_size_collection_intent").fetchone()[0] == 0
    with service.conn:
        service.conn.execute("DROP TRIGGER fail_delivery_receipt")
    result = service.commit(verification, now=NOW + timedelta(seconds=2))
    assert len(result["receipts"]) == 1


def test_retry_after_commit_is_idempotent_and_creates_only_the_size_followup(setup):
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    first = service.commit(verification, now=NOW)
    second = service.commit(verification, now=NOW + timedelta(minutes=1))
    prepared_again = service.prepare(
        request("task-1", setup[3], "transfer-task-1", payload),
        now=NOW + timedelta(minutes=2),
    )
    assert first["receipts"][0]["id"] == second["receipts"][0]["id"]
    assert first["receipts"][0]["cloud_root"] == "/Media"
    assert second["idempotent"] is True
    assert prepared_again.id == intent.id and prepared_again.state == "committed"
    assert prepared_again.frozen_cloud_root == "/Media"
    assert service.conn.execute("SELECT COUNT(*) FROM asset_version").fetchone()[0] == 1
    assert service.conn.execute("SELECT COUNT(*) FROM video_size_collection_intent").fetchone()[0] == 1
    assert service.conn.execute("SELECT COUNT(*) FROM presentation_observation").fetchone()[0] == 0
    task = service.conn.execute("SELECT * FROM pipeline_task WHERE id='task-1'").fetchone()
    assert task["state"] == "completed" and task["completion_policy"] == "asset_delivery_v1"
    assert task["asset_delivery_status"] == "delivered"
    assert [tuple(row) for row in service.conn.execute(
        "SELECT from_state,to_state,stage FROM pipeline_event ORDER BY rowid",
    )] == [
        ("generating_strm", "pending_delivery", "strm"),
        ("pending_delivery", "awaiting_delivery", "asset_delivery"),
        ("awaiting_delivery", "completed", "asset_delivery"),
    ]


def test_same_content_tasks_share_one_active_path_and_commit_both(setup):
    service, first, payload = prepare(setup, task_id="task-a")
    transfer_b = add_task(service.conn, "task-b", pickcode="pc1")
    with service.conn:
        service.conn.execute("DELETE FROM transfer_job_task WHERE task_id='task-b'")
        service.conn.execute("DELETE FROM transfer_job WHERE id=?", (transfer_b,))
        service.conn.execute(
            "INSERT INTO transfer_job_task VALUES ('transfer-task-a', 'task-b')",
        )
    second_conn = connect(setup[1])
    second = AssetDelivery(second_conn).prepare(
        request("task-b", setup[3], "transfer-task-a", payload), now=NOW,
    )
    assert second.id == first.id
    verification = service.publish_file(
        first.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    result = service.commit(verification, now=NOW)
    assert len(result["receipts"]) == 2
    assert service.conn.execute("SELECT COUNT(*) FROM artifact_write_intent").fetchone()[0] == 1
    assert service.conn.execute("SELECT COUNT(*) FROM asset_version").fetchone()[0] == 1
    assert {row[0] for row in service.conn.execute("SELECT state FROM pipeline_task")} == {"completed"}
    assert service.conn.execute(
        "SELECT state FROM transfer_job WHERE id='transfer-task-a'",
    ).fetchone()[0] == "completed"
    assert service.conn.execute(
        "SELECT COUNT(*) FROM transfer_job_task WHERE transfer_job_id='transfer-task-a'",
    ).fetchone()[0] == 2
    second_conn.close()


def test_different_content_cannot_join_or_overwrite_an_active_path(setup):
    service, first, payload = prepare(setup, task_id="task-a")
    other = content("pc2")
    transfer_b = add_task(service.conn, "task-b", pickcode="pc2")
    second_conn = connect(setup[1])
    with pytest.raises(AssetDeliveryError, match="delivery_path_busy"):
        AssetDelivery(second_conn).prepare(
            request("task-b", setup[3], transfer_b, other), now=NOW,
        )
    assert not (setup[2] / REF).exists()
    verification = service.publish_file(
        first.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    service.commit(verification, now=NOW)
    assert (setup[2] / REF).read_text() == payload
    second_conn.close()


def test_recovery_never_overwrites_a_different_file_version(setup):
    service, first, payload = prepare(setup, task_id="task-a")
    verification = service.publish_file(
        first.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    service.commit(verification, now=NOW)

    replacement = content("pc2")
    transfer = add_task(service.conn, "task-b", pickcode="pc2")
    intent = service.prepare(request("task-b", setup[3], transfer, replacement), now=NOW)
    unknown = content("pc3")
    (setup[2] / REF).write_text(unknown)
    with pytest.raises(AssetDeliveryError, match="delivery_file_version_conflict"):
        service.publish_file(
            intent.id, replacement, signing_key=KEY,
            drive_ids=frozenset({"drive-a"}), now=NOW,
        )
    assert (setup[2] / REF).read_text() == unknown
    assert service.get_intent(intent.id).state == "prepared"


def test_file_change_after_safe_read_blocks_database_commit(setup):
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    path = setup[2] / REF
    previous = path.stat()
    path.write_text(content("pc3"))
    assert path.stat().st_size == previous.st_size
    path.touch()
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    with pytest.raises(AssetDeliveryError, match="delivery_file_changed_after_verification"):
        service.commit(verification, now=NOW)
    assert service.get_intent(intent.id).state == "prepared"
    assert service.conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0
    assert service.conn.execute("SELECT state FROM pipeline_task").fetchone()[0] == "generating_strm"


def test_publish_safely_creates_missing_parents_and_refuses_symlink_aliases(setup, tmp_path):
    service, intent, payload = prepare(setup)
    parent = setup[2] / Path(REF).parent
    parent.rmdir()
    parent.parent.rmdir()
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    assert verification.sha256 == intent.expected_sha256
    assert (setup[2] / REF).read_text() == payload

    # A fresh root and intent aimed through a directory symlink must not write
    # into the symlink target.
    alias_cloud_path = "/Media/Alias/S01E01.mkv"
    alias_payload = content("pc2", alias_cloud_path)
    transfer = add_task(
        service.conn, "task-alias", pickcode="pc2", cloud_path=alias_cloud_path,
        expected_relative_path="Alias/S01E01.strm",
    )
    alias_ref = "Alias/S01E01.strm"
    outside = tmp_path / "outside"
    outside.mkdir()
    (setup[2] / "Alias").symlink_to(outside, target_is_directory=True)
    raw = alias_payload.encode()
    alias_request = DeliveryRequest(
        task_id="task-alias", root_id=setup[3], relative_path=alias_ref,
        frozen_cloud_root="/Media", binding_version=1, transfer_job_id=transfer,
        expected_sha256=hashlib.sha256(raw).hexdigest(), expected_size=len(raw),
    )
    alias_intent = service.prepare(alias_request, now=NOW)
    with pytest.raises(ValueError, match="delivery_parent_unavailable"):
        service.publish_file(
            alias_intent.id, alias_payload, signing_key=KEY,
            drive_ids=frozenset({"drive-a"}), now=NOW,
        )
    assert not (outside / "S01E01.strm").exists()


def test_staged_scans_from_before_and_during_delivery_cannot_revert_it(setup):
    conn, _db, root, root_id = setup
    store = CatalogStore(conn)
    empty = FilesystemInventory(
        root=str(root), started_at=NOW.isoformat(), finished_at=NOW.isoformat(),
        complete=True, nfo_count=0, assets=[], issues=[],
    )
    with catalog_transaction(conn):
        before = store.begin(root_id, now=NOW)
        store.stage(before, empty, now=NOW)
    service, intent, payload = prepare(setup)
    with catalog_transaction(conn):
        assert store.publish(before, now=NOW) is False
        assert store.scan(before)["reason"] == "local_change_during_scan"
    with catalog_transaction(conn):
        during = store.begin(root_id, now=NOW + timedelta(seconds=1))
        store.stage(during, empty, now=NOW + timedelta(seconds=1))
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    service.commit(verification, now=NOW + timedelta(seconds=2))
    delivered_version = conn.execute(
        "SELECT current_version_id FROM media_asset WHERE root_id=? AND path=?", (root_id, REF),
    ).fetchone()[0]
    with catalog_transaction(conn):
        assert store.publish(during, now=NOW + timedelta(seconds=3)) is False
    assert conn.execute(
        "SELECT current_version_id FROM media_asset WHERE root_id=? AND path=?", (root_id, REF),
    ).fetchone()[0] == delivered_version
    root_row = store.root(root_id)
    assert root_row["published_scan_id"] is None
    assert store.scan("delivery:" + intent.id)["status"] == "delivery"


def test_size_intent_only_binds_and_confirms_an_existing_r3a_job(setup):
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    service.commit(verification, now=NOW)
    pending = service.pending_size_intents()
    assert len(pending) == 1 and pending[0]["state"] == "pending"
    bound = service.bind_size_job(pending[0]["id"], "existing-r3a-job", now=NOW)
    assert bound["state"] == "running" and bound["job_id"] == "existing-r3a-job"
    assert service.bind_size_job(pending[0]["id"], "existing-r3a-job")["job_id"] == "existing-r3a-job"
    finished = service.finish_size_job(
        pending[0]["id"], "existing-r3a-job", succeeded=True, now=NOW,
    )
    assert finished["state"] == "completed"
    assert service.pending_size_intents() == []



def test_active_delivery_execution_is_not_offered_to_recovery(setup):
    service, intent, payload = prepare(setup)
    assert [item['id'] for item in service.recoverable_intents()] == [intent.id]
    with service.execution(intent.id):
        assert service.recoverable_intents() == []
        verification = service.publish_file(intent.id, payload, signing_key=KEY,
                                             drive_ids=frozenset({'drive-a'}))
        service.commit(verification)
    assert service.recoverable_intents() == []


def test_unexpired_delivery_task_lease_defers_recovery(setup):
    service, intent, _payload = prepare(setup)
    conn = setup[0]
    with conn:
        conn.execute("UPDATE pipeline_task SET lease_until='2999-01-01T00:00:00+00:00'")
    assert service.recoverable_intents() == []
    with conn:
        conn.execute('UPDATE pipeline_task SET lease_until=NULL')
    assert [item['id'] for item in service.recoverable_intents()] == [intent.id]


def test_commit_reuses_preexisting_asset_version_id_for_same_fingerprint(setup):
    from uuid import NAMESPACE_URL, uuid5

    conn, _db_path, _root, root_id = setup
    service, intent, payload = prepare(setup)
    verification = service.publish_file(
        intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW,
    )
    asset_id = str(uuid5(NAMESPACE_URL, f"mediaauto:asset:{root_id}:{REF}"))
    task_row = dict(conn.execute("SELECT * FROM pipeline_task WHERE id='task-1'").fetchone())
    observation = {
        "path": REF, "sha256": verification.sha256,
        "size": verification.size, "mtime_ns": verification.mtime_ns,
        "status": "verified", "ownership": "managed",
        "identity": service._identity([task_row]),
        "identity_source": "delivery_receipt",
    }
    fingerprint_fields = {k: v for k, v in observation.items() if k not in {"mtime_ns", "size"}}
    fingerprint = hashlib.sha256(json.dumps(fingerprint_fields, sort_keys=True).encode()).hexdigest()
    preexisting_version_id = "preexisting-legacy-version-id"
    stamp = NOW.isoformat()
    with conn:
        conn.execute(
            """INSERT INTO asset_scan
               (id,root_id,binding_version,base_change_seq,status,started_at,lease_until,finished_at,reason,strm_count,nfo_count)
               VALUES ('legacy-scan',?,1,0,'delivery',?,?,?,'legacy',1,0)""",
            (root_id, stamp, stamp, stamp),
        )
        conn.execute(
            """INSERT INTO media_asset
               (id,root_id,path,state,first_seen_scan_id,last_seen_scan_id)
               VALUES (?,?,?,'present','legacy-scan','legacy-scan')""",
            (asset_id, root_id, REF),
        )
        conn.execute(
            """INSERT INTO asset_version
               (id,asset_id,fingerprint,observation_json,scan_id,created_at)
               VALUES (?,?,?,?,'legacy-scan',?)""",
            (preexisting_version_id, asset_id, fingerprint, json.dumps(observation, sort_keys=True), stamp),
        )
    committed = service.commit(verification, now=NOW)
    receipt = committed["receipts"][0]
    assert receipt["asset_id"] == asset_id
    assert receipt["asset_version_id"] == preexisting_version_id
    assert conn.execute(
        "SELECT current_version_id FROM media_asset WHERE id=?", (asset_id,),
    ).fetchone()[0] == preexisting_version_id
