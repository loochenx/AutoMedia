"""Dedicated CLI/worker orchestration; filesystem I/O never holds a write lock."""

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from app.services.filesystem_catalog.binding import register_binding, verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.scanner import FilesystemScanner
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore, utcnow


@contextmanager
def catalog_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """The execution owner owns commit. Do not borrow a request/worker transaction."""
    if conn.in_transaction:
        raise RuntimeError("catalog_requires_dedicated_connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def register_root(
    conn: sqlite3.Connection, root: Path, *, initialize_marker: bool = False,
    mount_confirmed: bool = False,
) -> dict:
    store = CatalogStore(conn)
    for row in conn.execute("SELECT path FROM asset_root WHERE path != ?", (str(root.absolute()),)):
        path, other = root.absolute(), Path(row["path"])
        if path.is_relative_to(other) or other.is_relative_to(path):
            raise CatalogStateError("root_overlap")
    existing = conn.execute("SELECT id FROM asset_root WHERE path = ?", (str(root.absolute()),)).fetchone()
    binding = register_binding(
        root, initialize_marker=initialize_marker and existing is None,
        mount_confirmed=mount_confirmed,
    )
    with catalog_transaction(conn):
        return store.register(binding)


class _ScanLeaseHeartbeat:
    """Renew a scan from a connection created and owned by this thread."""

    def __init__(self, database: str, scan_id: str, *, cancelled: Callable[[], bool],
                 clock: Callable[[], datetime], lease_seconds: int,
                 interval_seconds: float):
        self.database = database
        self.scan_id = scan_id
        self.cancelled = cancelled
        self.clock = clock
        self.lease_seconds = lease_seconds
        self.interval_seconds = interval_seconds
        self.stop_event = threading.Event()
        self.lost_event = threading.Event()
        self.error: BaseException | None = None
        self.thread = threading.Thread(
            target=self._run, name=f"asset-scan-lease-{scan_id[:8]}", daemon=True
        )

    def _run(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(self.database)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            store = CatalogStore(conn)
            while not self.stop_event.wait(self.interval_seconds):
                if self.cancelled():
                    return
                with catalog_transaction(conn):
                    renewed = store.renew(
                        self.scan_id, now=self.clock(), lease_seconds=self.lease_seconds
                    )
                if not renewed:
                    self.lost_event.set()
                    return
        except BaseException as exc:
            self.error = exc
        finally:
            if conn is not None:
                conn.close()

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join()

    def interrupted(self) -> bool:
        return self.lost_event.is_set() or self.error is not None


def scan_root(conn: sqlite3.Connection, root_id: str, *, signing_key: bytes | None = None,
              cancel_check: Callable[[], bool] | None = None,
              clock: Callable[[], datetime] | None = None,
              lease_seconds: int = 600,
              heartbeat_interval_seconds: float = 60.0) -> dict:
    """Run one leased full scan. Never enqueue searches or alter pipeline tasks."""
    store = CatalogStore(conn)
    cancelled = cancel_check or (lambda: False)
    clock = clock or utcnow
    database = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), ""
    )
    if not database:
        raise CatalogStateError("catalog_requires_file_database")
    with catalog_transaction(conn):
        scan_id = store.begin(root_id, now=clock(), lease_seconds=lease_seconds)
    expected = store.root(root_id)
    heartbeat = _ScanLeaseHeartbeat(
        database, scan_id, cancelled=cancelled, clock=clock,
        lease_seconds=lease_seconds, interval_seconds=heartbeat_interval_seconds,
    )
    heartbeat.start()
    try:
        with RootReader(Path(expected["path"])) as reader:
            verify_binding(reader, expected)
            result = FilesystemScanner(Path(expected["path"]), signing_key=signing_key,
                                       cancel_check=lambda: cancelled() or heartbeat.interrupted()).scan()
            heartbeat.stop()
            if heartbeat.error is not None:
                raise CatalogStateError("scan_lease_heartbeat_failed") from heartbeat.error
            if heartbeat.lost_event.is_set():
                raise CatalogStateError("scan_lease_lost")
            verify_binding(reader, expected)
            if cancelled():
                with catalog_transaction(conn):
                    store.fail(scan_id, "scan_cancelled")
                return {
                    **store.scan(scan_id), "mode": "filesystem", "automation_enabled": False
                }
            with catalog_transaction(conn):
                if not store.renew(
                    scan_id, now=clock(), lease_seconds=lease_seconds
                ):
                    raise CatalogStateError("scan_lease_lost")
            with catalog_transaction(conn):
                store.stage(scan_id, result, now=clock())
            # A crash or publish failure keeps the staged evidence and the old
            # published pointer. Recovering workers must acquire a new lease.
            verify_binding(reader, expected)
            with catalog_transaction(conn):
                if cancelled():
                    store.fail(scan_id, "scan_cancelled")
                else:
                    store.publish(scan_id, now=clock())
    except CatalogReadError as exc:
        with catalog_transaction(conn):
            store.fail(scan_id, exc.reason, health="unavailable")
    except BaseException:
        with catalog_transaction(conn):
            store.fail(scan_id, "scan_interrupted")
        raise
    finally:
        if heartbeat.thread.is_alive():
            heartbeat.stop()
    return {**store.scan(scan_id), "mode": "filesystem", "automation_enabled": False}
