"""Reuse one verified local version without making a new delivery claim."""

import hashlib
import sqlite3
from urllib.parse import parse_qs, urlsplit

from app.application.pipeline_delivery_context import FrozenDeliveryContextV2, validate_episode_binding
from app.contracts.episode_identity import digest
from app.contracts.strm import verify_redirect_signature
from app.services.filesystem_catalog.library import library_source
from .inventory_projection import inventory_projection, projection_enabled


def matches_reuse_stream(content: bytes, key: bytes, context: FrozenDeliveryContextV2) -> bool:
    if hashlib.sha256(key).hexdigest() != context.signing_key_sha256:
        return False
    try:
        url = urlsplit(content.decode('utf-8-sig').strip())
        query = parse_qs(url.query)
        if (url.path.rstrip('/') != '/redirect'
                or any(len(query.get(name, ())) != 1 for name in ('path','pickcode','driveId','sig'))):
            return False
        path, pickcode, drive, signature = (query[name][0] for name in ('path','pickcode','driveId','sig'))
        return drive == context.drive_id and verify_redirect_signature(path,pickcode,drive,signature,key)
    except (ValueError, TypeError):
        return False


def check_reuse_policy(conn: sqlite3.Connection, task: dict, context: FrozenDeliveryContextV2) -> bool:
    """A scan proves content and bytes, with no assurance of requested quality."""
    if not projection_enabled(conn, context.tmdb_id):
        return False
    demand = conn.execute('''SELECT resolution,quality,best_version FROM subscription
        WHERE id=? AND enabled=1 AND archived_at IS NULL AND kind='tv' AND tmdb_id=?
        AND (season IS NULL OR season=?) AND COALESCE(start_episode,1)<=?''',
        (task['subscription_id'],context.tmdb_id,context.season,context.episode)).fetchone()
    return bool(demand and not demand['best_version'] and demand['resolution'] is None and demand['quality'] is None
                and context.quality_policy_sha256 == digest({'resolution':None,'quality':None}))


def validate_reuse(conn: sqlite3.Connection, task: dict, context: FrozenDeliveryContextV2, proof: dict) -> None:
    """Recheck the current generation and mapping in the adoption transaction."""
    validate_episode_binding(conn,task,context)
    source = library_source(asset_id_filter=True) + inventory_projection(request_coordinates=True,filter_tmdb=True)
    if (proof['root_id'] != context.root_id or proof['binding_version'] != context.binding_version
            or not conn.execute(source+'''SELECT 1 FROM inventory i JOIN asset_root r ON r.id=:root
                WHERE i.id=:asset_id AND i.version_id=:asset_version_id AND i.path=:path AND i.sha256=:sha256
                AND i.ownership='managed' AND i.last_seen_scan_id=:scan_id AND r.published_scan_id=:scan_id
                AND r.binding_version=:binding_version AND r.change_seq=:change_seq AND r.path=:local_root
                AND i.episode_id=:episode_id AND i.tmdb_id=:tmdb_id AND i.season=:season AND i.episode=:episode
                AND i.output_tmdb_id=:output_tmdb_id AND i.output_season=:output_season AND i.output_episode=:output_episode''',
                {**proof,'root':proof['root_id'],'local_root':context.local_root,'episode_id':context.episode_identity_id,
                 'tmdb_id':context.tmdb_id,'season':context.season,'episode':context.episode,'output_tmdb_id':context.output_tmdb_id,
                 'output_season':context.output_season,'output_episode':context.output_episode}).fetchone()):
        raise ValueError('identity_inventory_reuse_changed')
