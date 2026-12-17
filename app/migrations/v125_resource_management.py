"""Additive only. Existing receipts, frozen scopes and player IDs remain unchanged."""

import sqlite3
from datetime import datetime, timezone
from app.migrations import execute_statements

VERSION = "v125_resource_management"


def apply(conn: sqlite3.Connection) -> None:
    execute_statements(
        conn,
        """
    CREATE TABLE resource_command(
        id TEXT PRIMARY KEY,digest TEXT NOT NULL,response TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE transfer_target_binding(
        transfer_id TEXT PRIMARY KEY REFERENCES transfer_job(id),drive_id TEXT NOT NULL,
        work_root TEXT NOT NULL,path TEXT NOT NULL,cid TEXT NOT NULL,
        expected_json TEXT NOT NULL,created_at TEXT NOT NULL,
        UNIQUE(drive_id,cid),UNIQUE(drive_id,path));
    CREATE TABLE cloud_file(
        id TEXT PRIMARY KEY,drive_id TEXT NOT NULL,fid TEXT NOT NULL,
        transfer_id TEXT REFERENCES transfer_job(id),original_path TEXT NOT NULL,
        path TEXT NOT NULL,size INTEGER NOT NULL CHECK(size>0),pickcode TEXT NOT NULL,
        ownership TEXT NOT NULL CHECK(ownership IN ('system','user','unknown','external')),
        state TEXT NOT NULL,identity_json TEXT,observed_at TEXT NOT NULL,UNIQUE(drive_id,fid));
    CREATE INDEX cloud_file_batch ON cloud_file(transfer_id,state);
    CREATE INDEX cloud_file_identity ON cloud_file(identity_json,state);
    CREATE TABLE cloud_file_observation(
        id INTEGER PRIMARY KEY,file_id TEXT NOT NULL REFERENCES cloud_file(id),path TEXT NOT NULL,
        evidence_json TEXT NOT NULL,observed_at TEXT NOT NULL);
    CREATE INDEX file_history ON cloud_file_observation(file_id,id);
    CREATE TABLE cloud_file_reference(
        file_id TEXT NOT NULL REFERENCES cloud_file(id),kind TEXT NOT NULL,owner TEXT NOT NULL,
        active INTEGER NOT NULL CHECK(active IN (0,1)),PRIMARY KEY(file_id,kind,owner));
    CREATE TABLE organize_plan(
        id TEXT PRIMARY KEY,intent TEXT NOT NULL,owner TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL,target TEXT NOT NULL,plan_json TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE UNIQUE INDEX active_organize_target ON organize_plan(target)
        WHERE state IN ('authorized','executing','uncertain');
    CREATE TABLE cloud_operation(
        id TEXT PRIMARY KEY,plan_id TEXT REFERENCES organize_plan(id),action TEXT NOT NULL,
        state TEXT NOT NULL,request_json TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE INDEX cloud_operation_recovery ON cloud_operation(state,created_at);
    CREATE TABLE upgrade_rule(
        id TEXT PRIMARY KEY,root_id TEXT NOT NULL REFERENCES asset_root(id),scope TEXT NOT NULL,
        version INTEGER NOT NULL,enabled INTEGER NOT NULL,policy_json TEXT NOT NULL,
        next_at TEXT NOT NULL,misses INTEGER NOT NULL DEFAULT 0,deleted_at TEXT);
    CREATE UNIQUE INDEX upgrade_scope ON upgrade_rule(root_id,scope) WHERE deleted_at IS NULL;
    CREATE INDEX due_upgrade ON upgrade_rule(enabled,next_at);
    CREATE TABLE upgrade_run(
        id TEXT PRIMARY KEY,root_id TEXT NOT NULL REFERENCES asset_root(id),rule_id TEXT REFERENCES upgrade_rule(id),rule_version INTEGER,
        policy_json TEXT NOT NULL,state TEXT NOT NULL,version INTEGER NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE upgrade_item(
        id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES upgrade_run(id),
        asset_id TEXT NOT NULL REFERENCES media_asset(id),version_id TEXT NOT NULL REFERENCES asset_version(id),
        file_id TEXT REFERENCES cloud_file(id),transfer_id TEXT REFERENCES transfer_job(id),
        state TEXT NOT NULL,reason TEXT NOT NULL,UNIQUE(run_id,asset_id));
    CREATE UNIQUE INDEX active_upgrade_version ON upgrade_item(asset_id)
        WHERE state IN ('authorized','executing','uncertain');
    CREATE TABLE upgrade_attempt(
        version_id TEXT NOT NULL REFERENCES asset_version(id),candidate TEXT NOT NULL,policy TEXT NOT NULL,
        item_id TEXT NOT NULL REFERENCES upgrade_item(id),attempted_at TEXT NOT NULL,
        PRIMARY KEY(version_id,candidate,policy));
    CREATE TABLE upgrade_receipt(
        id TEXT PRIMARY KEY,item_id TEXT UNIQUE NOT NULL REFERENCES upgrade_item(id),
        old_version TEXT NOT NULL REFERENCES asset_version(id),new_version TEXT NOT NULL REFERENCES asset_version(id),
        evidence_json TEXT NOT NULL,committed_at TEXT NOT NULL);
    CREATE TABLE recycle_entry(
        id TEXT PRIMARY KEY,receipt_id TEXT NOT NULL REFERENCES upgrade_receipt(id),
        file_id TEXT NOT NULL REFERENCES cloud_file(id),state TEXT NOT NULL,version INTEGER NOT NULL,
        due_at TEXT NOT NULL,UNIQUE(receipt_id,file_id));
    CREATE INDEX due_recycle ON recycle_entry(state,due_at);
    """,
    )
    conn.execute(
        "INSERT INTO schema_migration VALUES(?,?)",
        (VERSION, datetime.now(timezone.utc).isoformat()),
    )
