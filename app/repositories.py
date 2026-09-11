"""Repositories over the SQLite schema owned by app.db.

Split out of db.py so that module covers the schema and migration entry point
only. Import paths are unchanged: db.py re-exports these names.
"""

import json
import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from app.db import Database

if TYPE_CHECKING:
    # 只在类型检查时引入：RequestConnection 靠 __getattr__ 转发给真正的
    # sqlite3.Connection，运行时不需要这个类，这里导入也不会产生循环导入。
    from app.runtime import RequestConnection


class CloudDriveRepo:
    def __init__(self, conn: "sqlite3.Connection | RequestConnection | None" = None):
        self.conn = conn or Database.get_connection()

    def fetch_all(self) -> List[Dict[str, Any]]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM cloud_drive_instance ORDER BY created_at DESC")
        drives = []
        for row in cursor.fetchall():
            d = dict(row)
            d["is_default"] = bool(d["is_default"])
            # Load configs
            c_cursor = self.conn.cursor()
            c_cursor.execute("SELECT key, value FROM cloud_drive_config WHERE drive_id = ?", (d["id"],))
            configs = {}
            for crow in c_cursor.fetchall():
                try:
                    configs[crow["key"]] = json.loads(crow["value"])
                except Exception:
                    configs[crow["key"]] = crow["value"]
            d["configs"] = configs
            drives.append(d)
        return drives

    def add(self, drive: Dict[str, Any]):
        created_at = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT OR REPLACE INTO cloud_drive_instance (id, name, kind, is_default, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (drive["id"], drive["name"], drive["kind"], 1 if drive.get("is_default") else 0, created_at)
            )
            for k, v in drive.get("configs", {}).items():
                val_str = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                self.conn.execute(
                    """INSERT OR REPLACE INTO cloud_drive_config (drive_id, key, value)
                       VALUES (?, ?, ?)""",
                    (drive["id"], k, val_str)
                )

    def delete(self, id: str):
        with self.conn:
            self.conn.execute("DELETE FROM cloud_drive_config WHERE drive_id = ?", (id,))
            self.conn.execute("DELETE FROM cloud_drive_instance WHERE id = ?", (id,))


class MediaServerRepo:
    def __init__(self, conn: "sqlite3.Connection | RequestConnection | None" = None):
        self.conn = conn or Database.get_connection()

    def fetch_all(self) -> List[Dict[str, Any]]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM media_server_instance ORDER BY created_at DESC")
        servers = []
        for row in cursor.fetchall():
            s = dict(row)
            s["is_default"] = bool(s["is_default"])
            servers.append(s)
        return servers

    def add(self, server: Dict[str, Any]):
        created_at = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT OR REPLACE INTO media_server_instance (id, name, kind, url, api_key, redirect_port, is_default, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (server["id"], server["name"], server["kind"], server["url"], server.get("api_key"),
                 server.get("redirect_port", 11580), 1 if server.get("is_default") else 0, created_at)
            )

    def delete(self, id: str):
        with self.conn:
            self.conn.execute("DELETE FROM media_server_instance WHERE id = ?", (id,))


