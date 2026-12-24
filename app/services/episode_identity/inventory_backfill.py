"""Resumable pages of current, published filesystem evidence."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, utc_stamp
from app.services.episode_identity.display_evidence import remember_verified
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader


PAGE_SIZE = 200
_SHA256 = re.compile(r'[0-9a-f]{64}')


@dataclass(frozen=True, slots=True)
class InventoryBackfillPage:
    scanned: int
    recorded: int
    remaining: bool


def _native_fact(raw: str | None, path: str) -> tuple[int, int, int, str] | None:
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get('status') != 'verified' or data.get('path') != path:
        return None
    identity, sha = data.get('identity'), data.get('sha256')
    if not isinstance(identity, dict) or identity.get('kind') != 'tv' or not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        return None
    tmdb, season, episode = (identity.get(key) for key in ('tmdb_id', 'season', 'episode'))
    if (type(tmdb) is not int or not 0 < tmdb < 2**63 or type(season) is not int or not 0 <= season < 2**63
            or type(episode) is not int or not 0 < episode < 2**63):
        return None
    return tmdb, season, episode, sha


def backfill_inventory_page(conn: sqlite3.Connection, root_id: str, scan_id: str,
                            *, checkpoint: Callable[[], None]) -> InventoryBackfillPage:
    """Confirm the registered mount, then atomically publish one bounded page."""
    if conn.in_transaction:
        raise RuntimeError('identity_inventory_requires_idle_connection')
    root = conn.execute('SELECT * FROM asset_root WHERE id=?', (root_id,)).fetchone()
    if root is None or root['published_scan_id'] != scan_id:
        raise EpisodeIdentityError('identity_inventory_scan_changed')
    with RootReader(Path(root['path'])) as reader:
        verify_binding(reader, dict(root))
        conn.execute('BEGIN IMMEDIATE')
        try:
            result = _backfill_locked(conn, root, scan_id, checkpoint)
            checkpoint()
            conn.commit()
            return result
        finally:
            conn.rollback()


def _backfill_locked(conn: sqlite3.Connection, root: sqlite3.Row, scan_id: str,
                     checkpoint: Callable[[], None]) -> InventoryBackfillPage:
    current = conn.execute('''SELECT r.*,s.finished_at FROM asset_root r JOIN asset_scan s ON s.id=r.published_scan_id
        WHERE r.id=? AND s.id=? AND s.root_id=r.id AND r.health='healthy' AND s.status='published'
        AND s.binding_version=r.binding_version AND s.base_change_seq=r.change_seq
        AND NOT EXISTS(SELECT 1 FROM asset_scan_issue i WHERE i.scan_id=s.id)''', (root['id'], scan_id)).fetchone()
    binding_fields = ('path', 'device', 'inode', 'marker_sha256', 'binding_version', 'change_seq')
    if current is None or any(current[key] != root[key] for key in binding_fields):
        raise EpisodeIdentityError('identity_inventory_scan_changed')
    age = datetime.fromisoformat(utc_stamp()) - datetime.fromisoformat(current['finished_at'])
    if not timedelta(0) <= age < timedelta(minutes=30):
        raise EpisodeIdentityError('identity_inventory_scan_changed')
    head = conn.execute('SELECT * FROM episode_inventory_backfill WHERE root_id=?', (root['id'],)).fetchone()
    if head is not None and head['scan_id'] == scan_id and head['completed_at']:
        return InventoryBackfillPage(0, 0, False)
    after = head['after_path'] if head is not None and head['scan_id'] == scan_id else None
    rows = conn.execute('''SELECT a.path, v.id version_id, v.observation_json version_json, o.observation_json
        FROM media_asset a JOIN asset_version v ON v.id=a.current_version_id AND v.asset_id=a.id
        LEFT JOIN asset_scan_observation o ON o.scan_id=a.last_seen_scan_id AND o.path=a.path
        WHERE a.root_id=? AND a.state='present' AND a.path>? AND a.last_seen_scan_id=?
        AND NOT EXISTS (SELECT 1 FROM episode_inventory_asset p WHERE p.asset_version_id=v.id AND p.binding_version=?)
        ORDER BY a.path LIMIT ?''', (root['id'], after or '', scan_id, root['binding_version'], PAGE_SIZE+1)).fetchall()
    recorded = 0
    for row in rows[:PAGE_SIZE]:
        checkpoint()
        fact = _native_fact(row['observation_json'], row['path'])
        if fact != _native_fact(row['version_json'], row['path']):
            raise EpisodeIdentityError('identity_inventory_version_mismatch')
        if fact is None:
            continue
        conn.execute('INSERT INTO episode_inventory_asset VALUES(?,?,?,?,?,?,?)',
                     (row['version_id'], root['binding_version'], scan_id, *fact))
        recorded += 1
    remaining = len(rows) > PAGE_SIZE
    conn.execute('''INSERT INTO episode_inventory_backfill VALUES(?,?,?,?) ON CONFLICT(root_id) DO UPDATE SET
        scan_id=excluded.scan_id,after_path=excluded.after_path,completed_at=excluded.completed_at''',
        (root['id'], scan_id, rows[PAGE_SIZE-1]['path'] if remaining else None, None if remaining else utc_stamp()))
    if not remaining:
        remember_verified(conn, root["id"], scan_id)
    return InventoryBackfillPage(min(len(rows), PAGE_SIZE), recorded, remaining)
