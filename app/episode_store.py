"""TMDB episode and airing caches, independent of any inventory provider."""

import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.contracts.episodes import AirState, schedule_state


def iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class EpisodeCache:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def replace_tmdb_episodes(self, tmdb_id: int, episodes: Sequence[Dict[str, Any]]) -> None:
        seasons = sorted({int(item["season"]) for item in episodes})
        with self.conn:
            for season in seasons:
                self.conn.execute(
                    "DELETE FROM tmdb_episode_cache WHERE tmdb_id = ? AND season = ?",
                    (int(tmdb_id), season),
                )
            for episode in episodes:
                self.conn.execute(
                    """INSERT INTO tmdb_episode_cache
                       (tmdb_id, season, episode, title, air_date, aired, fetched_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        int(tmdb_id), int(episode["season"]), int(episode["episode"]),
                        episode.get("title"), episode.get("air_date"),
                        int(schedule_state(episode.get("air_date")) == AirState.DUE), episode.get("fetched_at") or iso(),
                    ),
                )

    def aired_episodes(self, tmdb_id: int) -> Set[Tuple[int, int]]:
        rows = self.conn.execute(
            "SELECT season, episode, air_date FROM tmdb_episode_cache WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchall()
        return {(int(row["season"]), int(row["episode"])) for row in rows
                if schedule_state(row["air_date"]) == AirState.DUE}

    def cached_episodes(self, tmdb_id: int) -> List[Dict[str, Any]]:
        return [{**dict(row), "aired": schedule_state(row["air_date"]) == AirState.DUE}
                for row in self.conn.execute(
            """SELECT season, episode, title, air_date, aired, fetched_at
               FROM tmdb_episode_cache WHERE tmdb_id = ?
               ORDER BY season, episode""",
            (int(tmdb_id),),
        ).fetchall()]

    def tmdb_cache_fetched_at(self, tmdb_id: int) -> Optional[datetime]:
        row = self.conn.execute(
            "SELECT MAX(fetched_at) AS fetched_at FROM tmdb_episode_cache WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def tmdb_episodes_fetched_at(
        self, tmdb_id: int, season: Optional[int] = None,
    ) -> Optional[datetime]:
        """The oldest cache timestamp behind this show's aired-episode list.

        The oldest rather than the newest: the aired set is only as trustworthy
        as its stalest season, and a caller deciding it has everything needs to
        know how old the worst part of that answer is.
        """
        sql = "SELECT MIN(fetched_at) AS fetched_at FROM tmdb_episode_cache WHERE tmdb_id = ?"
        params: List[Any] = [int(tmdb_id)]
        if season is not None:
            sql += " AND season = ?"
            params.append(int(season))
        row = self.conn.execute(sql, params).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def tmdb_season_fetched_at(self, tmdb_id: int, season: int) -> Optional[datetime]:
        row = self.conn.execute(
            """SELECT MAX(fetched_at) AS fetched_at FROM tmdb_episode_cache
               WHERE tmdb_id = ? AND season = ?""",
            (int(tmdb_id), int(season)),
        ).fetchone()
        if not row or not row["fetched_at"]:
            return None
        try:
            return datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None

    def record_series_status(self, tmdb_id: int, status: Optional[str]) -> None:
        """记下 TMDB 对这部剧的播出状态原文，取不到就记 NULL。

        取不到也要落一行：``fetched_at`` 是刷新节流的依据，不写的话一部 TMDB 上
        查不到的剧会在每一轮刷新里重新去问一遍。
        """
        with self.conn:
            self.conn.execute(
                """INSERT INTO tmdb_series_status (tmdb_id, status, fetched_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(tmdb_id) DO UPDATE SET
                     status = excluded.status,
                     fetched_at = excluded.fetched_at""",
                ((int(tmdb_id)), (status or None), iso()),
            )

    def series_status(self, tmdb_id: Optional[int]) -> Optional[str]:
        if tmdb_id is None:
            return None
        row = self.conn.execute(
            "SELECT status FROM tmdb_series_status WHERE tmdb_id = ?",
            (int(tmdb_id),),
        ).fetchone()
        return row["status"] if row and row["status"] else None

    def series_statuses(self, tmdb_ids: Sequence[int]) -> Dict[int, Optional[str]]:
        """Bounded batch lookup for list projections, including unknown values."""
        values = sorted(set(int(value) for value in tmdb_ids))
        result: Dict[int, Optional[str]] = {}
        for offset in range(0, len(values), 400):
            group = values[offset:offset + 400]
            for row in self.conn.execute(
                f"SELECT tmdb_id,status FROM tmdb_series_status WHERE tmdb_id IN ({','.join('?' for _ in group)})",
                group,
            ):
                result[row["tmdb_id"]] = row["status"] or None
        return result
