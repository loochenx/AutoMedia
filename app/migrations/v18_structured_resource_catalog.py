"""Structured resource catalog, without rewriting existing share history."""

import logging
import json
import sqlite3
from datetime import datetime

from app.domain import parse_resource_structure


logger = logging.getLogger("db.migration.v18")
VERSION = "v18_structured_resource_catalog"


def _add_column(conn: sqlite3.Connection, statement: str) -> None:
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def apply(conn: sqlite3.Connection) -> None:
    """Add canonical-media bindings alongside the existing raw share catalog.

    Existing resources stay unresolved until they are safely matched against a
    known subscription or manually classified.  That avoids a migration-time
    external lookup and, more importantly, avoids binding similarly named
    shows to the wrong TMDB entry.
    """

    logger.info("Applying migration %s...", VERSION)
    for statement in (
        "ALTER TABLE subscription ADD COLUMN release_date TEXT",
        "ALTER TABLE subscription ADD COLUMN first_air_date TEXT",
        "ALTER TABLE resource_item ADD COLUMN structured_kind TEXT",
        "ALTER TABLE resource_item ADD COLUMN structured_title TEXT",
        "ALTER TABLE resource_item ADD COLUMN structured_year INTEGER",
        "ALTER TABLE resource_item ADD COLUMN structured_season INTEGER",
        "ALTER TABLE resource_item ADD COLUMN structured_episode_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE resource_item ADD COLUMN classification_state TEXT NOT NULL DEFAULT 'unresolved'",
        "ALTER TABLE resource_origin ADD COLUMN structured_kind TEXT",
        "ALTER TABLE resource_origin ADD COLUMN structured_title TEXT",
        "ALTER TABLE resource_origin ADD COLUMN structured_year INTEGER",
        "ALTER TABLE resource_origin ADD COLUMN structured_season INTEGER",
        "ALTER TABLE resource_origin ADD COLUMN structured_episodes_json TEXT",
        "ALTER TABLE resource_origin ADD COLUMN coverage_kind TEXT NOT NULL DEFAULT 'unknown'",
        "ALTER TABLE resource_origin ADD COLUMN structure_confidence INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE resource_origin ADD COLUMN classified_at DATETIME",
        "ALTER TABLE resource_candidate ADD COLUMN coverage_kind TEXT",
        "ALTER TABLE resource_candidate ADD COLUMN covered_episode_count INTEGER NOT NULL DEFAULT 0",
    ):
        _add_column(conn, statement)

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS catalog_media (
            id TEXT PRIMARY KEY,
            tmdb_id INTEGER NOT NULL,
            media_kind TEXT NOT NULL CHECK(media_kind IN ('movie', 'tv')),
            title TEXT NOT NULL,
            original_title TEXT,
            normalized_title TEXT NOT NULL,
            release_date TEXT,
            first_air_date TEXT,
            poster_path TEXT,
            source TEXT NOT NULL DEFAULT 'subscription',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            UNIQUE(tmdb_id, media_kind)
        );
        CREATE INDEX IF NOT EXISTS idx_catalog_media_lookup
            ON catalog_media(media_kind, normalized_title, tmdb_id);

        CREATE TABLE IF NOT EXISTS resource_media_binding (
            id TEXT PRIMARY KEY,
            resource_id TEXT NOT NULL,
            media_id TEXT NOT NULL,
            match_state TEXT NOT NULL CHECK(match_state IN ('auto', 'confirmed', 'needs_review')),
            confidence INTEGER NOT NULL DEFAULT 0,
            match_source TEXT NOT NULL,
            evidence_json TEXT NOT NULL DEFAULT '{}',
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            UNIQUE(resource_id, media_id),
            FOREIGN KEY(resource_id) REFERENCES resource_item(id) ON DELETE CASCADE,
            FOREIGN KEY(media_id) REFERENCES catalog_media(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_resource_media_binding_lookup
            ON resource_media_binding(media_id, match_state, confidence DESC, resource_id);

        CREATE TABLE IF NOT EXISTS resource_episode_coverage (
            binding_id TEXT NOT NULL,
            season INTEGER NOT NULL DEFAULT 0,
            episode INTEGER NOT NULL DEFAULT 0,
            coverage_kind TEXT NOT NULL CHECK(coverage_kind IN ('movie', 'episode', 'season_pack', 'season')),
            created_at DATETIME NOT NULL,
            PRIMARY KEY(binding_id, season, episode),
            FOREIGN KEY(binding_id) REFERENCES resource_media_binding(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_resource_coverage_lookup
            ON resource_episode_coverage(season, episode, binding_id);

        CREATE TABLE IF NOT EXISTS resource_classification_event (
            id TEXT PRIMARY KEY,
            resource_id TEXT NOT NULL,
            binding_id TEXT,
            kind TEXT NOT NULL,
            detail TEXT,
            created_at DATETIME NOT NULL,
            FOREIGN KEY(resource_id) REFERENCES resource_item(id) ON DELETE CASCADE,
            FOREIGN KEY(binding_id) REFERENCES resource_media_binding(id) ON DELETE SET NULL
        );
        CREATE INDEX IF NOT EXISTS idx_resource_classification_event_item
            ON resource_classification_event(resource_id, created_at DESC);
        """
    )

    # Historical resources already have raw titles and must remain useful after
    # upgrade.  Parsing them locally is deterministic and does not perform any
    # provider/TMDB request.  Canonical bindings remain intentionally empty
    # until a subscription match or an administrator confirmation occurs.
    origins = conn.execute(
        "SELECT id, resource_id, title, work_title FROM resource_origin"
    ).fetchall()
    for origin in origins:
        structure = parse_resource_structure(
            " ".join(value for value in (origin["title"], origin["work_title"]) if value)
        )
        conn.execute(
            """UPDATE resource_origin SET structured_kind = ?, structured_title = ?,
                   structured_year = ?, structured_season = ?,
                   structured_episodes_json = ?, coverage_kind = ?,
                   structure_confidence = ?, classified_at = ? WHERE id = ?""",
            (
                structure.kind, structure.title, structure.year, structure.season,
                json.dumps(structure.episodes), structure.coverage_kind,
                structure.confidence, datetime.now().isoformat(), origin["id"],
            ),
        )
    for item in conn.execute("SELECT id FROM resource_item").fetchall():
        origin = conn.execute(
            """SELECT structured_kind, structured_title, structured_year,
                       structured_season, structured_episodes_json,
                       structure_confidence
                  FROM resource_origin WHERE resource_id = ?
                 ORDER BY structure_confidence DESC, trust_score DESC, last_seen_at DESC
                 LIMIT 1""",
            (item["id"],),
        ).fetchone()
        if not origin:
            continue
        try:
            episode_count = len(json.loads(origin["structured_episodes_json"] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            episode_count = 0
        conn.execute(
            """UPDATE resource_item SET structured_kind = ?, structured_title = ?,
                   structured_year = ?, structured_season = ?,
                   structured_episode_count = ?, classification_state = ?
                 WHERE id = ?""",
            (
                origin["structured_kind"], origin["structured_title"],
                origin["structured_year"], origin["structured_season"], episode_count,
                "structured" if int(origin["structure_confidence"] or 0) >= 50 else "unresolved",
                item["id"],
            ),
        )

    now = datetime.now().isoformat()
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
