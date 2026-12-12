import asyncio
import sqlite3
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db import Database
from app.pipeline_store import iso, parse_iso, utcnow
from app.resource_catalog import ResourceCatalog
from app.services import telegram_history
from app.services.telegram_history import search_history
from app.services.telegram_source import FloodWaitError, TelegramSourceService


@pytest.fixture
def conn(tmp_path):
    db = sqlite3.connect(tmp_path / "telegram.sqlite")
    db.row_factory = sqlite3.Row
    Database.run_migrations(db)
    now = iso()
    with db:
        db.executemany(
            """INSERT INTO telegram_channel
               (id, channel_id, title, kind, enabled, last_message_id, last_synced_at, created_at, updated_at)
               VALUES (?, ?, '频道', 'public', ?, 800, ?, ?, ?)""",
            [(str(i), str(i + 100), int(i == 1), now, now, now) for i in (1, 2, 3)],
        )
    yield db
    db.close()


def _message(message_id, age=7):
    return SimpleNamespace(
        id=message_id, date=utcnow() - timedelta(days=age),
        message=f"老剧 S01E01 https://115.com/s/test{message_id}?password=9999",
    )


class Client:
    def __init__(self, *messages):
        self.messages = messages
        self.calls = []

    async def iter_messages(self, entity, *, search, offset_id, limit):
        self.calls.append((entity.id, search, offset_id, limit))
        for item in self.messages:
            if isinstance(item, Exception):
                raise item
            if not offset_id or item.id < offset_id:
                yield item


def _service(db, client):
    service = TelegramSourceService(db, ResourceCatalog(db))
    service._authorized_client = AsyncMock(return_value=client)
    service._channel_entity = AsyncMock(side_effect=lambda _, channel: SimpleNamespace(id=channel))
    return service


def test_history_resumes_wider_windows_without_moving_sync_or_deleting(conn, monkeypatch):
    monkeypatch.setattr(telegram_history, "RECENT_INDEX_BATCH_SIZE", 2)
    empty = type("MessageEmpty", (), {"id": 405})()
    client = Client(_message(500), _message(407), empty, _message(400, 180), _message(100, 730))
    service = _service(conn, client)
    watermark = tuple(conn.execute("SELECT * FROM telegram_channel WHERE id = '1'").fetchone())
    for i in (406, 405):
        service._save_message("1", _message(i), "不同的剧", 1)

    first = asyncio.run(search_history(service, "  老剧 ABC  "))
    assert first.requests == 1 and first.hits == 2 and not first.complete
    assert first.retry_at and not first.error_code
    service = _service(conn, client)
    second = asyncio.run(search_history(service, "老剧 abc"))
    assert second.complete and not second.hits
    assert asyncio.run(search_history(service, "老剧 ABC")).requests == 0
    year = asyncio.run(search_history(service, "老剧 ABC", days=365))
    assert year.complete and year.hits == 1
    older = asyncio.run(search_history(service, "老剧 ABC", days=None))
    assert older.complete and older.hits == 1
    assert asyncio.run(search_history(service, "老剧 ABC", days=None)).requests == 0
    assert [item[2] for item in client.calls] == [0, 407, 405, 400]
    assert tuple(conn.execute("SELECT * FROM telegram_channel WHERE id = '1'").fetchone()) == watermark
    assert conn.execute("SELECT COUNT(*) FROM telegram_message WHERE deleted = 0").fetchone()[0] == 6
    assert conn.execute("SELECT COUNT(*) FROM resource_origin").fetchone()[0] == 4
    service.clear_index("1")
    assert conn.execute("SELECT COUNT(*) FROM telegram_history").fetchone()[0] == 0
    assert asyncio.run(search_history(service, "老剧 ABC")).requests == 1


def test_budget_rotation_cache_and_disabled_channels(conn, monkeypatch):
    conn.execute("UPDATE telegram_channel SET enabled = 1 WHERE id = '2'")
    monkeypatch.setattr(telegram_history, "RECENT_INDEX_BATCH_SIZE", 1)
    client = Client(_message(44))
    service = _service(conn, client)
    assert asyncio.run(search_history(service, "老剧", budget=0)).requests == 0
    for _ in range(2):
        partial = asyncio.run(search_history(service, "老剧"))
        assert partial.channels == 2 and partial.requests == 1 and not partial.complete
    result = asyncio.run(search_history(service, "老剧", budget=5))
    assert result.complete and result.requests == result.completed_channels == 2
    assert [call[0] for call in client.calls] == ["101", "102", "101", "102"]
    assert asyncio.run(search_history(service, "老剧")).requests == 0
    assert asyncio.run(search_history(service, "另一部剧")).requests == 1
    conn.execute("UPDATE telegram_channel SET enabled = 0")
    disabled = asyncio.run(search_history(service, "老剧"))
    assert not disabled.enabled and not disabled.complete and disabled.requests == 0
    service.clear_index()
    assert conn.execute("SELECT COUNT(*) FROM telegram_history").fetchone()[0] == 0


