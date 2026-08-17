"""Merge 115.com and 115cdn.com observations of one share."""

import logging
import json
import sqlite3
import uuid
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping

from app.domain import (
    normalize_share_url,
    resource_access_code,
    resource_share_hash,
    resource_url_hash,
    resource_url_with_access,
)


logger = logging.getLogger("db.migration.v29")
VERSION = "v29_115_share_aliases"


def _share_host(value: str) -> str:
    try:
        from urllib.parse import urlsplit

        return (urlsplit(value or "").hostname or "").lower()
    except ValueError:
        return ""


def _keeper(rows: Iterable[Mapping[str, Any]]) -> Mapping[str, Any]:
    def score(row: Mapping[str, Any]) -> tuple[int, str, str]:
        host = _share_host(str(row.get("share_url") or ""))
        cdn = int(host in {"115cdn.com", "www.115cdn.com", "115cdn.cn", "www.115cdn.cn"})
        return cdn, str(row.get("last_seen_at") or ""), str(row.get("id") or "")

    return max(rows, key=score)


def _repoint_origin_refs(
    conn: sqlite3.Connection, old_id: str, new_id: str
) -> None:
    # The query-result key includes origin_id, so merge collisions before
    # updating the remaining rows.
    rows = conn.execute(
        "SELECT query_id, resource_id, origin_id, rank FROM resource_query_result WHERE origin_id = ?",
        (old_id,),
    ).fetchall()
    for row in rows:
        conn.execute(
            "INSERT OR IGNORE INTO resource_query_result(query_id, resource_id, origin_id, rank) VALUES (?, ?, ?, ?)",
            (row["query_id"], row["resource_id"], new_id, row["rank"]),
        )
    conn.execute("DELETE FROM resource_query_result WHERE origin_id = ?", (old_id,))
    conn.execute("UPDATE resource_candidate SET origin_id = ? WHERE origin_id = ?", (new_id, old_id))
    conn.execute("UPDATE resource_validation_event SET origin_id = ? WHERE origin_id = ?", (new_id, old_id))

    occurrences = conn.execute(
        """SELECT id, resource_id, telegram_message_id, channel_id, message_id,
                  share_hash FROM telegram_resource_occurrence WHERE origin_id = ?""",
        (old_id,),
    ).fetchall()
    for occurrence in occurrences:
        duplicate = conn.execute(
            """SELECT id FROM telegram_resource_occurrence
               WHERE channel_id = ? AND message_id = ? AND share_hash = ? AND id != ?""",
            (
                occurrence["channel_id"], occurrence["message_id"],
                occurrence["share_hash"], occurrence["id"],
            ),
        ).fetchone()
        if duplicate:
            conn.execute("DELETE FROM telegram_resource_occurrence WHERE id = ?", (occurrence["id"],))
        else:
            conn.execute(
                "UPDATE telegram_resource_occurrence SET origin_id = ? WHERE id = ?",
                (new_id, occurrence["id"]),
            )


def _merge_bindings(conn: sqlite3.Connection, old_id: str, new_id: str) -> None:
    bindings = conn.execute(
        "SELECT id, media_id FROM resource_media_binding WHERE resource_id = ?",
        (old_id,),
    ).fetchall()
    for binding in bindings:
        existing = conn.execute(
            """SELECT id FROM resource_media_binding
               WHERE resource_id = ? AND media_id = ? AND id != ?""",
            (new_id, binding["media_id"], binding["id"]),
        ).fetchone()
        if not existing:
            conn.execute(
                "UPDATE resource_media_binding SET resource_id = ? WHERE id = ?",
                (new_id, binding["id"]),
            )
            continue
        conn.execute(
            """INSERT OR IGNORE INTO resource_episode_coverage
               (binding_id, season, episode, coverage_kind, created_at)
               SELECT ?, season, episode, coverage_kind, created_at
                 FROM resource_episode_coverage WHERE binding_id = ?""",
            (existing["id"], binding["id"]),
        )
        conn.execute(
            "UPDATE resource_classification_event SET binding_id = ? WHERE binding_id = ?",
            (existing["id"], binding["id"]),
        )
        conn.execute("DELETE FROM resource_episode_coverage WHERE binding_id = ?", (binding["id"],))
        conn.execute("DELETE FROM resource_media_binding WHERE id = ?", (binding["id"],))


