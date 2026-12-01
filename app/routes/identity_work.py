"""Request work owns its read/write transaction and drains its file thread."""
from collections.abc import Callable
import sqlite3
import threading
from typing import Protocol,TypeVar

from app.file_work import filesystem_work,READ_QUERY_PROGRESS_OPCODES


class RequestDatabase(Protocol):
    def connection(self) -> sqlite3.Connection: ...


class IdentityRequestServices(Protocol):
    db_conn: RequestDatabase


T=TypeVar('T')


async def run_identity_work(services: IdentityRequestServices,operation: Callable[[sqlite3.Connection],T], *, write: bool=False) -> T:
    def execute(own: sqlite3.Connection,stop: threading.Event) -> T:
        own.set_progress_handler(lambda:int(stop.is_set()),READ_QUERY_PROGRESS_OPCODES)
        if not write:own.execute('PRAGMA query_only=ON')
        own.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            result=operation(own)
            if stop.is_set():raise InterruptedError('identity_request_cancelled')
            if write:own.commit()
            return result
        finally:own.rollback();own.set_progress_handler(None,0)
    return await filesystem_work(services.db_conn.connection(),lambda:None,execute)
