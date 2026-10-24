"""Exercise the reusable subscription boundary without HTTP or an engine."""

import sqlite3
from unittest.mock import Mock

import pytest

from app.application.subscriptions import (
    SubscriptionAlreadyExists, SubscriptionApplicationService,
    SubscriptionNotFound, SubscriptionValidationError,
)
from app.contracts.subscriptions import SubscriptionCommand
from app.db import Database, SubscriptionRepo


@pytest.fixture
def application(tmp_path):
    conn = sqlite3.connect(tmp_path / "subscriptions.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    Database.run_migrations(conn)
    repo = SubscriptionRepo(conn)
    classify = Mock(return_value=0)
    enqueue = Mock(return_value={"jobId": "job-1"})
    service = SubscriptionApplicationService(repo, classify, enqueue)
    yield service, repo, classify, enqueue
    conn.close()


def test_non_http_entry_can_create_classify_and_schedule(application):
    service, repo, classify, enqueue = application
    result = service.create(SubscriptionCommand(
        title="共用订阅", tmdb_id=901, kind="tv", season=1,
        poster_path="/api/v1/library/poster/server/item", quality="HDR，HEVC",
    ))
    saved = repo.fetch_all()[0]
    assert saved["id"] == result.subscription["id"]
    assert saved["season"] == 1 and saved["poster_path"] is None
    assert result.job_id == "job-1" and not result.restored
    classify.assert_called_once_with(result.subscription)
    enqueue.assert_called_once_with(
        saved["id"], "subscription", prewarm_after_reconcile=True,
    )


def test_duplicate_does_not_reclassify_or_enqueue_and_archive_reuses_id(application):
    service, repo, classify, enqueue = application
    command = SubscriptionCommand(title="归档恢复", tmdb_id=902, kind="movie")
    first = service.create(command)
    with pytest.raises(SubscriptionAlreadyExists):
        service.create(command)
    assert classify.call_count == enqueue.call_count == 1
    repo.delete(first.subscription["id"])
    restored = service.create(command)
    assert restored.restored and restored.subscription["id"] == first.subscription["id"]
    assert len(repo.fetch_all(True)) == 1
    assert classify.call_count == enqueue.call_count == 2


@pytest.mark.parametrize("values", [{"resolution": "8K"}, {"quality": "unknown"}])
def test_invalid_preferences_cannot_write_or_enqueue(application, values):
    service, repo, classify, enqueue = application
    with pytest.raises(SubscriptionValidationError):
        service.create(SubscriptionCommand(title="未创建", tmdb_id=903, kind="movie", **values))
    assert repo.fetch_all() == []
    classify.assert_not_called()
    enqueue.assert_not_called()


def test_archive_and_restore_reuse_the_application_without_reclassification(application):
    service, repo, classify, enqueue = application
    result = service.create(SubscriptionCommand(title="独立恢复", tmdb_id=904, kind="movie"))
    service.archive(result.subscription["id"])
    assert repo.fetch_all() == []
    assert service.restore(result.subscription["id"]) == "job-1"
    assert repo.fetch_all()[0]["id"] == result.subscription["id"]
    assert classify.call_count == 1 and enqueue.call_count == 2
    with pytest.raises(SubscriptionNotFound):
        service.archive("missing")
    with pytest.raises(SubscriptionNotFound):
        service.restore("missing")
    assert enqueue.call_count == 2
