"""Collapse historical duplicate observations of the same source."""

import json
import logging
import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, Iterable, Tuple


logger = logging.getLogger("db.migration.v20")
VERSION = "v20_resource_origin_dedupe"


def _text(value: Any) -> str:
    return str(value or "").strip()


def _telegram_message_id(metadata_json: Any) -> str:
    try:
        return _text(json.loads(str(metadata_json or "{}")).get("telegramMessageId"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return ""


def _identity(origin: Dict[str, Any]) -> Tuple[str, ...]:
    """Return an origin identity scoped to one resource item.

    A PanSou source is a search-channel observation.  Its title and access
    code are mutable metadata, so neither belongs to its identity.  Telegram
    has a stronger stable identity: the indexed message ID or original URL.
    """
    provider = _text(origin.get("provider")).casefold()
    name = _text(origin.get("source_name")).casefold()
    published = _text(origin.get("published_at"))
    source_url = _text(origin.get("source_url"))
    if provider == "telegram":
        message_id = _telegram_message_id(origin.get("metadata_json"))
        return (provider, "message", message_id or source_url or name, published)
    if provider == "pansou":
        return (provider, "channel", name, published)
    return (provider, "source", source_url or name, published)


def _choose_keeper(origins: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    return max(
        origins,
        key=lambda item: (
            int(bool(item.get("enabled"))),
            int(bool(item.get("access_code"))),
            int(bool(_text(item.get("source_url")))),
            int(item.get("trust_score") or 0),
            _text(item.get("last_seen_at")),
            _text(item.get("first_seen_at")),
        ),
    )


def _longest(values: Iterable[Any]) -> str:
    return max((_text(value) for value in values), key=len, default="")


def _latest(values: Iterable[Any]) -> Any:
    return max((value for value in values if value), default=None)


def _earliest(values: Iterable[Any]) -> Any:
    return min((value for value in values if value), default=None)


def collapse_duplicate_origins(conn: sqlite3.Connection) -> int:
    """Merge duplicates and repoint all dependent, non-destructive history."""
    groups: Dict[Tuple[str, ...], list[Dict[str, Any]]] = defaultdict(list)
    for raw in conn.execute("SELECT * FROM resource_origin").fetchall():
        origin = dict(raw)
        groups[(str(origin["resource_id"]), *_identity(origin))].append(origin)

    removed = 0
    for origins in groups.values():
        if len(origins) < 2:
            continue
        keeper = _choose_keeper(origins)
        duplicates = [item for item in origins if item["id"] != keeper["id"]]
        source_url = _text(keeper.get("source_url")) or _longest(
            item.get("source_url") for item in origins
        )
        access_code = _text(keeper.get("access_code")) or _longest(
            item.get("access_code") for item in origins
        )
        title = _longest(item.get("title") for item in origins) or keeper["title"]
        work_title = _longest(item.get("work_title") for item in origins) or None
        enabled = int(any(bool(item.get("enabled")) for item in origins))
        stale_at = None if any(not item.get("stale_at") for item in origins) else _latest(
            item.get("stale_at") for item in origins
        )
        conn.execute(
            """UPDATE resource_origin SET source_url = ?, title = ?, work_title = ?,
                   access_code = ?, published_at = COALESCE(published_at, ?),
                   trust_score = ?, enabled = ?, first_seen_at = ?, last_seen_at = ?,
                   stale_at = ?, failure_code = CASE WHEN ? THEN NULL ELSE failure_code END,
                   failure_detail = CASE WHEN ? THEN NULL ELSE failure_detail END
               WHERE id = ?""",
            (
                source_url or None, title, work_title, access_code or None,
                _earliest(item.get("published_at") for item in origins),
                max(int(item.get("trust_score") or 0) for item in origins), enabled,
                _earliest(item.get("first_seen_at") for item in origins),
                _latest(item.get("last_seen_at") for item in origins), stale_at,
                enabled, enabled, keeper["id"],
            ),
        )
        for duplicate in duplicates:
            # The query-result primary key includes origin_id.  Remove only
            # collisions first, then preserve remaining query history by
            # pointing it at the canonical source row.
            conn.execute(
                """DELETE FROM resource_query_result
                   WHERE origin_id = ? AND EXISTS (
                       SELECT 1 FROM resource_query_result keeper_result
                        WHERE keeper_result.query_id = resource_query_result.query_id
                          AND keeper_result.resource_id = resource_query_result.resource_id
                          AND keeper_result.origin_id = ?
                   )""",
                (duplicate["id"], keeper["id"]),
            )
            conn.execute(
                "UPDATE resource_query_result SET origin_id = ? WHERE origin_id = ?",
                (keeper["id"], duplicate["id"]),
            )
            conn.execute(
                "UPDATE resource_candidate SET origin_id = ? WHERE origin_id = ?",
                (keeper["id"], duplicate["id"]),
            )
            conn.execute(
                "UPDATE resource_validation_event SET origin_id = ? WHERE origin_id = ?",
                (keeper["id"], duplicate["id"]),
            )
            conn.execute("DELETE FROM resource_origin WHERE id = ?", (duplicate["id"],))
            removed += 1
    return removed


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    removed = collapse_duplicate_origins(conn)
    logger.info("Collapsed %d duplicate resource origins", removed)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, datetime.now().astimezone().isoformat()),
    )
