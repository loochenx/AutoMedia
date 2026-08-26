"""Re-read the titles whose episode number the old parser threw away.

Fansub releases never write a season number, so ``第 19 话``、``EP155`` and
``仙逆 Xian Ni - 153`` all parsed to no episode at all.  A resource without a
season is skipped outright when it is matched against a subscription, so those
releases sat in the library with no binding and an empty coverage table: the
episode was there, and task selection could not see it.

The parser knows how to read them now.  This re-parses the origins it used to
give up on and rebuilds their coverage rows.  It is a local, deterministic
re-read of text already in the database -- no provider or TMDB request -- and
it only touches origins that currently carry no episode at all, so anything
the old parser did understand keeps exactly the structure it has.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from app.domain import parse_resource_structure

VERSION = "v48_fansub_episode_backfill"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now().isoformat()
    origins = conn.execute(
        """SELECT id, title, work_title FROM resource_origin
           WHERE structured_season IS NULL
             AND (structured_episodes_json IS NULL
                  OR structured_episodes_json IN ('', '[]'))"""
    ).fetchall()
    repaired = 0
    for origin in origins:
        structure = parse_resource_structure(
            " ".join(
                value for value in (origin["title"], origin["work_title"]) if value
            )
        )
        if not structure.coverage_groups:
            continue
        conn.execute(
            """UPDATE resource_origin SET structured_kind = ?, structured_title = ?,
                   structured_year = ?, structured_season = ?,
                   structured_episodes_json = ?, coverage_kind = ?,
                   structure_confidence = ?, classified_at = ? WHERE id = ?""",
            (
                structure.kind, structure.title, structure.year, structure.season,
                json.dumps(list(structure.episodes)), structure.coverage_kind,
                structure.confidence, now, origin["id"],
            ),
        )
        conn.execute(
            "DELETE FROM resource_origin_coverage WHERE origin_id = ?",
            (origin["id"],),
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
                    (origin["id"], int(group.season), int(episode), kind, now)
                    for episode in episodes
                ],
            )
        repaired += 1
    # 绑定不在这里建：它需要订阅上下文，由日常的资源分类作业接手。
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
