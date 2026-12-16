"""Finite reviewed coordinates, separate from TMDB aliases and historical proofs."""
import sqlite3
from datetime import datetime, timezone

VERSION = "v124_source_numbering_review"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE episode_numbering_review(
        series_id TEXT NOT NULL REFERENCES episode_series(id),
        release_key TEXT NOT NULL,
        source_season INTEGER NOT NULL CHECK(source_season>0),
        source_episode INTEGER NOT NULL CHECK(source_episode>0),
        source_day TEXT NOT NULL,
        primary_tmdb_id INTEGER NOT NULL,
        target_season INTEGER NOT NULL,
        target_episode INTEGER NOT NULL,
        target_id TEXT NOT NULL REFERENCES episode_identity(id),
        air_day TEXT NOT NULL,
        reviewed_at TEXT NOT NULL,
        review_id TEXT NOT NULL,
        release_label TEXT NOT NULL,
        PRIMARY KEY(series_id,release_key,source_season,source_episode)
    )""")
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',(VERSION,datetime.now(timezone.utc).isoformat()))
