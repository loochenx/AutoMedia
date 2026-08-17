"""Rebuild persisted resource titles with the stricter display-title parser."""

import sqlite3
from datetime import datetime, timezone

from app.domain import parse_resource_structure


VERSION = "v34_resource_title_cleanup"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with conn:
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
                          coverage_kind = ?, structure_confidence = ?,
                          classified_at = ?
                    WHERE id = ?""",
                (
                    structure.kind,
                    structure.title,
                    structure.year,
                    structure.season,
                    structure.coverage_kind,
                    structure.confidence,
                    now,
                    origin["id"],
                ),
            )

        for resource_id in resource_ids:
            preferred = conn.execute(
                """SELECT structured_kind, structured_title,
                          structured_year, structured_season
                     FROM resource_origin
                    WHERE resource_id = ?
                    ORDER BY enabled DESC, structure_confidence DESC,
                             trust_score DESC, last_seen_at DESC
                    LIMIT 1""",
                (resource_id,),
            ).fetchone()
            if not preferred:
                continue
            conn.execute(
                """UPDATE resource_item
                      SET structured_kind = ?, structured_title = ?,
                          structured_year = ?, structured_season = ?,
                          updated_at = ?
                    WHERE id = ?""",
                (
                    preferred["structured_kind"],
                    preferred["structured_title"],
                    preferred["structured_year"],
                    preferred["structured_season"],
                    now,
                    resource_id,
                ),
            )

        conn.execute(
            "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
            (VERSION, now),
        )
