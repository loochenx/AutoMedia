"""Repair ed2k links truncated at the first space, and re-derive their coverage.

Two defects are cleaned up here, both from the same ingest path:

* The link extractor terminated an ed2k URI at the first whitespace, so any
  link whose filename contained a space was stored as a stub such as
  ``ed2k://|file|A``.  Such a link cannot be handed to 115 at all.  The full
  URI is still present in the origin title and in the indexed Telegram message,
  so it is recovered from there and written back in place — the row keeps its
  id, so its candidates and bindings survive.
* Coverage for an offline-download link was derived from the whole caption, so
  a single-episode file posted under ``【更184集】`` claimed 184 episodes.  It
  is re-derived from the link's own filename, exactly as ingest now does.

Only ed2k/magnet resources are touched; 网盘 shares keep caption coverage.
"""

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Dict, List, Optional

from app.domain import (
    ED2K_LINK_PATTERN,
    MAGNET_LINK_PATTERN,
    parse_download_link_structure,
    parse_resource_structure,
    resource_share_hash,
    resource_url_hash,
)

VERSION = "v44_ed2k_link_repair"

_LINK_RE = re.compile(f"{ED2K_LINK_PATTERN}|{MAGNET_LINK_PATTERN}", re.I)


def _is_truncated_ed2k(url: str) -> bool:
    """A well-formed ed2k always carries name, size and hash fields."""

    return url.lower().startswith("ed2k://") and not _LINK_RE.fullmatch(url)


def _source_texts(conn: sqlite3.Connection, resource_id: str) -> List[str]:
    """Every text this resource was extracted from, longest-lived first."""

    texts: List[str] = []
    origins = conn.execute(
        "SELECT id, title, work_title FROM resource_origin WHERE resource_id = ?",
        (resource_id,),
    ).fetchall()
    for origin in origins:
        texts.extend(str(value) for value in (origin["title"], origin["work_title"]) if value)
        rows = conn.execute(
            """SELECT message.text_excerpt
                 FROM telegram_resource_occurrence occurrence
                 JOIN telegram_message message
                   ON message.id = occurrence.telegram_message_id
                WHERE occurrence.origin_id = ?""",
            (origin["id"],),
        ).fetchall()
        texts.extend(str(row["text_excerpt"]) for row in rows if row["text_excerpt"])
    return texts


def _recover(conn: sqlite3.Connection, resource_id: str, stub: str) -> Optional[str]:
    """Find the full URI the stub was cut from.

    The stub is a prefix of the real link, so the first full link that extends
    it is the one this row was created from: a caption carrying several links
    truncates them in order, and the first match is what claimed this row.
    """

    for text in _source_texts(conn, resource_id):
        for match in _LINK_RE.finditer(text):
            candidate = match.group(0)
            if candidate != stub and candidate.startswith(stub):
                return candidate
    return None


def _repair_links(conn: sqlite3.Connection, now: str) -> None:
    rows = conn.execute(
        """SELECT id, share_url FROM resource_item
            WHERE transfer_type IN ('ed2k', 'magnet')"""
    ).fetchall()
    for row in rows:
        stub = str(row["share_url"] or "")
        if not _is_truncated_ed2k(stub):
            continue
        recovered = _recover(conn, str(row["id"]), stub)
        if not recovered:
            continue
        share_hash = resource_share_hash(recovered)
        clash = conn.execute(
            "SELECT id FROM resource_item WHERE share_hash = ? AND id != ?",
            (share_hash, row["id"]),
        ).fetchone()
        if clash:
            # The repaired link already exists as its own row; merging the two
            # would move candidates and bindings, which a migration must not do.
            continue
        conn.execute(
            "UPDATE resource_item SET share_url = ?, share_hash = ?, updated_at = ? WHERE id = ?",
            (recovered, share_hash, now, row["id"]),
        )
        conn.execute(
            "UPDATE resource_origin SET health_url_hash = ? WHERE resource_id = ?",
            (resource_url_hash(recovered), row["id"]),
        )


def _rewrite_coverage(conn: sqlite3.Connection, now: str) -> None:
    origins = conn.execute(
        """SELECT origin.id, origin.resource_id, origin.title, origin.work_title,
                  item.share_url
             FROM resource_origin origin
             JOIN resource_item item ON item.id = origin.resource_id
            WHERE item.transfer_type IN ('ed2k', 'magnet')"""
    ).fetchall()
    resource_ids: Dict[str, None] = {}
    for origin in origins:
        structure = parse_download_link_structure(
            parse_resource_structure(" ".join(
                str(value) for value in (origin["title"], origin["work_title"]) if value
            )),
            str(origin["share_url"] or ""),
        )
        resource_ids[str(origin["resource_id"])] = None
        conn.execute(
            """UPDATE resource_origin
                  SET structured_season = ?, structured_episodes_json = ?,
                      coverage_kind = ?, structure_confidence = ?, classified_at = ?
                WHERE id = ?""",
            (
                structure.season,
                json.dumps(structure.episodes),
                structure.coverage_kind,
                structure.confidence,
                now,
                origin["id"],
            ),
        )
        conn.execute(
            "DELETE FROM resource_origin_coverage WHERE origin_id = ?", (origin["id"],)
        )
        for group in structure.coverage_groups:
            episodes = group.episodes or (0,)
            kind = (
                "season_pack"
                if group.coverage_kind == "season_pack"
                else ("episode" if group.episodes else "season")
            )
            conn.executemany(
                """INSERT OR REPLACE INTO resource_origin_coverage
                   (origin_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (origin["id"], int(group.season), int(episode), kind, now)
                    for episode in episodes
                ],
            )

    for resource_id in resource_ids:
        preferred = conn.execute(
            """SELECT id FROM resource_origin
                WHERE resource_id = ?
                ORDER BY enabled DESC, structure_confidence DESC,
                         trust_score DESC, last_seen_at DESC
                LIMIT 1""",
            (resource_id,),
        ).fetchone()
        if not preferred:
            continue
        episode_count = conn.execute(
            """SELECT COUNT(*) AS n FROM resource_origin_coverage
                WHERE origin_id = ? AND episode > 0""",
            (preferred["id"],),
        ).fetchone()["n"]
        conn.execute(
            """UPDATE resource_item
                  SET structured_episode_count = ?, updated_at = ?
                WHERE id = ?""",
            (int(episode_count or 0), now, resource_id),
        )


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction; a nested
    # `with conn` would commit it early.
    _repair_links(conn, now)
    _rewrite_coverage(conn, now)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
