"""Subscription read models preserve scope, unknown inventory and owner transactions."""

import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.subscription_queries import SubscriptionQueries
from app.config import AppConfig
from app.db import Database
from app.repositories import SubscriptionRepo
from app.routes.subscriptions import create_router
from test_library_inventory import inventory as inventory


@pytest.fixture
def connection(tmp_path):
    conn = sqlite3.connect(tmp_path / "subscriptions.sqlite", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    Database.run_migrations(conn)
    yield conn
    conn.close()


def add_subscription(conn, identifier, tmdb_id, *, archived=False, commit=True):
    SubscriptionRepo(conn).add({
        "id": identifier, "title": identifier, "kind": "movie", "tmdb_id": tmdb_id,
    }, commit=commit)
    if archived:
        with conn:
            conn.execute("UPDATE subscription SET archived_at='2026-01-01' WHERE id=?", (identifier,))


def test_empty_subscriptions_do_not_initialize_inventory(connection, monkeypatch):
    def forbidden(*_args):
        raise AssertionError("Empty subscriptions must not read inventory or configuration")

    monkeypatch.setattr("app.application.subscription_queries.LibraryInventory", forbidden)
    assert SubscriptionQueries(connection, forbidden).list() == []


@pytest.mark.parametrize("parameters,expected", [
    ({}, {"active"}),
    ({"includeArchived": "true"}, {"active", "archived"}),
    ({"archivedOnly": "true"}, {"archived"}),
    ({"includeArchived": "true", "archivedOnly": "true"}, {"archived"}),
])
def test_subscription_http_preserves_archive_filters_and_unknown_counts(connection, parameters, expected):
    add_subscription(connection, "active", 901)
    add_subscription(connection, "archived", 902, archived=True)
    queries = SubscriptionQueries(connection, AppConfig)
    application = FastAPI()
    application.include_router(create_router(SimpleNamespace(subscription_queries=lambda: queries)), prefix="/api/v1")
    before = connection.total_changes
    with TestClient(application) as client:
        result = client.get("/api/v1/subscriptions", params=parameters)
    assert result.status_code == 200
    rows = result.json()
    assert {row["id"] for row in rows} == expected
    assert all(row["missingCount"] is None and row["status"] is None for row in rows)
    assert all(row["inventoryState"] == "unavailable" for row in rows)
    assert all(type(row["enabled"]) is bool for row in rows)
    assert connection.total_changes == before


def test_subscription_reads_join_the_owner_transaction_without_committing(connection):
    queries = SubscriptionQueries(connection, AppConfig)
    with pytest.raises(RuntimeError, match="rollback owner"):
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            add_subscription(connection, "uncommitted", 901, commit=False)
            assert [row["id"] for row in queries.list()] == ["uncommitted"]
            assert connection.in_transaction
            raise RuntimeError("rollback owner")
    assert queries.list() == []


def test_read_model_uses_current_inventory_configuration_without_caching_presence(inventory):
    conn, engine, _library, _target, _nfo = inventory
    add_subscription(conn, "local-movie", 901)
    queries = SubscriptionQueries(conn, lambda: engine.config)
    current = next(row for row in queries.list() if row["id"] == "local-movie")
    assert current["missing_count"] == 0 and current["movie_present"] == 1
    engine.config.localMediaRoot += "-unmounted"
    unavailable = next(row for row in queries.list() if row["id"] == "local-movie")
    assert unavailable["missing_count"] is None
    assert unavailable["inventory_state"] == "unavailable"


def test_archived_history_paginates_visible_settled_tasks_on_the_request_connection(connection):
    add_subscription(connection, "archived", 901, archived=True)
    queries = SubscriptionQueries(connection, AppConfig)
    assert queries.history("unknown", 0, 1) is None
    with connection:
        for identifier, state, hidden in [
            ("a", "completed", None), ("b", "cancelled", None),
            ("c", "completed", "2026-01-01"), ("d", "pending_search", None),
        ]:
            connection.execute(
                """INSERT INTO pipeline_task
                   (id, subscription_id, tmdb_id, media_kind, title, state, history_hidden_at, created_at, updated_at)
                   VALUES (?, 'archived', 901, 'movie', 'movie', ?, ?, '2026-01-01', '2026-01-01')""",
                (identifier, state, hidden),
            )
        first = queries.history("archived", 0, 1)
        last = queries.history("archived", first["nextOffset"], 1)
        assert [row["id"] for row in first["items"]] == ["b"]
        assert [row["id"] for row in last["items"]] == ["a"]
        assert last["nextOffset"] is None
        assert connection.in_transaction
