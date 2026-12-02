"""A restart after a committed migration must still verify the pre-migration data."""
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest


def test_committed_migration_cannot_skip_failed_verification(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    from app import migrations
    from app.config import AppPaths
    from app.db import Database
    from runtime_supervisor import migrate

    data = tmp_path / "data"
    data.mkdir()
    database = data / "automedia.sqlite"
    monkeypatch.setattr(AppPaths, "DB", database)
    with monkeypatch.context() as initial:
        discovered = [entry for entry in migrations.discover() if entry[0] < 115]
        initial.setattr(migrations, "discover", lambda: discovered)
        Database.initialize()
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("CREATE TABLE fixture(id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO fixture VALUES('issued')")
    initialize = Database.initialize
    with monkeypatch.context() as fault:
        def corrupt():
            initialize()
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute("DELETE FROM fixture")
        fault.setattr(Database, "initialize", corrupt)
        with pytest.raises(RuntimeError, match="live_migration_changed_facts"):
            migrate(data, "a" * 40)
    with pytest.raises(RuntimeError, match="migration_checkpoint_mismatch"):
        migrate(data, "b" * 40)
    with pytest.raises(RuntimeError, match="live_migration_changed_facts"):
        migrate(data, "a" * 40)
    assert (data / ".automedia-migration/before.sqlite").is_file()



@pytest.mark.parametrize("extra,remove,rejected", [
    ("v12_telegram_source", None, False),
    ("v13_telegram_resource", None, False),
    ("v12_telegram_source", "v13_telegram_sources", True),
    ("v999_future_release", None, True),
])
def test_legacy_telegram_records_require_both_current_migrations(tmp_path, monkeypatch, extra, remove, rejected):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    from app.config import AppPaths
    from app.db import Database
    from runtime_supervisor import migrate

    data = tmp_path / "data"
    data.mkdir()
    database = data / "automedia.sqlite"
    monkeypatch.setattr(AppPaths, "DB", database)
    Database.initialize()
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("INSERT INTO schema_migration VALUES (?, '2025-01-01')", (extra,))
        if remove:
            conn.execute("DELETE FROM schema_migration WHERE version = ?", (remove,))
        before = set(conn.execute("SELECT * FROM schema_migration"))
    if rejected:
        with pytest.raises(RuntimeError, match="database_requires_newer_image"):
            migrate(data, "a" * 40)
    else:
        migrate(data, "a" * 40)
    with closing(sqlite3.connect(database)) as conn:
        assert set(conn.execute("SELECT * FROM schema_migration")) == before
