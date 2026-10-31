"""Repository writes join their caller's transaction without committing it."""
from contextlib import contextmanager
import sqlite3
from collections.abc import Iterator
from uuid import uuid4


@contextmanager
def repository_write(conn: sqlite3.Connection) -> Iterator[None]:
    own=not conn.in_transaction
    point='repository_'+uuid4().hex
    conn.execute('BEGIN IMMEDIATE' if own else f'SAVEPOINT {point}')
    try:
        yield
        if own:conn.commit()
        else:conn.execute(f'RELEASE SAVEPOINT {point}')
    except BaseException:
        if own:conn.rollback()
        else:
            conn.execute(f'ROLLBACK TO SAVEPOINT {point}')
            conn.execute(f'RELEASE SAVEPOINT {point}')
        raise
