"""Project subscription decisions consistently, without reading provider data remotely."""
import json
import sqlite3

from app.pipeline_store.selection_capability import blocked_source_ids, selection_snapshot
from app.application.delivery_reservation import TRANSFER_RECONCILIATION_CODES

_RECORD_CODES = (TRANSFER_RECONCILIATION_CODES - {"transfer_timeout", "identity_prior_acquisition_requires_reconciliation"}) | {
    "identity_original_transfer_review", "identity_mapping_changed", "resource_evidence_changed",
    "original_transfer_failed", "original_file_content_changed",
}
# Queue membership uses cheap local facts. Even a complete historical manifest
# is read-only until a safe exact-file reader exists; never run per-row preflights.
WATCH_REASON_SQL = f"""
CASE WHEN task.state IN ('completed','cancelled','adopted') THEN NULL
 WHEN task.state='awaiting_selection' AND task.id IN (SELECT value FROM json_each(?)) THEN 'no_selectable_source'
 WHEN COALESCE(task.delivery_hold_reason, CASE WHEN task.state='failed' THEN task.failure_code END)
      IN ({",".join(repr(code) for code in sorted(_RECORD_CODES))}) THEN 'record'
 WHEN task.state='failed' AND task.delivery_hold_reason IS NULL
    AND task.failure_code='identity_prior_acquisition_requires_reconciliation'
    AND EXISTS (
      SELECT 1 FROM delivery_reservation d JOIN episode_transfer_submission s
        ON s.drive_id=d.drive_id AND s.source_sha256=d.chosen_source_sha256 AND s.no_effect_at IS NULL
      JOIN transfer_job j ON j.id=s.transfer_job_id
      WHERE d.id=task.delivery_reservation_id AND
        CASE WHEN json_valid(j.submit_result_json) THEN json_type(j.submit_result_json,'$.snapshotTruncated') END IS NOT 'false'
    ) THEN 'incomplete_history'
 WHEN task.state='failed' AND task.delivery_hold_reason IS NULL
    AND task.failure_code='identity_prior_acquisition_requires_reconciliation' THEN 'record'
END
"""


def watch_reasons(conn: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    with selection_snapshot(conn):
        return {row[0]: row[1] for row in conn.execute(
            f"SELECT task.id, {WATCH_REASON_SQL} FROM pipeline_task task WHERE task.id IN (SELECT value FROM json_each(?))",
            (blocked_source_ids(conn, ids), json.dumps(ids)),
        ) if row[1]}


def delivery_numbering_warnings(conn: sqlite3.Connection, tmdb_id: int) -> dict[tuple[int, int], str]:
    """Flag historical same-number mappings against the active index, never rewrite a receipt."""
    from pathlib import PurePosixPath

    from app.security import redact_sensitive
    from app.services.episode_identity.season_guard import season_collision_sql

    collision = season_collision_sql("series.active_snapshot_id", "json_extract(e.proof_json,'$.query.season')",
                                     "t.tmdb_id", "t.season")
    rows = conn.execute(f"""
        SELECT t.season,t.episode,json_extract(e.proof_json,'$.query.season'),
               json_extract(e.proof_json,'$.file.original_relative_path')
        FROM pipeline_task t JOIN episode_task_file_evidence e ON e.task_id=t.id
        JOIN asset_delivery_receipt a ON a.task_id=t.id
        JOIN media_asset m ON m.current_version_id=a.asset_version_id AND m.state='present'
        JOIN episode_identity i ON i.id=e.episode_id JOIN episode_series series ON series.id=i.series_id
        WHERE t.tmdb_id=? AND t.media_kind='tv' AND json_valid(e.proof_json)
          AND json_extract(e.proof_json,'$.query.mode')='auto'
          AND json_extract(e.proof_json,'$.query.variant_id') IS NULL
          AND json_extract(e.proof_json,'$.query.season')>t.season AND t.season>0
          AND json_extract(e.proof_json,'$.query.episodes[0]')=t.episode
          AND ({collision})""", (tmdb_id,))
    return {(s, ep): f"来源标记 S{declared:02d}E{ep:02d}，与入库季号不一致。原文件 {redact_sensitive(PurePosixPath(path).name)[:180]}"
            for s, ep, declared, path in rows if isinstance(path, str) and isinstance(declared, int)}
