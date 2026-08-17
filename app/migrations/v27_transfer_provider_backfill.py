"""Backfill normalized provider fields from existing safe submit metadata."""

import json
import logging
import sqlite3
from datetime import datetime, timezone


logger = logging.getLogger("db.migration.v27")
VERSION = "v27_transfer_provider_backfill"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT id, submit_result_json FROM transfer_job WHERE submit_result_json IS NOT NULL"
    ).fetchall()
    with conn:
        for row in rows:
            try:
                payload = json.loads(row[1] or "{}")
            except (TypeError, ValueError):
                continue
            result = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(result, dict):
                continue
            status = payload.get("receiveStatus")
            if not isinstance(status, dict):
                status = {}
            code = result.get("provider_code") or result.get("providerCode")
            provider_id = result.get("provider_receive_id") or result.get("providerReceiveId")
            state = (
                result.get("provider_state") or result.get("providerState")
                or status.get("state")
                or ("duplicate" if result.get("duplicate") else None)
            )
            refs = result.get("provider_file_refs") or result.get("providerFileRefs") or []
            target = result.get("provider_target_cid") or result.get("providerTargetCid")
            message = result.get("provider_message") or result.get("providerMessage")
            progress = result.get("provider_progress") or result.get("providerProgress")
            checked = status.get("recordAt") or payload.get("duplicateSearchAt")
            conn.execute(
                """UPDATE transfer_job SET
                   provider_code = COALESCE(provider_code, ?),
                   provider_receive_id = COALESCE(provider_receive_id, ?),
                   provider_receive_state = COALESCE(provider_receive_state, ?),
                   provider_file_refs_json = CASE
                       WHEN provider_file_refs_json IS NULL AND ? != '[]' THEN ?
                       ELSE provider_file_refs_json END,
                   provider_target_cid = COALESCE(provider_target_cid, ?),
                   provider_message = COALESCE(provider_message, ?),
                   provider_progress = COALESCE(provider_progress, ?),
                   provider_checked_at = COALESCE(provider_checked_at, ?)
                   WHERE id = ?""",
                (
                    str(code)[:64] if code not in (None, "") else None,
                    str(provider_id)[:128] if provider_id not in (None, "") else None,
                    str(state)[:64] if state not in (None, "") else None,
                    json.dumps(refs, ensure_ascii=False), json.dumps(refs, ensure_ascii=False),
                    str(target)[:128] if target not in (None, "") else None,
                    str(message)[:240] if message not in (None, "") else None,
                    float(progress) if progress not in (None, "") else None,
                    str(checked) if checked not in (None, "") else None,
                    row[0],
                ),
            )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
