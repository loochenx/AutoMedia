"""Persist multi-season coverage parsed from resource-origin titles."""

import json
import sqlite3
from datetime import datetime, timezone

from app.domain import parse_resource_structure


VERSION = "v33_resource_origin_coverage"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS resource_origin_coverage (
                origin_id TEXT NOT NULL,
                season INTEGER NOT NULL,
                episode INTEGER NOT NULL DEFAULT 0,
                coverage_kind TEXT NOT NULL
                    CHECK(coverage_kind IN ('episode', 'season_pack', 'season')),
                created_at DATETIME NOT NULL,
                PRIMARY KEY(origin_id, season, episode),
                FOREIGN KEY(origin_id) REFERENCES resource_origin(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_resource_origin_coverage_lookup
                ON resource_origin_coverage(origin_id, season, episode);
            """
        )
        origins = conn.execute(
            """SELECT id, resource_id, title, work_title
                 FROM resource_origin"""
        ).fetchall()
        resource_ids: set[str] = set()
        for origin in origins:
            structure = parse_resource_structure(" ".join(
                str(value) for value in (origin["title"], origin["work_title"])
                if value
            ))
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
                    origin["id"],
                ),
            )
            for group in structure.coverage_groups:
                values = group.episodes or (0,)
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
                        (origin["id"], group.season, episode, kind, now)
                        for episode in values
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
                    preferred["structured_kind"], preferred["structured_title"],
                    preferred["structured_year"], preferred["structured_season"],
                    int(episode_count or 0), now, resource_id,
                ),
            )

        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
            (VERSION, now),
        )