def _merge_origins(
    conn: sqlite3.Connection,
    duplicate_id: str,
    survivor_id: str,
) -> Dict[str, str]:
    origin_map: Dict[str, str] = {}
    origins = conn.execute(
        "SELECT id, provider, source_key FROM resource_origin WHERE resource_id = ?",
        (duplicate_id,),
    ).fetchall()
    for origin in origins:
        existing = conn.execute(
            """SELECT id FROM resource_origin
               WHERE provider = ? AND source_key = ? AND id != ?""",
            (origin["provider"], origin["source_key"], origin["id"]),
        ).fetchone()
        if existing:
            _repoint_origin_refs(conn, origin["id"], existing["id"])
            conn.execute("DELETE FROM resource_origin WHERE id = ?", (origin["id"],))
            origin_map[origin["id"]] = existing["id"]
        else:
            conn.execute(
                "UPDATE resource_origin SET resource_id = ? WHERE id = ?",
                (survivor_id, origin["id"]),
            )
            origin_map[origin["id"]] = origin["id"]
    return origin_map


def _merge_candidates(
    conn: sqlite3.Connection,
    duplicate_id: str,
    survivor_id: str,
    survivor_url: str,
    share_hash: str,
    origin_map: Mapping[str, str],
) -> None:
    rows = conn.execute(
        "SELECT * FROM resource_candidate WHERE resource_id = ?",
        (duplicate_id,),
    ).fetchall()
    for row in rows:
        url = resource_url_with_access(survivor_url, resource_access_code(row["url"]))
        url_hash = resource_url_hash(url)
        conflict = conn.execute(
            """SELECT id FROM resource_candidate
               WHERE task_id = ? AND url_hash = ? AND id != ?""",
            (row["task_id"], url_hash, row["id"]),
        ).fetchone()
        if conflict:
            if row["selected"]:
                conn.execute("UPDATE resource_candidate SET selected = 1 WHERE id = ?", (conflict["id"],))
            conn.execute("DELETE FROM resource_candidate WHERE id = ?", (row["id"],))
            continue
        conn.execute(
            """UPDATE resource_candidate SET resource_id = ?, origin_id = ?, share_hash = ?,
                   url = ?, url_hash = ? WHERE id = ?""",
            (
                survivor_id, origin_map.get(row["origin_id"], row["origin_id"]),
                share_hash, url, url_hash, row["id"],
            ),
        )


def _merge_transfers(
    conn: sqlite3.Connection,
    old_hash: str,
    survivor_url: str,
    share_hash: str,
) -> None:
    rows = conn.execute("SELECT id, url FROM transfer_job WHERE share_hash = ?", (old_hash,)).fetchall()
    for row in rows:
        url = resource_url_with_access(survivor_url, resource_access_code(row["url"]))
        conn.execute(
            "UPDATE transfer_job SET url = ?, url_hash = ?, share_hash = ? WHERE id = ?",
            (url, resource_url_hash(url), share_hash, row["id"]),
        )


def _merge_query_results(
    conn: sqlite3.Connection,
    duplicate_id: str,
    survivor_id: str,
) -> None:
    rows = conn.execute(
        "SELECT query_id, origin_id, rank FROM resource_query_result WHERE resource_id = ?",
        (duplicate_id,),
    ).fetchall()
    for row in rows:
        conn.execute(
            "INSERT OR IGNORE INTO resource_query_result(query_id, resource_id, origin_id, rank) VALUES (?, ?, ?, ?)",
            (row["query_id"], survivor_id, row["origin_id"], row["rank"]),
        )
    conn.execute("DELETE FROM resource_query_result WHERE resource_id = ?", (duplicate_id,))


