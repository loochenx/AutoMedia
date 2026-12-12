"""A season starting at an earlier season's first episode cannot prove absolute numbering."""
from __future__ import annotations

import sqlite3

CROSS_SEASON = "cross_season_numbering"


def season_collision_sql(snapshot: str, declared: str, tmdb: str, output: str) -> str:
    """SQL expressions only. Keep lookups scoped to one snapshot and season."""
    return " OR ".join(f"""EXISTS (
        SELECT 1 FROM {table} v JOIN episode_external_alias a ON a.episode_id=v.episode_id
        WHERE v.snapshot_id={snapshot} AND v.scheme='seasonal' AND v.season={declared}
          AND v.episode=1 AND a.episode=1 AND a.state='active' AND a.tmdb_id={tmdb}
          AND a.season={output} AND a.season>0 AND a.season<v.season
    )""" for table in ("episode_index_variant", "episode_index_entry"))


def season_collision(conn: sqlite3.Connection, snapshot: str, declared: int, tmdb: int, output: int) -> bool:
    if not 0 < output < declared:
        return False
    sql = season_collision_sql(":snapshot", ":declared", ":tmdb", ":output")
    return bool(conn.execute(f"SELECT {sql}", dict(snapshot=snapshot, declared=declared, tmdb=tmdb, output=output)).fetchone()[0])
