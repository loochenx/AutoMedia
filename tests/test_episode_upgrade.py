"""Keep released V1 data and the preview's V2 migration identities on upgrade."""

import sqlite3

import pytest

from app import migrations
from app.db import Database
from app.services.episode_identity.store import EpisodeIdentityStore


@pytest.mark.parametrize("baseline", ["released", "v2_preview"])
def test_episode_upgrade_preserves_existing_facts_and_is_repeatable(tmp_path, monkeypatch, baseline):
    database = tmp_path / "upgrade.sqlite"
    conn = sqlite3.connect(database)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        migrations_in_order = migrations.discover()
        v2 = [entry for entry in migrations_in_order if hasattr(entry[2], "LEGACY_VERSION")]
        with monkeypatch.context() as patch:
            ceiling = 104 if baseline == "released" else 97
            patch.setattr(migrations, "discover", lambda: [entry for entry in migrations_in_order if entry[0] <= ceiling])
            Database.run_migrations(conn)
            if baseline == "v2_preview":
                for _, version, module in v2:
                    with conn:
                        module.apply(migrations.MigrationConnection(conn))
                        conn.execute("UPDATE schema_migration SET version=? WHERE version=?", (module.LEGACY_VERSION, version))

        with conn:
            conn.execute("BEGIN IMMEDIATE")
            series = EpisodeIdentityStore(conn).register_series(12345)
        before = list(conn.execute("SELECT * FROM episode_series WHERE id=?", (series,)))
        markers = dict(conn.execute("SELECT version, applied_at FROM schema_migration"))
        Database.run_migrations(conn)
        after = dict(conn.execute("SELECT version, applied_at FROM schema_migration"))
        assert markers.items() <= after.items()
        assert all(version in after for _, version, _ in v2)
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='episode_identity_runtime'").fetchone()
        assert list(conn.execute("SELECT * FROM episode_series WHERE id=?", (series,))) == before
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        Database.run_migrations(conn)
        assert dict(conn.execute("SELECT version, applied_at FROM schema_migration")) == after
    finally:
        conn.close()