def _merge_group(conn: sqlite3.Connection, rows: List[Mapping[str, Any]], share_hash: str) -> bool:
    if len(rows) < 2:
        row = rows[0]
        if row["share_hash"] != share_hash:
            conn.execute("UPDATE resource_item SET share_hash = ? WHERE id = ?", (share_hash, row["id"]))
        return False
    keeper = _keeper(rows)
    survivor_id = str(keeper["id"])
    survivor_url = normalize_share_url(str(keeper["share_url"] or ""))
    # Clear the unique key while old aliases still exist.
    conn.execute(
        "UPDATE resource_item SET share_hash = ? WHERE id = ?",
        (f"migration:{uuid.uuid4()}", survivor_id),
    )
    permanent = keeper.get("permanent_state")
    permanent_reason = keeper.get("permanent_reason")
    title = str(keeper.get("title") or "")
    work_title = keeper.get("work_title")
    first_seen = keeper.get("first_seen_at")
    last_seen = keeper.get("last_seen_at")
    for row in rows:
        if row["id"] == survivor_id:
            continue
        permanent = permanent or row.get("permanent_state")
        permanent_reason = permanent_reason or row.get("permanent_reason")
        if len(str(row.get("title") or "")) > len(title):
            title = str(row.get("title") or "")
        work_title = work_title or row.get("work_title")
        first_seen = min(value for value in (first_seen, row.get("first_seen_at")) if value)
        last_seen = max(value for value in (last_seen, row.get("last_seen_at")) if value)
    conn.execute(
        """UPDATE resource_item SET share_hash = ?, share_url = ?, title = ?, work_title = ?,
               first_seen_at = ?, last_seen_at = ?, permanent_state = ?, permanent_reason = ?,
               updated_at = ? WHERE id = ?""",
        (
            share_hash, survivor_url, title, work_title, first_seen, last_seen,
            permanent, permanent_reason, last_seen, survivor_id,
        ),
    )
    for row in rows:
        duplicate_id = str(row["id"])
        if duplicate_id == survivor_id:
            continue
        old_hash = str(row["share_hash"] or "")
        origin_map = _merge_origins(conn, duplicate_id, survivor_id)
        _merge_bindings(conn, duplicate_id, survivor_id)
        _merge_query_results(conn, duplicate_id, survivor_id)
        conn.execute("UPDATE resource_classification_event SET resource_id = ? WHERE resource_id = ?", (survivor_id, duplicate_id))
        conn.execute("UPDATE resource_validation_event SET resource_id = ? WHERE resource_id = ?", (survivor_id, duplicate_id))
        conn.execute(
            "UPDATE telegram_resource_occurrence SET resource_id = ?, share_hash = ? WHERE resource_id = ?",
            (survivor_id, share_hash, duplicate_id),
        )
        _merge_candidates(conn, duplicate_id, survivor_id, survivor_url, share_hash, origin_map)
        _merge_transfers(conn, old_hash, survivor_url, share_hash)
        conn.execute("DELETE FROM resource_search_fts WHERE resource_id = ?", (duplicate_id,))
        conn.execute("DELETE FROM resource_item WHERE id = ?", (duplicate_id,))
    return True


def _dedupe_telegram_origins(conn: sqlite3.Connection) -> int:
    """Collapse repeated messages from one Telegram channel into one source."""
    groups: Dict[tuple[str, str, str], List[Mapping[str, Any]]] = defaultdict(list)
    rows = conn.execute(
        "SELECT id, resource_id, source_name, metadata_json, published_at, last_seen_at FROM resource_origin WHERE provider = 'telegram'"
    ).fetchall()
    for row in rows:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            metadata = {}
        channel = str(metadata.get("telegramChannelId") or row["source_name"] or "")
        groups[(str(row["resource_id"]), str(row["source_name"] or ""), channel)].append(dict(row))
    removed = 0
    for origins in groups.values():
        if len(origins) < 2:
            continue
        keeper = max(origins, key=lambda item: str(item.get("last_seen_at") or ""))
        for origin in origins:
            if origin["id"] == keeper["id"]:
                continue
            _repoint_origin_refs(conn, origin["id"], keeper["id"])
            conn.execute("DELETE FROM resource_origin WHERE id = ?", (origin["id"],))
            removed += 1
        conn.execute(
            """UPDATE resource_origin SET first_seen_at = ?, published_at = ?
               WHERE id = ?""",
            (
                min(str(item.get("published_at") or item.get("last_seen_at") or "") for item in origins),
                max(str(item.get("published_at") or "") for item in origins) or None,
                keeper["id"],
            ),
        )
    return removed


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    groups: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    rows = conn.execute("SELECT * FROM resource_item WHERE cloud_type = '115'").fetchall()
    for row in rows:
        groups[resource_share_hash(row["share_url"])].append(dict(row))
    merged = 0
    normalized = 0
    origins = 0
    with conn:
        for share_hash, group in groups.items():
            if _merge_group(conn, group, share_hash):
                merged += 1
            elif len(group) == 1 and group[0]["share_hash"] != share_hash:
                normalized += 1
        origins = _dedupe_telegram_origins(conn)
        conn.execute("DELETE FROM resource_search_fts")
        conn.execute(
            "INSERT INTO resource_search_fts(resource_id, title, work_title) SELECT id, title, COALESCE(work_title, '') FROM resource_item"
        )
        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, datetime('now'))",
            (VERSION,),
        )
    logger.info(
        "Merged %d cross-host 115 resources, %d Telegram origins and normalized %d hashes",
        merged, origins, normalized,
    )
