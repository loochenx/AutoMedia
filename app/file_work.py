"""Await cancellable filesystem work without lending an owner's connection."""

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from contextlib import suppress
from typing import TypeVar


def catalog_connection(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
    except BaseException:
        conn.close()
        raise
    return conn


# Avoid thousands of GIL crossings per aggregate read. Cancellation still
# checks regularly within SQLite; callers always drain and close the owner.
READ_QUERY_PROGRESS_OPCODES = 10000

T = TypeVar("T")


async def file_io(operation, *args, **kwargs):
    """Drain outstanding I/O before its caller releases file handles or locks."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    finally:
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(task)


async def filesystem_work(
    conn: sqlite3.Connection,
    checkpoint: Callable[[], None],
    operation: Callable[[sqlite3.Connection, threading.Event], T],
) -> T:
    database = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    if not database:
        raise RuntimeError("filesystem_work_requires_file_database")
    stop = threading.Event()

    def run() -> T:
        own = catalog_connection(database)
        try:
            return operation(own, stop)
        finally:
            own.close()

    checkpoint()
    task = asyncio.create_task(asyncio.to_thread(run))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.2)
            checkpoint()
        return task.result()
    except BaseException:
        stop.set()
        # A second cancellation must not interrupt draining the file owner.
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


async def read_snapshot(conn: sqlite3.Connection, operation: Callable[[sqlite3.Connection], T]) -> T:
    """Cancellable read work with an exclusive connection and stable snapshot."""
    def read(own: sqlite3.Connection, stop: threading.Event) -> T:
        own.execute("PRAGMA query_only=ON")
        own.set_progress_handler(lambda: int(stop.is_set()), READ_QUERY_PROGRESS_OPCODES)
        own.execute("BEGIN")
        try:
            return operation(own)
        finally:
            own.rollback()
            own.set_progress_handler(None, 0)
    return await filesystem_work(conn, lambda: None, read)