def test_failed_page_replays_idempotently_after_backoff(conn):
    client = Client(_message(401), TimeoutError("sensitive"))
    service = _service(conn, client)
    failed = asyncio.run(search_history(service, "老剧"))
    assert not failed.complete and failed.error_code == "telegram_connection_error"
    assert parse_iso(failed.retry_at) > utcnow()
    assert asyncio.run(search_history(service, "老剧")).requests == 0
    assert conn.execute("SELECT cursor_id FROM telegram_history").fetchone()[0] == 0
    conn.execute("UPDATE telegram_history SET retry_at = NULL")
    client.messages = (_message(401), _message(300))
    retried = asyncio.run(search_history(_service(conn, client), "老剧"))
    assert retried.complete and not retried.error_code
    assert [call[2] for call in client.calls] == [0, 0]
    for table in ("telegram_message", "resource_origin"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2


def test_flood_wait_blocks_other_queries_and_channels(conn):
    conn.execute("UPDATE telegram_channel SET enabled = 1")
    client = Client(FloodWaitError(request=None, capture=180))
    service = _service(conn, client)
    first = asyncio.run(search_history(service, "老剧", budget=8))
    assert first.requests == 1 and first.error_code == "flood_wait"
    assert parse_iso(first.retry_at) >= utcnow() + timedelta(seconds=175)
    other = asyncio.run(search_history(service, "新剧", budget=8))
    assert other.requests == 0 and other.retry_at == first.retry_at
    assert other.error_code == "flood_wait" and not other.complete


def test_checkpoint_cancel_resumes_at_next_channel(conn):
    conn.execute("UPDATE telegram_channel SET enabled = 1 WHERE id = '2'")
    client = Client()
    service = _service(conn, client)

    def checkpoint():
        if client.calls:
            raise RuntimeError("cancel")

    with pytest.raises(RuntimeError, match="cancel"):
        asyncio.run(search_history(service, "老剧", checkpoint=checkpoint, budget=2))
    assert len(client.calls) == 1
    result = asyncio.run(search_history(service, "老剧"))
    assert result.complete and result.completed_channels == 2 and not result.hits
    assert [call[0] for call in client.calls] == ["101", "102"]


def test_unavailable_channel_does_not_hide_healthy_results(conn):
    conn.execute("UPDATE telegram_channel SET enabled = 1 WHERE id = '2'")
    conn.execute(
        "UPDATE telegram_channel SET access_state = 'error', last_failure_code = 'channel_inaccessible' WHERE id = '1'"
    )
    client = Client(_message(91))
    service = _service(conn, client)
    result = asyncio.run(search_history(service, "老剧", budget=2))
    assert result.channels == 2 and result.completed_channels == result.requests == result.hits == 1
    assert not result.complete and result.error_code == "channel_inaccessible"
    assert parse_iso(result.retry_at) > utcnow() + timedelta(minutes=4)
    conn.execute("UPDATE telegram_channel SET access_state = 'available', last_failure_code = NULL")
    result = asyncio.run(search_history(service, "老剧", budget=2))
    assert result.complete and not result.error_code and result.requests == 1
    assert [call[0] for call in client.calls] == ["102", "101"]


def test_idle_cache_expires_and_restarts_at_newest_message(conn):
    client = Client(_message(10))
    service = _service(conn, client)
    assert asyncio.run(search_history(service, "老剧")).complete
    conn.execute("UPDATE telegram_history SET updated_at = ?", (iso(utcnow() - timedelta(days=8)),))
    client.messages = (_message(42), _message(10))
    result = asyncio.run(search_history(service, "老剧"))
    assert result.complete and result.requests == 1 and not result.error_code
    assert [call[2] for call in client.calls] == [0, 0]
    assert conn.execute("SELECT COUNT(*) FROM resource_origin").fetchone()[0] == 2
