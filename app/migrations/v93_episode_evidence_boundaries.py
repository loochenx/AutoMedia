"""Version parser projections and hold unqualified work without erasing history."""

import sqlite3
from datetime import datetime, timezone

VERSION = "v93_episode_evidence_boundaries"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE resource_origin ADD COLUMN parser_version INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX resource_origin_parser_version ON resource_origin(parser_version, id)")
    conn.execute("""CREATE INDEX resource_origin_unseasoned_title ON resource_origin(structured_title,parser_version)
        WHERE (structured_kind='tv' OR structured_kind IS NULL) AND structured_season IS NULL AND enabled=1 AND transfer_type='share'""")
    conn.execute("ALTER TABLE pipeline_task ADD COLUMN episode_hold_reason TEXT")
    conn.execute("ALTER TABLE pipeline_task ADD COLUMN episode_held_at TEXT")
    conn.execute("ALTER TABLE resource_candidate ADD COLUMN origin_evidence_sha256 TEXT")
    conn.execute("""CREATE TABLE resource_parse_state (
        version INTEGER PRIMARY KEY, complete INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)""")
    conn.execute("INSERT INTO resource_parse_state(version,updated_at) VALUES (2,?)",
                 (datetime.now(timezone.utc).isoformat(),))
    conn.execute("""CREATE TABLE resource_parse_audit (
        origin_id TEXT NOT NULL REFERENCES resource_origin(id) ON DELETE CASCADE,
        version INTEGER NOT NULL, before_sha256 TEXT NOT NULL, after_sha256 TEXT NOT NULL,
        updated_at TEXT NOT NULL, PRIMARY KEY(origin_id,version))""")
    # Keep this migration purely additive so the already deployed updater can
    # verify all old facts unchanged. Parser-version and alias-policy fences
    # immediately reject old automatic projections; the resumable job owns
    # their later repair, preserving explicit user decisions.
    conn.execute("INSERT INTO schema_migration VALUES (?, ?)",
                 (VERSION, datetime.now(timezone.utc).isoformat()))
