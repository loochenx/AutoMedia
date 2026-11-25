"""Repositories over the SQLite schema owned by app.db.

Split out of db.py so that module covers the schema and migration entry point
only. Import paths are unchanged: db.py re-exports these names.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from app.domain import SETTLED_STATE_SQL

if TYPE_CHECKING:
    # 只在类型检查时引入：RequestConnection 靠 __getattr__ 转发给真正的
    # sqlite3.Connection，运行时不需要这个类，这里导入也不会产生循环导入。
    from app.runtime import RequestConnection


def _default_connection() -> sqlite3.Connection:
    # db re-exports these repositories; loading it while this module is only
    # partly initialized makes the import order decide whether workers start.
    from app.db import Database
    return Database.get_connection()


class DriveInUseError(ValueError):
    """An unfinished operation still owns this drive."""


@contextmanager
def write_transaction(conn: "sqlite3.Connection | RequestConnection") -> Iterator[None]:
    """Acquire a SQLite write lock explicitly, or join an active outer transaction."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def require_drive_for_binding(conn: "sqlite3.Connection | RequestConnection", drive_id: str) -> None:
    """Called inside the caller's write transaction, before persisting a new drive reference."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    if not conn.execute("SELECT 1 FROM cloud_drive_instance WHERE id=?", (drive_id,)).fetchone():
        raise ValueError("任务绑定的云盘已移除，请重新选择")


class CloudDriveRepo:
    def __init__(self, conn: "sqlite3.Connection | RequestConnection | None" = None):
        self.conn = conn if conn is not None else _default_connection()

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
        with write_transaction(self.conn):
            if not self.conn.execute("SELECT 1 FROM cloud_drive_instance WHERE id=?", (id,)).fetchone():
                return
            # A task can own its drive before its first transfer. Older tasks
            # may only record the drive on the transfer or its join table.
            task = self.conn.execute(
                f"""SELECT t.id,t.title,t.media_kind,t.season,t.episode FROM pipeline_task t
                    WHERE t.state NOT IN {SETTLED_STATE_SQL} AND (
                        t.cloud_drive_id=:drive OR
                        CASE WHEN json_valid(t.delivery_context_json)
                             THEN json_extract(t.delivery_context_json,'$.drive_id') END=:drive OR
                        t.transfer_job_id IN (SELECT id FROM transfer_job WHERE drive_id=:drive) OR
                        t.id IN (SELECT l.task_id FROM transfer_job_task l
                                 JOIN transfer_job j ON j.id=l.transfer_job_id WHERE j.drive_id=:drive) OR
                        t.id IN (SELECT task_id FROM completed_transfer_recovery WHERE drive_id=:drive) OR
                        t.id IN (SELECT c.task_id FROM delivery_reservation_claim c
                                 JOIN delivery_reservation r ON r.id=c.reservation_id
                                 WHERE r.drive_id=:drive AND c.state='active')
                    ) LIMIT 1""", {"drive": id},
            ).fetchone()
            if task:
                label = task['title'] or task['id']
                if task['media_kind'] == 'tv':
                    label += f" S{task['season']:02d}E{task['episode']:02d}"
                raise DriveInUseError(f"任务「{label}」仍绑定此云盘，请先完成核对或取消任务。")
            pending = self.conn.execute(
                """SELECT '转存' AS kind,id FROM transfer_job
                   WHERE drive_id=:drive AND state NOT IN ('completed','failed','cancelled')
                   UNION ALL SELECT '交付预留',id FROM delivery_reservation
                   WHERE drive_id=:drive AND phase IN ('reconcile_required','submitted')
                   UNION ALL SELECT '交付写入',id FROM artifact_write_intent
                   WHERE drive_id=:drive AND state='prepared'
                   UNION ALL SELECT title,id FROM job_run
                   WHERE state NOT IN ('succeeded','failed','cancelled') AND json_valid(metadata_json)
                     AND ((kind IN ('strm_generate','temp_organize','temp_import_apply') AND (
                            json_extract(metadata_json,'$.inventoryContext.driveId')=:drive OR
                            json_extract(metadata_json,'$.executionDriveId')=:drive))
                       OR (kind IN ('strm_video_sizes','strm_video_size_maintain') AND EXISTS (
                           SELECT 1 FROM json_each(metadata_json,'$.credentials') WHERE key=:drive)))
                   LIMIT 1""", {"drive": id},
            ).fetchone()
            if pending:
                raise DriveInUseError(f"{pending['kind']}记录 {pending['id']} 尚未结算，请先核对。")
            self.conn.execute("DELETE FROM pan115_runtime_state WHERE drive_id = ?", (id,))
            self.conn.execute("DELETE FROM cloud_drive_config WHERE drive_id = ?", (id,))
            self.conn.execute("DELETE FROM cloud_drive_instance WHERE id = ?", (id,))


class SubscriptionRepo:
    def __init__(self, conn: "sqlite3.Connection | RequestConnection | None" = None):
        self.conn = conn if conn is not None else _default_connection()
        self.inventory_config: Optional[Callable[[], Any]] = None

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

    def get(self, identifier: str) -> Dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM subscription WHERE id=?", (identifier,)).fetchone()
        if row is None:
            return None
        return {**dict(row), "enabled": bool(row["enabled"]), "best_version": bool(row["best_version"])}

    def fetch_with_counts(self, include_archived: bool = False, *, archived_only: bool = False) -> List[Dict[str, Any]]:
        subscriptions = (
            [{**dict(row), "enabled": bool(row["enabled"]), "best_version": bool(row["best_version"])}
             for row in self.conn.execute("SELECT * FROM subscription WHERE archived_at IS NOT NULL ORDER BY created_at DESC")]
            if archived_only else self.fetch_all(include_archived)
        )
        if not subscriptions:
            return []
        from app.services.library_inventory import InventoryUnavailable, LibraryInventory
        from app.application.inventory_reconciliation import subscription_counts
        from app.config import AppConfig
        connection = self.conn if isinstance(self.conn, sqlite3.Connection) else self.conn.connection()
        inventory = LibraryInventory(connection, self.inventory_config or AppConfig.load)
        try:
            library = inventory.local_reader()
        except InventoryUnavailable:
            library = None
        return subscription_counts(connection, library, subscriptions)

    def add(self, sub: Dict[str, Any], *, commit: bool = True, source: Optional[str] = "native") -> Dict[str, Any]:
        if sub["kind"] == "movie":
            sub = {**sub, "season": None}
        created_at = datetime.now().isoformat()
        poster = sub.get("poster_path") or sub.get("posterPath")
        with self.conn if commit else nullcontext():
            archived = self.conn.execute(
                """SELECT id FROM subscription
                   WHERE tmdb_id = ? AND kind = ?
                     AND (kind = 'movie' OR COALESCE(season, -1) = COALESCE(?, -1))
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
                       season = excluded.season,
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
                       archived_at = NULL, player_cancelled_at = NULL""",
                (subscription_id, sub["title"], sub["tmdb_id"], sub.get("season"), sub["kind"],
                 1 if sub.get("enabled", True) else 0, created_at,
                 1 if sub.get("best_version", False) else 0, sub.get("quality"), sub.get("resolution"), sub.get("start_episode"),
                 sub.get("category", "剧集"), sub.get("aliases", ""), poster,
                 sub.get("original_title") or sub.get("originalTitle"),
                 sub.get("release_date") or sub.get("releaseDate"),
                 sub.get("first_air_date") or sub.get("firstAirDate"))
            )
            if source is not None:
                self.conn.execute(
                    """INSERT INTO subscription_source VALUES(?,?,1,?,?)
                       ON CONFLICT(subscription_id,source) DO UPDATE SET active=1,updated_at=excluded.updated_at""",
                    (subscription_id, source, created_at, created_at),
                )
            self.player_id(subscription_id, commit=False)
        return {"id": subscription_id, "restored": bool(archived)}

    def player_id(self, subscription_id: str, year: Optional[str] = None, *, commit: bool = True) -> int:
        with self.conn if commit else nullcontext():
            self.conn.execute(
                """INSERT INTO player_subscription_id(subscription_id,year,created_at)
                   VALUES(?,?,?) ON CONFLICT(subscription_id) DO UPDATE SET
                   year=COALESCE(excluded.year,player_subscription_id.year)""",
                (subscription_id, year, datetime.now().isoformat()),
            )
        return int(self.conn.execute(
            "SELECT id FROM player_subscription_id WHERE subscription_id=?", (subscription_id,),
        ).fetchone()[0])

    def delete(self, id: str, *, commit: bool = True):
        with self.conn if commit else nullcontext():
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
                     AND state = 'pending_search'
                     AND delivery_reservation_id IS NULL AND transfer_job_id IS NULL""",
                (datetime.now().isoformat(), id),
            )

    def restore(self, id: str, *, commit: bool = True) -> bool:
        with self.conn if commit else nullcontext():
            cursor = self.conn.execute(
                """UPDATE subscription
                   SET enabled = 1, archived_at = NULL,
                       season = CASE WHEN kind='movie' THEN NULL ELSE season END,
                       player_cancelled_at = NULL
                   WHERE id = ? AND archived_at IS NOT NULL""",
                (id,),
            )
            if cursor.rowcount:
                self.player_id(id, commit=False)
        return cursor.rowcount > 0


class StrmOrphanRepo:
    """The local ``.strm`` files a full generate found no cloud file behind.

    Written wholesale by each preview and read by the maintenance drawer, so a
    row here always describes the most recent scan and never an older one.
    """

    def __init__(self, conn: "sqlite3.Connection | RequestConnection | None" = None):
        self.conn = conn if conn is not None else _default_connection()

    def replace_all(self, scan_id: str, orphans: List[Dict[str, str]]) -> None:
        detected_at = datetime.now().isoformat()
        with self.conn:
            self.conn.execute("DELETE FROM strm_orphan")
            self.conn.executemany(
                """INSERT INTO strm_orphan (path, cloud_path, reason, scan_id, detected_at, fingerprint_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (
                        item["path"],
                        item.get("cloudPath") or "",
                        item.get("reason") or "missing_cloud_file",
                        scan_id,
                        detected_at,
                        item.get("fingerprint_json"),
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
