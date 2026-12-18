"""Small, private, expiring cache of inline metadata from a registered Atom source."""
import sqlite3

from app.contracts.episode_identity import utc_stamp

VERSION = "v134_external_atom_manifest"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE external_atom_manifest (
        origin_id TEXT PRIMARY KEY REFERENCES resource_origin(id) ON DELETE CASCADE,
        source_id TEXT NOT NULL, link_hash TEXT NOT NULL,
        revision INTEGER NOT NULL, checked_at TEXT NOT NULL, fingerprint TEXT NOT NULL,
        metainfo BLOB NOT NULL CHECK(typeof(metainfo)='blob' AND length(metainfo) BETWEEN 1 AND 262144),
        FOREIGN KEY(source_id,link_hash) REFERENCES external_source_item(source_id,link_hash) ON DELETE CASCADE
    )""")
    conn.execute("CREATE INDEX external_atom_registered ON external_atom_manifest(source_id,checked_at)")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))
