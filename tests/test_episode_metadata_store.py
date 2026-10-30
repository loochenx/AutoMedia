"""Observation cache never publishes mappings and obeys the caller transaction."""
import asyncio
import sqlite3
from dataclasses import replace

import pytest

from app.contracts.episode_identity import EpisodeIdentityError
from app.db import Database
from app.services.episode_identity.metadata import collect_metadata
from app.services.episode_identity.metadata_store import EpisodeMetadataStore
from test_episode_metadata_collection import provider


def test_observation_cas_rolls_back_with_caller_and_never_creates_identities(tmp_path):
    conn=sqlite3.connect(tmp_path/'metadata.sqlite');conn.row_factory=sqlite3.Row
    Database.run_migrations(conn)
    store=EpisodeMetadataStore(conn)
    value=asyncio.run(collect_metadata(provider(),229192,lambda:None))
    with pytest.raises(RuntimeError,match='caller_transaction'):
        store.save(value,expected_revision=0)
    conn.execute('BEGIN IMMEDIATE')
    store.save(value,expected_revision=0)
    assert store.current(229192)==(1,value)
    with pytest.raises(EpisodeIdentityError,match='revision_conflict'):
        store.save(value,expected_revision=0)
    assert store.current(229192)==(1,value)
    assert conn.execute('SELECT count(*) FROM episode_series').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_index_snapshot').fetchone()[0]==0
    conn.rollback()
    assert conn.execute('SELECT count(*) FROM episode_provider_snapshot').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_provider_episode').fetchone()[0]==0
    conn.close()


def test_partial_observations_are_retained_and_corrupt_cache_is_rejected(tmp_path):
    conn=sqlite3.connect(tmp_path/'metadata.sqlite');conn.row_factory=sqlite3.Row
    Database.run_migrations(conn)
    store=EpisodeMetadataStore(conn)
    value=asyncio.run(collect_metadata(provider(),229192,lambda:None))
    partial=replace(value,groups_error='group_catalog_sync_failed')
    conn.execute('BEGIN IMMEDIATE');store.save(partial,expected_revision=0);conn.commit()
    conn.execute('BEGIN')
    assert store.current(229192)==(1,partial) and not partial.complete
    conn.rollback()
    conn.execute("UPDATE episode_provider_snapshot SET observation_sha256='wrong'");conn.commit()
    conn.execute('BEGIN')
    with pytest.raises(EpisodeIdentityError,match='integrity_conflict'):
        store.current(229192)
    conn.rollback();conn.close()
