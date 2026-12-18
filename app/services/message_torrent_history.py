"""Read previously authenticated manifest facts; never reuse a transfer authorization."""
from collections.abc import Sequence
from datetime import datetime, timedelta
import json
import sqlite3
from urllib.parse import parse_qsl, urlsplit

from app.contracts.episode_identity import digest, episode_now
from app.contracts.torrent_manifest import TorrentEvidence, catalog_magnet_info_hash, magnet_info_hash
from app.services.episode_identity.torrent_scope import PREFIX, from_origin, from_statement

_MAX_TASKS = 512
_PROOF_AGE = timedelta(days=30)
_MAX_PROOF_BYTES = 16 * 1024

# There is no BTIH index on pre-existing version-6 attestations. Bound the
# indexed *inputs* before looking at JSON or joining candidates. A saturated
# scope yields unknown, not an arbitrary match from a partial result.
_HISTORY = """
WITH tasks AS MATERIALIZED (
    SELECT t.id,t.subscription_id,t.selected_candidate_id
    FROM pipeline_task t INDEXED BY subscription_task_history
    WHERE t.subscription_id IN({marks}) AND t.history_hidden_at IS NULL AND t.updated_at>=:since
    LIMIT :cap
), candidates AS MATERIALIZED (
    SELECT t.id AS task_id,t.subscription_id,c.url,c.origin_id,c.resource_id,
        c.origin_evidence_sha256
    FROM tasks t JOIN resource_candidate c ON c.id=t.selected_candidate_id AND c.task_id=t.id
    WHERE c.selected=1 AND c.transfer_type='magnet'
)
SELECT (SELECT count(*) FROM tasks) AS visible_tasks,
    o.id AS origin_id,t.task_id AS owner,t.url AS approved_url,t.origin_evidence_sha256,
    o.source_key, o.provider, o.enabled, o.stale_at,
    CASE WHEN length(CAST(o.metadata_json AS BLOB))<=:size THEN o.metadata_json END AS metadata_json,
    i.permanent_state, i.share_url, m.created_at AS recorded_at,
    o.source_key AS origin_source_key,o.provider AS origin_provider,s.source_sha256,
    CASE WHEN length(CAST(s.original_json AS BLOB))<=:size THEN s.original_json END AS original_json
FROM candidates t CROSS JOIN subscription sub ON sub.id=t.subscription_id
    AND sub.enabled=1 AND sub.archived_at IS NULL AND sub.reconcile_token IS NULL AND sub.kind='tv'
CROSS JOIN episode_external_series x ON x.tmdb_id=sub.tmdb_id
CROSS JOIN episode_task_binding b ON b.task_id=t.task_id
CROSS JOIN episode_identity e ON e.id=b.episode_id AND e.series_id=x.series_id
CROSS JOIN episode_manual_source_scope m ON m.origin_id=t.origin_id AND m.task_id=t.task_id
    AND m.scan_job_id IS NULL AND m.original_file_id IS NULL
CROSS JOIN resource_origin o ON o.id=m.origin_id AND o.provider='manual_identity'
    AND o.transfer_type='magnet' AND o.resource_id=t.resource_id AND o.failure_code IS NULL
CROSS JOIN resource_item i ON i.id=o.resource_id
CROSS JOIN catalog_media cm ON cm.tmdb_id=sub.tmdb_id AND cm.media_kind='tv'
CROSS JOIN resource_media_binding rb ON rb.resource_id=i.id AND rb.media_id=cm.id
    AND rb.match_state IN ('auto','confirmed')
    AND (SELECT count(*) FROM (SELECT 1 FROM resource_media_binding others
         WHERE others.resource_id=i.id LIMIT 2))=1
CROSS JOIN episode_source_statement_head h ON h.origin_id=o.id AND h.series_id=e.series_id AND h.active=1
CROSS JOIN episode_source_statement s ON s.id=h.statement_id AND s.origin_id=h.origin_id
    AND s.series_id=h.series_id AND s.work_scope=h.work_scope AND s.claim_season=h.claim_season AND s.excluded=0
LIMIT :cap
"""


def resolve_verified_history(conn: sqlite3.Connection, magnet: str,
                             subscription_ids: Sequence[str]) -> TorrentEvidence | None:
    """Read one bounded snapshot scoped to the supplied subscription(s).

    The caller still has to independently match the current target and confirm
    the exact new request; a stale, unknown or conflicting record never submits.
    """
    if not 1 <= len(subscription_ids) <= 100:
        return None
    try:
        wanted = magnet_info_hash(magnet)
        sizes = [v for k, v in parse_qsl(urlsplit(magnet).query, keep_blank_values=True,
                                          max_num_fields=128) if k.lower() == "xl"]
    except ValueError:
        return None
    args: dict[str, str | int] = {f"s{i}": ident for i, ident in enumerate(subscription_ids)}
    sql = _HISTORY.format(marks=",".join(":" + k for k in args))
    now = episode_now()
    # Use a one-day date margin for legacy naive and offset-formatted SQLite
    # timestamps, then enforce the exact, timezone-aware age of the attestation.
    args.update(cap=_MAX_TASKS + 1, size=_MAX_PROOF_BYTES,
                since=(now - _PROOF_AGE - timedelta(days=1)).date().isoformat())
    found: TorrentEvidence | None = None
    for index, row in enumerate(conn.execute(sql, args)):
        if index == _MAX_TASKS or row["visible_tasks"] > _MAX_TASKS:
            return None
        if (not row["enabled"] or row["permanent_state"]
                or not row["source_key"].startswith(PREFIX + "user_upload_v1:")):
            continue
        try:
            if magnet_info_hash(row["approved_url"]) != wanted:
                continue
            if catalog_magnet_info_hash(row["share_url"]) != wanted:
                return None
            stamp = datetime.fromisoformat(row["recorded_at"])
            if not now - _PROOF_AGE <= stamp <= now:
                continue
            if row["stale_at"] and datetime.fromisoformat(row["stale_at"]) <= now:
                continue
            # A later use of an old proof must not mint an independent record
            # with a new TTL that survives revocation of its upstream origin.
            metadata = json.loads(row["metadata_json"])
            if metadata.get("manifestProvenance") != "user_upload_v1" or "torrentEvidenceDerived" in metadata:
                continue
            record = from_origin(dict(row))
            if record is None or record != from_statement(row):
                return None
            if (row["source_key"] != PREFIX + "user_upload_v1:" + digest([row["owner"], record.serialized()])
                    or row["source_sha256"] != row["origin_evidence_sha256"]):
                return None
            record.verify_url(row["approved_url"], exact=True)
            evidence = record.evidence
            if ((sizes and sizes != [str(evidence.total_bytes)]) or
                    (found is not None and found != evidence)):
                return None
            found = evidence
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return None
    return found