class SubscriptionRepo:
    def __init__(self, conn: "sqlite3.Connection | RequestConnection | None" = None):
        self.conn = conn or Database.get_connection()

    def fetch_all(self, include_archived: bool = False) -> List[Dict[str, Any]]:
        cursor = self.conn.cursor()
        if include_archived:
            cursor.execute("SELECT * FROM subscription ORDER BY created_at DESC")
        else:
            cursor.execute(
                """SELECT * FROM subscription
                   WHERE archived_at IS NULL
                   ORDER BY created_at DESC"""
            )
        subs = []
        for row in cursor.fetchall():
            s = dict(row)
            s["enabled"] = bool(s["enabled"])
            s["best_version"] = bool(s["best_version"])
            subs.append(s)
        return subs

    def fetch_with_counts(
        self, include_archived: bool = False
    ) -> List[Dict[str, Any]]:
        archived = "" if include_archived else "WHERE sub.archived_at IS NULL"
        rows = self.conn.execute(
            f"""
            WITH task_counts AS (
              SELECT subscription_id, COUNT(*) AS task_count,
                     SUM(CASE WHEN state NOT IN
                       ('adopted', 'cancelled', 'completed', 'failed')
                       THEN 1 ELSE 0 END) AS active_count
                FROM pipeline_task GROUP BY subscription_id
            ),
            expected AS (
              SELECT sub.id AS subscription_id, COUNT(*) AS expected_count,
                     SUM(CASE WHEN NOT EXISTS (
                       SELECT 1 FROM emby_episode_snapshot present
                        WHERE present.tmdb_id = episode.tmdb_id
                          AND present.season = episode.season
                          AND present.episode = episode.episode
                     ) THEN 1 ELSE 0 END) AS missing_count
                FROM subscription sub
                JOIN tmdb_episode_cache episode
                  ON episode.tmdb_id = sub.tmdb_id AND episode.aired = 1
                 AND (sub.season IS NULL OR sub.season = episode.season)
                 AND episode.episode >= COALESCE(sub.start_episode, 1)
               WHERE sub.kind = 'tv'
               GROUP BY sub.id
            ),
            movie_present AS (
              SELECT sub.id AS subscription_id, COUNT(media.id) AS present_count
                FROM subscription sub
                LEFT JOIN emby_media_snapshot media
                  ON media.tmdb_id = sub.tmdb_id AND media.kind = 'movie'
               WHERE sub.kind = 'movie' GROUP BY sub.id
            )
            SELECT sub.*,
                   COALESCE(task_counts.task_count, 0) AS task_count,
                   COALESCE(task_counts.active_count, 0) AS active_count,
                   COALESCE(expected.expected_count, 0) AS expected_count,
                   COALESCE(expected.missing_count, 0) AS missing_count,
                   COALESCE(movie_present.present_count, 0) AS movie_present
              FROM subscription sub
              LEFT JOIN task_counts ON task_counts.subscription_id = sub.id
              LEFT JOIN expected ON expected.subscription_id = sub.id
              LEFT JOIN movie_present
                ON movie_present.subscription_id = sub.id
              {archived}
             ORDER BY sub.created_at DESC
            """
        ).fetchall()
        result = []
        for raw in rows:
            item = dict(raw)
            item["enabled"] = bool(item["enabled"])
            item["best_version"] = bool(item["best_version"])
            result.append(item)
        return result

    def add(self, sub: Dict[str, Any]) -> Dict[str, Any]:
        created_at = datetime.now().isoformat()
        poster = sub.get("poster_path") or sub.get("posterPath")
        with self.conn:
            archived = self.conn.execute(
                """SELECT id FROM subscription
                   WHERE tmdb_id = ? AND kind = ?
                     AND COALESCE(season, -1) = COALESCE(?, -1)
                     AND archived_at IS NOT NULL
                   ORDER BY archived_at DESC LIMIT 1""",
                (sub["tmdb_id"], sub["kind"], sub.get("season")),
            ).fetchone()
            subscription_id = archived["id"] if archived else sub["id"]
            self.conn.execute(
                """INSERT INTO subscription
                   (id, title, tmdb_id, season, kind, enabled, created_at,
                    best_version, quality, resolution, start_episode, category,
                    aliases, poster_path, original_title, release_date,
                    first_air_date, archived_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                   ON CONFLICT(id) DO UPDATE SET
                       title = excluded.title,
                       enabled = excluded.enabled,
                       best_version = excluded.best_version,
                       quality = excluded.quality,
                       resolution = excluded.resolution,
                       start_episode = excluded.start_episode,
                       category = excluded.category,
                       aliases = excluded.aliases,
                       poster_path = excluded.poster_path,
                       original_title = excluded.original_title,
                       release_date = COALESCE(excluded.release_date, subscription.release_date),
                       first_air_date = COALESCE(excluded.first_air_date, subscription.first_air_date),
                       archived_at = NULL""",
                (subscription_id, sub["title"], sub["tmdb_id"], sub.get("season"), sub["kind"],
                 1 if sub.get("enabled", True) else 0, created_at,
                 1 if sub.get("best_version", False) else 0, sub.get("quality"), sub.get("resolution"), sub.get("start_episode"),
                 sub.get("category", "剧集"), sub.get("aliases", ""), poster,
                 sub.get("original_title") or sub.get("originalTitle"),
                 sub.get("release_date") or sub.get("releaseDate"),
                 sub.get("first_air_date") or sub.get("firstAirDate"))
            )
        return {"id": subscription_id, "restored": bool(archived)}

    def delete(self, id: str):
        with self.conn:
            self.conn.execute(
                """UPDATE subscription
                   SET enabled = 0, archived_at = ?
                   WHERE id = ? AND archived_at IS NULL""",
                (datetime.now().isoformat(), id),
            )
            self.conn.execute(
                """UPDATE pipeline_task
                   SET state = 'cancelled', updated_at = ?
                   WHERE subscription_id = ?
                     AND state = 'pending_search'""",
                (datetime.now().isoformat(), id),
            )

    def restore(self, id: str) -> bool:
        with self.conn:
            cursor = self.conn.execute(
                """UPDATE subscription
                   SET enabled = 1, archived_at = NULL
                   WHERE id = ? AND archived_at IS NOT NULL""",
                (id,),
            )
        return cursor.rowcount > 0

    def update_settings(self, id: str, best_version: bool, quality: Optional[str], resolution: Optional[str], start_episode: Optional[int], category: Optional[str] = None, aliases: Optional[str] = None):
        with self.conn:
            self.conn.execute(
                """UPDATE subscription
                   SET best_version = ?, quality = ?, resolution = ?, start_episode = ?,
                       category = COALESCE(?, category), aliases = COALESCE(?, aliases)
                   WHERE id = ?""",
                (1 if best_version else 0, quality, resolution, start_episode, category, aliases, id)
            )



class StrmOrphanRepo:
    """The local ``.strm`` files a full generate found no cloud file behind.

    Written wholesale by each preview and read by the maintenance drawer, so a
    row here always describes the most recent scan and never an older one.
    """

    def __init__(self, conn: "sqlite3.Connection | RequestConnection | None" = None):
        self.conn = conn or Database.get_connection()

    def replace_all(self, scan_id: str, orphans: List[Dict[str, str]]) -> None:
        detected_at = datetime.now().isoformat()
        with self.conn:
            self.conn.execute("DELETE FROM strm_orphan")
            self.conn.executemany(
                """INSERT INTO strm_orphan (path, cloud_path, reason, scan_id, detected_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (
                        item["path"],
                        item.get("cloudPath") or "",
                        item.get("reason") or "missing_cloud_file",
                        scan_id,
                        detected_at,
                    )
                    for item in orphans
                ],
            )

    def fetch_all(self) -> List[Dict[str, Any]]:
        cursor = self.conn.execute(
            "SELECT * FROM strm_orphan ORDER BY path"
        )
        return [dict(row) for row in cursor.fetchall()]

    def contains(self, path: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM strm_orphan WHERE path = ?", (path,)
        ).fetchone() is not None

    def forget(self, paths: List[str]) -> None:
        if not paths:
            return
        with self.conn:
            self.conn.executemany(
                "DELETE FROM strm_orphan WHERE path = ?", [(path,) for path in paths]
            )
