"""Keep downloaded enclosure proofs distinct from embedded proofs and their validators."""
import sqlite3

from app.contracts.episode_identity import utc_stamp

VERSION = "v135_external_enclosure_manifest"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE external_source ADD COLUMN enclosure_enabled INTEGER NOT NULL DEFAULT 0 CHECK(enclosure_enabled IN (0,1))")
    conn.execute("ALTER TABLE external_source ADD COLUMN enclosure_checked_at TEXT")
    conn.execute("CREATE INDEX external_enclosure_budget ON external_source(enclosure_checked_at) WHERE enclosure_enabled=1")
    conn.execute("""ALTER TABLE external_atom_manifest ADD COLUMN proof_kind TEXT NOT NULL DEFAULT 'inline'
        CHECK(proof_kind IN ('inline','enclosure'))""")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))
