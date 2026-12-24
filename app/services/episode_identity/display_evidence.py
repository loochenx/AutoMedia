"""A read-only bridge across an unchanged scan publish and its asynchronous identity pass."""

import sqlite3


def remember_verified(conn: sqlite3.Connection, root_id: str, scan_id: str) -> None:
    # Run inside the final backfill transaction. Never promote a scan to ready.
    conn.execute("""INSERT OR REPLACE INTO inventory_display_evidence
        SELECT r.id,s.id,s.id,r.binding_version,r.change_seq,s.finished_at FROM asset_root r
        JOIN asset_scan s ON s.root_id=r.id AND s.id=r.published_scan_id
        JOIN episode_inventory_backfill b ON b.root_id=r.id AND b.scan_id=s.id AND b.completed_at IS NOT NULL
        WHERE r.id=? AND s.id=? AND r.health='healthy' AND s.status='published'
          AND s.binding_version=r.binding_version AND s.base_change_seq=r.change_seq""", (root_id, scan_id))


def bridge_publication(conn: sqlite3.Connection, root_id: str, prior: str | None, new: str) -> None:
    # The standalone shadow catalog and older schemas do not have this optional
    # display table. The asset/identity triggers revoke proof on actual changes.
    if not prior or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inventory_display_evidence'").fetchone():
        return
    # Verify both path sets AND every complete physical observation byte. Current
    # asset versions/states and every relation used by the identity projection
    # have been guarded since the last completed backfill. No read-side full scans.
    conn.execute("""UPDATE inventory_display_evidence SET display_scan=:new
        WHERE root_id=:root AND display_scan=:old AND verified_scan=:old
        AND EXISTS (SELECT 1 FROM asset_root r JOIN asset_scan s ON s.id=r.published_scan_id
            JOIN asset_scan p ON p.id=:old AND p.root_id=r.id AND p.status='published'
            JOIN episode_inventory_backfill b ON b.root_id=r.id AND b.scan_id=p.id AND b.completed_at IS NOT NULL
            WHERE r.id=:root AND s.id=:new AND s.root_id=r.id AND s.status='published' AND r.health='healthy'
              AND r.binding_version=inventory_display_evidence.binding_version AND r.change_seq=inventory_display_evidence.change_seq
              AND s.binding_version=p.binding_version AND s.base_change_seq=p.base_change_seq
              AND s.binding_version=r.binding_version AND s.base_change_seq=r.change_seq
              AND NOT EXISTS(SELECT 1 FROM asset_scan x WHERE x.root_id=r.id AND x.id NOT IN (:old,:new)
                AND x.started_at>=p.finished_at))
        AND NOT EXISTS(SELECT 1 FROM asset_scan_issue WHERE scan_id IN (:old,:new))
        AND NOT EXISTS(SELECT 1 FROM media_asset WHERE root_id=:root AND (state='missing_candidate'
              OR (state='present' AND last_seen_scan_id IS NOT :new)))
        AND (SELECT COUNT(*) FROM asset_scan_observation WHERE scan_id=:old)=
            (SELECT COUNT(*) FROM asset_scan_observation WHERE scan_id=:new)
        AND NOT EXISTS(SELECT 1 FROM asset_scan_observation n LEFT JOIN asset_scan_observation p
            ON p.scan_id=:old AND p.path=n.path WHERE n.scan_id=:new
              AND (p.path IS NULL OR n.observation_json IS NOT p.observation_json))""",
        {"root": root_id, "old": prior, "new": new})
