"""Private, read-only lookup; no client, credentials, network or download fallback."""
import base64
import sqlite3
from collections.abc import Sequence
from datetime import timedelta

from app.contracts.torrent_manifest import (
    MAX_TORRENT_BYTES, TorrentEvidence, catalog_magnet_info_hash, magnet_info_hash, verify_torrent_manifest,
)
from app.pipeline_store import iso, parse_iso, utcnow
from app.services.replacement_sources import replacement_source_key
from app.services.resource_labels import source_key

# At most 16 MiB database-wide, 4 MiB for any one registered source.
MAX_PER_SOURCE = 16
MAX_ALL = 64
MAX_AGE = timedelta(hours=24)


def _feed_proof(conn: sqlite3.Connection, resource_id: str, origin_id: str, url: str) -> tuple[str, TorrentEvidence] | None:
    """Return an info-only envelope for the selected *active origin* on this installation."""
    try:
        expected = magnet_info_hash(url)
    except ValueError:
        return None
    row = conn.execute("""
        SELECT m.metainfo,m.fingerprint,i.share_url,o.source_key,m.link_hash,s.id,o.stale_at
        FROM external_atom_manifest m
        JOIN external_source_item x ON x.source_id=m.source_id AND x.link_hash=m.link_hash AND x.origin_id=m.origin_id
        JOIN external_source s ON s.id=x.source_id AND s.enabled=1 AND s.revision=m.revision
         AND ((m.proof_kind='inline' AND s.kind='rss') OR (m.proof_kind='enclosure' AND s.enclosure_enabled=1))
        JOIN resource_origin o ON o.id=x.origin_id AND o.provider=s.kind AND o.enabled=1 AND o.failure_code IS NULL AND o.transfer_type='magnet'
        JOIN resource_item i ON i.id=o.resource_id AND i.permanent_state IS NULL AND i.transfer_type='magnet'
        WHERE m.origin_id=? AND i.id=? AND m.checked_at BETWEEN ? AND ? AND s.error_code IS NULL
        AND length(m.metainfo) BETWEEN 1 AND ?
        """, (origin_id, resource_id, iso(utcnow() - MAX_AGE), iso(), MAX_TORRENT_BYTES)).fetchone()
    if not row:
        return None
    raw, fingerprint, catalog_url, owner_key, link_key, sid, stale_at = row
    try:
        expiry = parse_iso(stale_at) if stale_at else None
        if (stale_at and (not expiry or expiry <= utcnow()) or catalog_magnet_info_hash(catalog_url) != expected
                or link_key != source_key(replacement_source_key(url)) or owner_key != source_key(sid, link_key)
                or not isinstance(raw, bytes)):
            return None
        encoded = base64.b64encode(raw).decode("ascii")
        evidence = verify_torrent_manifest(url, encoded)
        if evidence.fingerprint != fingerprint:
            return None
        return encoded, evidence
    except (TypeError, ValueError):
        return None

def feed_torrent_manifest(conn: sqlite3.Connection, *, resource_id: str, origin_id: str, url: str) -> str | None:
    proof = _feed_proof(conn, resource_id, origin_id, url)
    return proof[0] if proof else None


def resolve_registered_feed(conn: sqlite3.Connection, magnet: str, subscription_ids: Sequence[str]) -> TorrentEvidence | None:
    """Only use an unambiguous evidence owner in the selected active subscription's work.

    Registered sources are configured by this installation's administrator.
    A site-wide hash hit is not authorization to expose another work's manifest.
    """
    if len(subscription_ids) != 1:
        return None
    try:
        magnet_info_hash(magnet)
    except ValueError:
        return None
    sid = subscription_ids[0]
    sub = conn.execute("""SELECT tmdb_id FROM subscription WHERE id=? AND enabled=1 AND kind='tv'
        AND archived_at IS NULL AND reconcile_token IS NULL""", (sid,)).fetchone()
    if not sub:
        return None
    rows = conn.execute("""SELECT DISTINCT o.resource_id,o.id FROM external_source_item x
        JOIN external_atom_manifest m ON m.origin_id=x.origin_id AND m.source_id=x.source_id AND m.link_hash=x.link_hash
        JOIN external_source s ON s.id=x.source_id AND s.enabled=1 AND s.revision=m.revision
         AND ((m.proof_kind='inline' AND s.kind='rss') OR (m.proof_kind='enclosure' AND s.enclosure_enabled=1))
        JOIN resource_origin o ON o.id=x.origin_id AND o.enabled=1 AND o.provider=s.kind
        WHERE x.link_hash=? AND EXISTS(SELECT 1 FROM resource_media_binding b JOIN catalog_media c ON c.id=b.media_id
           WHERE b.resource_id=o.resource_id AND b.match_state IN ('confirmed','auto')
           AND c.media_kind='tv' AND c.tmdb_id=?)
        AND NOT EXISTS(SELECT 1 FROM resource_media_binding b JOIN catalog_media c ON c.id=b.media_id
           WHERE b.resource_id=o.resource_id AND (c.media_kind!='tv' OR c.tmdb_id IS NOT ?))
        LIMIT 2""", (source_key(replacement_source_key(magnet)), sub[0], sub[0])).fetchall()
    if len(rows) != 1:
        return None
    proof = _feed_proof(conn, rows[0][0], rows[0][1], magnet)
    return proof[1] if proof else None
