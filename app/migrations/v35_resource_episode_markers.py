"""Reparse cumulative Chinese episode markers in existing resource origins."""

import json
import sqlite3
from datetime import datetime, timezone

from app.domain import parse_resource_structure


VERSION = "v35_resource_episode_markers"


def reparse(conn: sqlite3.Connection, version: str = VERSION) -> None:
    """Refresh local structure only; never contacts a provider or changes links."""

    now = datetime.now(timezone.utc).isoformat()
    resource_ids: set[str] = set()
    with conn:
        origins = conn.execute(
            "SELECT id, resource_id, title, work_title FROM resource_origin"
        ).fetchall()
        for origin in origins:
            structure = parse_resource_structure(" ".join(
                str(value) for value in (origin["title"], origin["work_title"])
                if value
            ))
            origin_id = str(origin["id"])
            resource_ids.add(str(origin["resource_id"]))
            conn.execute(
                """UPDATE resource_origin
                      SET structured_kind = ?, structured_title = ?,
                          structured_year = ?, structured_season = ?,
                          structured_episodes_json = ?, coverage_kind = ?,
                          structure_confidence = ?, classified_at = ?
                    WHERE id = ?""",
                (
                    structure.kind,
                    structure.title,
                    structure.year,
                    structure.season,
                    json.dumps(structure.episodes),
                    structure.coverage_kind,
                    structure.confidence,
                    now,
                    origin_id,
                ),
            )
            conn.execute(
                "DELETE FROM resource_origin_coverage WHERE origin_id = ?",
                (origin_id,),
            )
            for group in structure.coverage_groups:
                episodes = group.episodes or (0,)
                kind = (
                    "season_pack"
                    if group.coverage_kind == "season_pack"
                    else ("episode" if group.episodes else "season")
                )
                conn.executemany(
                    """INSERT INTO resource_origin_coverage
                       (origin_id, season, episode, coverage_kind, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    [
                        (origin_id, int(group.season), int(episode), kind, now)
                        for episode in episodes
                    ],
                )

        for resource_id in resource_ids:
            preferred = conn.execute(
                """SELECT origin.id, origin.structured_kind,
                          origin.structured_title, origin.structured_year,
                          origin.structured_season, origin.structure_confidence
                     FROM resource_origin origin
                    WHERE origin.resource_id = ?
                    ORDER BY origin.enabled DESC, origin.structure_confidence DESC,
                             origin.trust_score DESC, origin.last_seen_at DESC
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
                      SET structured_kind = ?, structured_title = ?,
                          structured_year = ?, structured_season = ?,
                          structured_episode_count = ?, updated_at = ?
                    WHERE id = ?""",
                (
                    preferred["structured_kind"],
                    preferred["structured_title"],
                    preferred["structured_year"],
                    preferred["structured_season"],
                    int(episode_count or 0),
                    now,
                    resource_id,
                ),
            )

        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
            (version, now),
        )


def apply(conn: sqlite3.Connection) -> None:
    reparse(conn)
