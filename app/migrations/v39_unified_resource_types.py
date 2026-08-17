"""Make share, ed2k and magnet first-class resource types."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v39_unified_resource_types"


def _add_column(conn: sqlite3.Connection, statement: str) -> None:
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def _type_for_url(value: object) -> str:
    url = str(value or "").strip().lower()
    if url.startswith("ed2k://"):
        return "ed2k"
    if url.startswith("magnet:"):
        return "magnet"
    return "share"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        # Keep the operation explicit so v38 databases and older fixtures both
        # converge without dropping any historical rows.
        _add_column(
            conn,
            "ALTER TABLE transfer_job ADD COLUMN transfer_type TEXT NOT NULL DEFAULT 'share'",
        )
        for row in conn.execute("SELECT id, share_url, transfer_type FROM resource_item").fetchall():
            kind = _type_for_url(row["share_url"])
            if row["transfer_type"] != kind:
                conn.execute("UPDATE resource_item SET transfer_type = ? WHERE id = ?", (kind, row["id"]))
        for row in conn.execute("SELECT id, resource_id, transfer_type FROM resource_origin").fetchall():
            parent = conn.execute("SELECT transfer_type FROM resource_item WHERE id = ?", (row["resource_id"],)).fetchone()
            kind = str((parent["transfer_type"] if parent else row["transfer_type"]) or "share")
            if kind not in {"share", "ed2k", "magnet"}:
                kind = "share"
            conn.execute("UPDATE resource_origin SET transfer_type = ? WHERE id = ?", (kind, row["id"]))
            if kind != "share":
                conn.execute("UPDATE resource_origin SET access_code = NULL WHERE id = ?", (row["id"],))
        for row in conn.execute("SELECT id, url, transfer_type FROM resource_candidate").fetchall():
            kind = _type_for_url(row["url"])
            if row["transfer_type"] != kind:
                conn.execute("UPDATE resource_candidate SET transfer_type = ? WHERE id = ?", (kind, row["id"]))
        for row in conn.execute("SELECT id, url, transfer_type FROM transfer_job").fetchall():
            kind = _type_for_url(row["url"])
            if row["transfer_type"] != kind:
                conn.execute("UPDATE transfer_job SET transfer_type = ? WHERE id = ?", (kind, row["id"]))

        conn.execute("CREATE INDEX IF NOT EXISTS idx_resource_item_transfer_seen ON resource_item(transfer_type, last_seen_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_resource_origin_transfer_item ON resource_origin(transfer_type, resource_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_resource_candidate_transfer_task ON resource_candidate(transfer_type, task_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_transfer_active_type_url ON transfer_job(drive_id, transfer_type, url_hash, target_dir)")
        conn.execute("INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)", (VERSION, now))
