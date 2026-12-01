"""Post-v15 migrations, discovered from this package rather than registered.

Every migration module exposes a ``VERSION`` string and an
``apply(conn) -> None`` function.  Discovery removes the hand-maintained
import/dispatch pair that previously had to be edited alongside each new
file: forgetting that edit left the migration present but silently never
executed.

v1-v15 build the baseline schema inline in ``app.db`` and are not part of
this package.
"""

import importlib
import pkgutil
import re
import sqlite3
from types import ModuleType
from typing import Iterable, List, Tuple


_VERSION_PREFIX = re.compile(r"^v(\d+)_")


def discover() -> List[Tuple[int, str, ModuleType]]:
    """Return (number, version, module) for every migration, in apply order.

    Ordering is by the numeric prefix, not the module name: a plain string
    sort would place a future v100 ahead of v99.
    """
    found: List[Tuple[int, str, ModuleType]] = []
    for info in pkgutil.iter_modules(__path__):
        match = _VERSION_PREFIX.match(info.name)
        if not match:
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        version = getattr(module, "VERSION", None)
        if not isinstance(version, str) or not version:
            raise RuntimeError(f"迁移 {info.name} 缺少 VERSION 常量")
        if version != info.name:
            raise RuntimeError(
                f"迁移 {info.name} 的 VERSION 为 {version!r}，与模块名不一致"
            )
        found.append((int(match.group(1)), version, module))
    found.sort(key=lambda item: item[0])
    return found


def execute_statements(conn: sqlite3.Connection, script: str) -> None:
    """Execute legacy SQL scripts inside the caller's transaction."""
    start = 0
    for end, char in enumerate(script, 1):
        if char == ";" and sqlite3.complete_statement(script[start:end]):
            conn.execute(script[start:end])
            start = end
    if script[start:].strip():
        conn.execute(script[start:])


class MigrationConnection:
    """Historical migrations may nest context managers or call executescript."""
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.execute = conn.execute
        self.executemany = conn.executemany

    def executescript(self, script: str) -> None:
        execute_statements(self.conn, script)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def run_post_v15_migrations(
    conn: sqlite3.Connection, applied: Iterable[str]
) -> None:
    versions = set(applied)
    for _, version, module in discover():
        if version not in versions:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM schema_migration WHERE version=?", (version,)).fetchone():
                    legacy = getattr(module, "LEGACY_VERSION", None)
                    if legacy and conn.execute("SELECT 1 FROM schema_migration WHERE version=?", (legacy,)).fetchone():
                        # Preview databases already ran this DDL under its full original name.
                        conn.execute("INSERT INTO schema_migration(version, applied_at) SELECT ?, applied_at "
                                     "FROM schema_migration WHERE version=?", (version, legacy))
                    else:
                        module.apply(MigrationConnection(conn))
