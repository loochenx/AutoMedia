"""Disposable presentation proof. Never changes a backfill or write-authority row."""
import sqlite3

from app.contracts.episode_identity import utc_stamp

VERSION = "v136_inventory_display_evidence"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE inventory_display_evidence (
        root_id TEXT PRIMARY KEY, verified_scan TEXT NOT NULL, display_scan TEXT NOT NULL,
        binding_version INTEGER NOT NULL, change_seq INTEGER NOT NULL, verified_at TEXT NOT NULL
    )""")
    # Freeze the authority that actually exists at upgrade, not historical receipts.
    conn.execute("""INSERT INTO inventory_display_evidence
        SELECT r.id,s.id,s.id,r.binding_version,r.change_seq,s.finished_at FROM asset_root r
        JOIN asset_scan s ON s.id=r.published_scan_id AND s.root_id=r.id AND s.status='published'
        JOIN episode_inventory_backfill b ON b.root_id=r.id AND b.scan_id=s.id AND b.completed_at IS NOT NULL
        WHERE r.health='healthy' AND s.binding_version=r.binding_version AND s.base_change_seq=r.change_seq
        AND s.finished_at IS NOT NULL""")

    def invalidate(table: str, event: str, where: str = "1", when: str = "") -> None:
        suffix = event.split()[0].lower()
        conn.execute(f"""CREATE TRIGGER display_proof_{table}_{suffix} AFTER {event} ON {table}
            {('WHEN ' + when) if when else ''} BEGIN DELETE FROM inventory_display_evidence WHERE {where}; END""")

    # The identity relation can join other series; over-invalidation is safe,
    # whereas a per-title guess would miss withdrawn aliases or a redirect.
    for table in ("episode_series", "episode_external_series", "episode_identity", "episode_external_alias",
                  "episode_content_redirect", "episode_asset_identity", "episode_inventory_asset"):
        for event in ("INSERT", "UPDATE", "DELETE"):
            invalidate(table, event)
    invalidate("media_asset", "INSERT", "root_id=NEW.root_id")
    invalidate("media_asset", "DELETE", "root_id=OLD.root_id")
    fields: tuple[str, ...] = ("id", "root_id", "path", "current_version_id", "state")
    invalidate("media_asset", "UPDATE OF " + ",".join(fields), "root_id IN (NEW.root_id,OLD.root_id)",
               " OR ".join(f"NEW.{field} IS NOT OLD.{field}" for field in fields))
    invalidate("asset_version", "UPDATE")
    invalidate("asset_version", "DELETE")
    invalidate("asset_root", "DELETE", "root_id=OLD.id")
    fields = ("id", "path", "device", "inode", "marker_sha256", "binding_version", "change_seq")
    invalidate("asset_root", "UPDATE OF " + ",".join(fields), "root_id=OLD.id",
               " OR ".join(f"NEW.{field} IS NOT OLD.{field}" for field in fields))
    for table in ("asset_scan_observation", "asset_scan_issue"):
        invalidate(table, "INSERT", "display_scan=NEW.scan_id")
        invalidate(table, "DELETE", "display_scan=OLD.scan_id")
        invalidate(table, "UPDATE", "display_scan IN (OLD.scan_id,NEW.scan_id)")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))
