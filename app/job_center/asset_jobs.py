"""Local catalog jobs. Blocking I/O owns a separate connection in its thread."""

import asyncio
import logging
import sqlite3
import threading
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from dataclasses import dataclass
from typing import Callable
from .store import JobStore

from app.application.asset_inventory import catalog_transaction, register_root, scan_root
from app.config import AppPaths
from app.file_work import catalog_connection
from app.pipeline_store import iso, utcnow
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.reader import load_signing_key
from app.services.filesystem_catalog.shadow_history import audit_catalog_database
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore
from app.services.local_mutations import has_table, recover_local_mutations

from .constants import _JobDeferred, _json


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AssetCatalogDependencies:
    conn: sqlite3.Connection
    jobs: JobStore
    public: Callable[[dict], dict]
    checkpoint: Callable[[str], None]
    configured_root: Callable[[], str]


class AssetCatalogJobs:
    def __init__(self, dependencies: AssetCatalogDependencies):
        self.dependencies = dependencies

    def enqueue_register(self, configured_path: str) -> dict:
        return self.dependencies.public(self.dependencies.jobs.enqueue(
            module="system", kind="asset_root_register", title="登记媒体目录",
            source="manual", target_type="asset_root_path", target_id=configured_path,
            mode="filesystem", priority=20, metadata={"configuredPath": configured_path},
            progress_total=1, progress_unit="目录",
        ))

    def enqueue_scan(self, root_id: str, source: str = "manual", *, now: datetime | None = None) -> dict:
        root = CatalogStore(self.dependencies.conn).root(root_id)
        result = self.dependencies.public(self.dependencies.jobs.enqueue(
            module="system", kind="asset_inventory_scan", title="扫描本地资产",
            source=source, target_type="asset_root", target_id=root_id, mode="filesystem",
            priority=30 if source == "manual" else 70,
            metadata={"bindingVersion": root["binding_version"]},
            progress_total=3, progress_unit="阶段",
        ))
        # Manual and scheduled requests share the same deduplication key.
        with self.dependencies.conn:
            self.dependencies.conn.execute(
                "UPDATE asset_scan_schedule SET next_scan_at = ?, updated_at = ? WHERE root_id = ? AND enabled = 1",
                (iso((now or utcnow()) + timedelta(minutes=15)), iso(), root_id),
            )
        return result

    def enqueue_due(self, now: datetime | None = None) -> int:
        now = now or utcnow()
        conn = self.dependencies.conn
        due = {row["root_id"]: "scheduled" for row in conn.execute(
            """SELECT root_id FROM asset_scan_schedule WHERE enabled = 1
                AND (next_scan_at IS NULL OR next_scan_at <= ?)""", (iso(now),))}
        if has_table(conn, "asset_refresh_retry"):
            # A root's reason is presentation state and may be overwritten by a
            # failed scan. Sequence versus published evidence is the durable duty.
            for row in conn.execute("""SELECT r.id,r.binding_version,r.change_seq,
                    q.binding_version AS retry_binding,q.change_seq AS retry_seq,
                    q.next_attempt_at,q.attempts
                FROM asset_root r LEFT JOIN asset_scan s ON s.id=r.published_scan_id
                LEFT JOIN asset_refresh_retry q ON q.root_id=r.id
                WHERE r.change_seq > COALESCE(s.base_change_seq,0)
                   OR EXISTS (SELECT 1 FROM local_mutation_intent m
                       WHERE m.root_id=r.id AND m.state='prepared')"""):
                changed = row["retry_binding"] != row["binding_version"] or row["retry_seq"] != row["change_seq"]
                if changed or row["next_attempt_at"] is None or row["next_attempt_at"] <= iso(now):
                    due[row["id"]] = "local_mutation"
                    attempts = 0 if changed else int(row["attempts"] or 0) + 1
                    delay = min(900, 30 * 2 ** min(attempts, 5))
                    with conn:
                        conn.execute("""INSERT INTO asset_refresh_retry
                            (root_id,binding_version,change_seq,next_attempt_at,attempts) VALUES (?,?,?,?,?)
                            ON CONFLICT(root_id) DO UPDATE SET binding_version=excluded.binding_version,
                            change_seq=excluded.change_seq,next_attempt_at=excluded.next_attempt_at,attempts=excluded.attempts""",
                            (row["id"],row["binding_version"],row["change_seq"],iso(now + timedelta(seconds=delay)),attempts))
        for root_id, source in due.items():
            self.enqueue_scan(root_id, source, now=now)
        return len(due)

    def prune_scan_evidence(self, *, batch_size: int = 5000,
                            max_batches: int = 20) -> dict[str, int]:
        """Prune redundant full-scan rows in short, bounded transactions."""
        totals = {"observations": 0, "issues": 0}
        for _ in range(max(1, min(int(max_batches), 20))):
            with catalog_transaction(self.dependencies.conn):
                deleted = CatalogStore(self.dependencies.conn).prune_scan_evidence(
                    limit=batch_size
                )
            for key in totals:
                totals[key] += deleted[key]
            if all(deleted[key] < batch_size for key in totals):
                break
        return totals

    async def _thread(self, job: dict, operation: Callable[[sqlite3.Connection, threading.Event], dict]) -> dict:
        self.dependencies.checkpoint(job["id"])
        database = next(row[2] for row in self.dependencies.conn.execute("PRAGMA database_list") if row[1] == "main")
        if not database:
            raise CatalogStateError("catalog_requires_file_database")
        stop = threading.Event()

        def run() -> dict:
            conn = catalog_connection(database)
            try:
                return operation(conn, stop)
            finally:
                conn.close()

        task = asyncio.create_task(asyncio.to_thread(run))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.2)
                if self.dependencies.jobs.cancelled(job["id"]):
                    stop.set()
            return task.result()
        except asyncio.CancelledError:
            stop.set()
            # Drain even repeated cancellation; a thread may still own file I/O.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            with suppress(BaseException):
                task.result()
            raise

    async def register(self, job: dict) -> None:
        configured = str(Path(self.dependencies.configured_root()).absolute())
        if job["target_id"] != configured:
            raise CatalogStateError("configured_root_changed")
        self.dependencies.jobs.progress(job["id"], "asset_register", "正在登记已确认的媒体目录", 0, 1)

        def run(conn: sqlite3.Connection, stop: threading.Event) -> dict:
            if stop.is_set():
                raise CatalogStateError("scan_cancelled")
            return register_root(conn, Path(configured), initialize_marker=True, mount_confirmed=True)

        root = await self._thread(job, run)
        self.dependencies.jobs.progress(job["id"], "asset_register", "媒体目录已登记", 1, 1)
        if self.dependencies.jobs.cancelled(job["id"]):
            self.dependencies.jobs.finish(job["id"], "succeeded", "媒体目录已登记；未继续扫描")
            raise _JobDeferred()
        scan = self.enqueue_scan(root["id"])
        self.dependencies.jobs.relate(job["id"], "job_run", scan["jobId"], "related", "首次本地资产扫描")

    def _defer_dirty(self, job: dict, root: dict, reason: str) -> bool:
        if job.get("source") in {"manual", "user"} or self.dependencies.jobs.cancelled(job["id"]):
            return False
        conn = self.dependencies.conn
        latest = CatalogStore(conn).root(root["id"])
        if latest["binding_version"] != root["binding_version"]:
            return False
        published = CatalogStore(conn).scan(latest["published_scan_id"]) if latest["published_scan_id"] else None
        if latest["change_seq"] <= (published["base_change_seq"] if published else 0):
            return False
        now = utcnow()
        retry = conn.execute("SELECT * FROM asset_refresh_retry WHERE root_id=?", (root["id"],)).fetchone()
        changed = not retry or retry["binding_version"] != latest["binding_version"] or retry["change_seq"] != latest["change_seq"]
        attempts = 0 if changed else int(retry["attempts"]) + 1
        due = iso(now + timedelta(seconds=min(900, 30 * 2 ** min(attempts, 5))))
        with conn:
            conn.execute("""INSERT INTO asset_refresh_retry
                (root_id,binding_version,change_seq,next_attempt_at,attempts) VALUES (?,?,?,?,?)
                ON CONFLICT(root_id) DO UPDATE SET binding_version=excluded.binding_version,
                change_seq=excluded.change_seq,next_attempt_at=excluded.next_attempt_at,attempts=excluded.attempts""",
                (root["id"], latest["binding_version"], latest["change_seq"], due, attempts))
        self.dependencies.jobs.finish(job["id"], "waiting_retry", "本地修改尚未核对，保留当前作业并退避重试",
                                      failure_code=reason, next_run_at=due)
        return True

    async def scan(self, job: dict) -> None:
        root = CatalogStore(self.dependencies.conn).root(job["target_id"])
        if root["binding_version"] != _json(job["metadata_json"]).get("bindingVersion"):
            raise CatalogStateError("root_binding_changed")
        self.dependencies.jobs.progress(job["id"], "asset_scan", "正在只读扫描媒体目录", 0, 3)

        def run(conn: sqlite3.Connection, stop: threading.Event) -> dict:
            recover_local_mutations(conn, root_id=root["id"])
            key = load_signing_key(AppPaths.STRM_KEY)
            result = scan_root(conn, root["id"], signing_key=key, cancel_check=stop.is_set)
            if (result["status"] == "published" and root.get("reason") == "local_change_pending"
                    and not stop.is_set()):
                # Observe the already published evidence; no second filesystem walk
                # and no authority to block or change a successful publication.
                try:
                    database = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
                    if database:
                        audit = audit_catalog_database(Path(database), root["id"], expected_scan_id=result["id"])
                        logger.info("asset_scan_shadow %s", audit)
                except (sqlite3.Error, ValueError, TypeError):
                    logger.info("asset_scan_shadow unavailable")
            return result

        try:
            result = await self._thread(job, run)
        except Exception as exc:
            if str(exc) != "scan_already_running":
                if self._defer_dirty(job, root, str(exc)):
                    raise _JobDeferred() from exc
                raise
            active = self.dependencies.conn.execute(
                "SELECT lease_until FROM asset_scan WHERE root_id = ? AND status IN ('running', 'staged')",
                (root["id"],),
            ).fetchone()
            self.dependencies.jobs.finish(
                job["id"], "waiting_retry", "等待上次扫描释放租约",
                next_run_at=active[0] if active else iso(utcnow() + timedelta(seconds=5)),
            )
            raise _JobDeferred() from None
        latest_root = CatalogStore(self.dependencies.conn).root(root["id"])
        if (result["status"] != "published" or latest_root["change_seq"] != result["base_change_seq"]):
            if self._defer_dirty(job, root, result["reason"] or "local_change_during_scan"):
                raise _JobDeferred()
        if (not self.dependencies.jobs.cancelled(job["id"])
                and latest_root["binding_version"] == root["binding_version"]
                and latest_root["change_seq"] != result["base_change_seq"]):
            # A mutation request may have deduplicated into this running job.
            # Finish it before queuing the next scan so the invalidated read
            # cannot consume the only requested refresh.
            self.dependencies.jobs.finish(
                job["id"], "succeeded" if result["status"] == "published" else "failed",
                "扫描期间发生本地写入，已安排重新扫描",
                failure_code=None if result["status"] == "published" else result["reason"],
            )
            self.enqueue_scan(root["id"], "local_mutation")
            raise _JobDeferred()
        if result["status"] != "published":
            cancelled = self.dependencies.jobs.cancelled(job["id"])
            self.dependencies.jobs.finish(
                job["id"], "cancelled" if cancelled else "failed",
                "扫描已取消，保留上次完整索引" if cancelled else "扫描未发布，保留上次完整索引",
                failure_code=None if cancelled else result["reason"],
            )
            raise _JobDeferred()
        if has_table(self.dependencies.conn, "asset_refresh_retry"):
            with self.dependencies.conn:
                self.dependencies.conn.execute("DELETE FROM asset_refresh_retry WHERE root_id=?", (root["id"],))
        status = CatalogQuery(self.dependencies.conn).root(root["id"])
        self.dependencies.jobs.progress(
            job["id"], "asset_publish",
            f"已记录 {result['strm_count']} 个文件，{status['quarantined_count']} 个待核对",
            3, 3,
        )
