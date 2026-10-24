"""Await cancellable filesystem work without lending an owner's connection."""

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from contextlib import suppress
from typing import TypeVar

from app.job_center.asset_jobs import catalog_connection


T = TypeVar("T")


async def filesystem_work(conn: sqlite3.Connection, checkpoint: Callable[[], None],
                          operation: Callable[[sqlite3.Connection, threading.Event], T]) -> T:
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
